"""PVAutonomy Ops virtual switch entities.

Expose customer-safe boolean controls that proxy richer underlying entities.
Currently used for:

- Priority mode activation:
  - Load First toggle    -> select.priority_control = "Load First"
  - Battery First toggle -> select.priority_control = "Battery First"
- Grid First Schedule Enabled draft (HR1082, slot 1); not on the dashboard
- Grid First commit helper behind ``activate_grid_first_draft``; not on the
  dashboard. The start and stop it writes are those of the time entities,
  which mirror the firmware numbers (``time.py``).

This keeps the customer dashboard simple while preserving the richer
underlying selects/numbers for diagnostics and advanced workflows.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import time as dt_time
from time import monotonic
from weakref import WeakValueDictionary

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity

from .const import DOMAIN
from .dashboard_builder import load_registry
from .entity_cleanup import (
    cleanup_previous_helper_entities,
    cleanup_unsupported_wrapper_entities,
)
from .helper_names import async_resolve_helper_device_names
from .time import (
    _encode_time_to_register,
    get_grid_first_time_entity,
    require_confirmed_slot_time,
)

_LOGGER = logging.getLogger(__name__)

_PRIORITY_CONTROL_LOAD_FIRST = "Load First"
_PRIORITY_CONTROL_BATTERY_FIRST = "Battery First"
_GRID_FIRST_ACTIVATE = "Grid First"
_COMMIT_SETTLE_SECONDS = 15.0
# [A-2c E17] The commit refuses a window whose start equals its stop (operator
# decision 2026-11-18). With Schedule Enabled on, such a window runs Grid
# First for about one minute every day (M14, Bench 05). The English text is
# the fallback; the catalogues carry it under ``exceptions``.
_TK_GRID_FIRST_START_EQUALS_STOP = "grid_first_start_equals_stop"
_GRID_FIRST_START_EQUALS_STOP_MSG = "Start and stop must differ."
_GRID_FIRST_SCHEDULE_DRAFT_INSTANCES: "WeakValueDictionary[str, PVAutonomyGridFirstScheduleEnabledDraft]" = (
    WeakValueDictionary()
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up PVAutonomy switch entities from a ConfigEntry."""
    # M3A/#169 WP1: the installation anchor owns no entities (a new anchor
    # unique_id would not match the yaml_import guard below, so guard it
    # explicitly rather than rely on the incidental "no selected device" exit).
    from .installation_anchor import is_installation_anchor

    if is_installation_anchor(entry):
        return

    if _is_legacy_yaml_import_entry(entry):
        _LOGGER.info(
            "Skipping switch entity setup for legacy import entry %s",
            entry.entry_id[:8],
        )
        return

    names = await async_resolve_helper_device_names(hass, entry)
    device_name = names.name
    if not device_name:
        _LOGGER.warning(
            "Skipping switch entity setup for entry %s: selected device unavailable",
            entry.entry_id[:8],
        )
        return

    if names.previous:
        try:
            cleanup_previous_helper_entities(
                hass, names.previous, entry.entry_id, domain="switch"
            )
        except Exception:  # noqa: BLE001 — defensive: cleanup is best-effort
            pass

    features = await _load_device_features(hass, entry)
    has_battery = features.get("battery_storage", True)

    if not has_battery:
        _LOGGER.info(
            "Skipping battery-storage control entities for entry %s "
            "(features.battery_storage=False, device=%s)",
            entry.entry_id[:8],
            device_name,
        )
        try:
            cleanup_unsupported_wrapper_entities(hass, device_name, entry.entry_id)
        except Exception:  # noqa: BLE001 — defensive: cleanup is best-effort
            pass
        return

    async_add_entities(
        [
            PVAutonomyPriorityModeToggleSwitch(
                hass,
                entry,
                device_name,
                mode_label=_PRIORITY_CONTROL_LOAD_FIRST,
                slug="load_first_activate",
                icon="mdi:home-lightning-bolt",
            ),
            PVAutonomyPriorityModeToggleSwitch(
                hass,
                entry,
                device_name,
                mode_label=_PRIORITY_CONTROL_BATTERY_FIRST,
                slug="battery_first_activate",
                icon="mdi:battery-arrow-down",
            ),
            PVAutonomyGridFirstScheduleEnabledDraft(hass, entry, device_name),
        ],
        True,
    )


def _is_legacy_yaml_import_entry(entry: ConfigEntry) -> bool:
    """Return True for the legacy YAML import entry."""
    return (entry.unique_id or "") == f"{DOMAIN}_yaml_import"


async def _load_device_features(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> dict:
    """Load inverter registry features for this config entry.

    Resolves the registry_file from device metadata, then loads the JSON and
    returns the ``features`` section.  Fails open: on any error returns ``{}``
    so an unknown/unresolvable device behaves like a battery-capable device
    (avoids accidentally hiding entities from SPH10K during startup races).
    """
    try:
        entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
        metadata_store = entry_data.get("metadata_store")
        ha_device_id = entry.options.get("ha_device_id") or entry.data.get("ha_device_id")
        if metadata_store is None or not ha_device_id:
            return {}
        registry_file: str | None = None
        for metadata in await metadata_store.get_all():
            if metadata.ha_device_id == ha_device_id:
                registry_file = getattr(metadata, "registry_file", None)
                break
        if not registry_file:
            return {}
        registry = await hass.async_add_executor_job(load_registry, registry_file)
        return registry.get("features", {})
    except Exception:  # noqa: BLE001 — fail-open: unknown device → battery-like
        return {}


class PVAutonomyPriorityModeToggleSwitch(SwitchEntity):
    """Activation-only toggle for a confirmed priority mode."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_has_entity_name = True

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        device_name: str,
        *,
        mode_label: str,
        slug: str,
        icon: str,
    ) -> None:
        """Initialize the mode toggle."""
        self.hass = hass
        self._entry_id = entry.entry_id
        self._device_name = device_name
        self._mode_label = mode_label
        self._source_entity_id = f"select.{device_name}_priority_control_device"
        self.entity_id = f"switch.{device_name}_{slug}_device"
        self._attr_unique_id = f"{device_name}_{slug}_device"
        self._attr_suggested_object_id = f"{device_name}_{slug}_device"
        self._attr_translation_key = slug
        self._attr_icon = icon
        self._attr_is_on = False
        self._attr_available = False

    async def async_added_to_hass(self) -> None:
        """Sync initial state and subscribe to source-select changes."""
        await super().async_added_to_hass()
        await self._async_refresh_from_source()
        self.async_on_remove(
            async_track_state_change_event(
                self.hass,
                [self._source_entity_id],
                self._handle_source_state_change,
            )
        )

    @callback
    def _handle_source_state_change(self, event) -> None:
        """Mirror source-select updates into the switch state."""
        self._apply_source_state(event.data.get("new_state"))
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """Refresh from the source select entity."""
        await self._async_refresh_from_source()

    async def _async_refresh_from_source(self) -> None:
        """Load the latest state from the source select entity."""
        self._apply_source_state(self.hass.states.get(self._source_entity_id))

    def _apply_source_state(self, state: State | None) -> None:
        """Map the current select option to switch ON/OFF."""
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            self._attr_available = False
            self._attr_is_on = False
            return

        self._attr_available = True
        self._attr_is_on = state.state == self._mode_label

    async def async_turn_on(self, **kwargs) -> None:
        """Activate this priority mode."""
        await self.hass.services.async_call(
            "select",
            "select_option",
            {
                "entity_id": self._source_entity_id,
                "option": self._mode_label,
            },
            blocking=True,
        )
        self._attr_available = True
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        """No-op: priority modes are selected explicitly, not deselected.

        The user can activate another mode via its own toggle. Keeping this
        as a no-op avoids inventing an implicit fallback target.
        """
        await self._async_refresh_from_source()
        self.async_write_ha_state()


@dataclass
class _ScheduleDraftRestoreData(ExtraStoredData):
    """Persisted bookkeeping for the schedule-enabled draft switch.

    Restoring the on/off state alone is not enough: after a restart a *clean*
    draft must re-adopt the live HR1082 state, while a *dirty* draft (a pending
    manual edit) must survive untouched until the next Activate. The dirty
    marker therefore has to outlive a restart alongside the on/off value.
    """

    draft_dirty: bool

    def as_dict(self) -> dict[str, bool]:
        """Return a JSON-serialisable representation for restore storage."""
        return {"draft_dirty": self.draft_dirty}


class PVAutonomyGridFirstScheduleEnabledDraft(SwitchEntity, RestoreEntity):
    """Draft-only switch for Grid First Schedule Enabled.

    This is a local draft field — toggling it does NOT write to HR1082.
    The value is committed to the inverter by the
    ``activate_grid_first_draft`` service.

    A pending (dirty) draft edit and its on/off value are restored across HA
    restarts via RestoreEntity, so a manual edit is not silently reverted to
    the live source state on the next startup.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_has_entity_name = True

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        device_name: str,
    ) -> None:
        """Initialize the draft switch."""
        self.hass = hass
        self._entry_id = entry.entry_id
        self._device_name = device_name
        self._source_entity_id = f"switch.{device_name}_grid_first_timeslot_1_enabled_device"
        self.entity_id = f"switch.{device_name}_grid_first_schedule_enabled_draft"
        self._attr_unique_id = f"{device_name}_grid_first_schedule_enabled_draft"
        self._attr_suggested_object_id = f"{device_name}_grid_first_schedule_enabled_draft"
        self._attr_translation_key = "grid_first_schedule_enabled_draft"
        self._attr_icon = "mdi:calendar-check"
        self._attr_is_on = False
        self._attr_available = False
        self._draft_dirty = False
        self._pending_commit_value: bool | None = None
        self._pending_commit_until = 0.0

    @property
    def extra_restore_state_data(self) -> _ScheduleDraftRestoreData:
        """Persist the dirty marker so a pending edit survives a restart."""
        return _ScheduleDraftRestoreData(self._draft_dirty)

    async def async_added_to_hass(self) -> None:
        """Restore any pending draft edit, then track the live switch."""
        await super().async_added_to_hass()
        _GRID_FIRST_SCHEDULE_DRAFT_INSTANCES[self.entity_id] = self
        await self._async_restore_draft_state()
        # Adopt the live HR1082 state only when no dirty edit was restored.
        # _sync_from_source_if_clean() is a no-op while dirty, so a restored
        # pending edit is never overwritten by the live source.
        self._sync_from_source_if_clean()
        self.async_on_remove(
            async_track_state_change_event(
                self.hass,
                [self._source_entity_id],
                self._handle_source_state_change,
            )
        )

    async def _async_restore_draft_state(self) -> None:
        """Restore a pending draft edit (dirty marker + on/off) across restarts.

        Fail-safe to a clean draft: when no dirty edit was persisted, or the
        last state is missing/unavailable, the draft is left clean so the live
        HR1082 state is re-adopted by ``_sync_from_source_if_clean()``.
        """
        last_extra = await self.async_get_last_extra_data()
        if last_extra is None:
            return
        if not bool(last_extra.as_dict().get("draft_dirty", False)):
            return

        last_state = await self.async_get_last_state()
        if last_state is None or last_state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return

        self._draft_dirty = True
        self._attr_available = True
        self._attr_is_on = last_state.state == "on"
        self._pending_commit_value = None
        self._pending_commit_until = 0.0

    async def async_will_remove_from_hass(self) -> None:
        """Remove this entity from the runtime lookup table."""
        _GRID_FIRST_SCHEDULE_DRAFT_INSTANCES.pop(self.entity_id, None)
        await super().async_will_remove_from_hass()

    @callback
    def _handle_source_state_change(self, event) -> None:
        """Track live HR1082 while no local draft edit is pending."""
        if self._sync_from_source_if_clean():
            self.async_write_ha_state()

    def _sync_from_source_if_clean(self) -> bool:
        """Sync draft state from live HR1082 when no local edit is pending."""
        if self._draft_dirty:
            return False

        state = self.hass.states.get(self._source_entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            changed = self._attr_available or self._attr_is_on
            self._attr_available = False
            self._attr_is_on = False
            return changed

        is_on = state.state == "on"
        now = monotonic()
        if (
            self._pending_commit_value is not None
            and now < self._pending_commit_until
            and is_on != self._pending_commit_value
        ):
            return False

        if is_on == self._pending_commit_value or now >= self._pending_commit_until:
            self._pending_commit_value = None

        changed = (not self._attr_available) or (self._attr_is_on != is_on)
        self._attr_available = True
        self._attr_is_on = is_on
        return changed

    async def async_update(self) -> None:
        """Periodic refresh from the live schedule-enabled switch."""
        self._sync_from_source_if_clean()

    async def async_turn_on(self, **kwargs) -> None:
        """Set draft to enabled (no Modbus write)."""
        self._attr_available = True
        self._attr_is_on = True
        self._draft_dirty = True
        self._pending_commit_value = None
        self._pending_commit_until = 0.0
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        """Set draft to disabled (no Modbus write)."""
        self._attr_available = True
        self._attr_is_on = False
        self._draft_dirty = True
        self._pending_commit_value = None
        self._pending_commit_until = 0.0
        self.async_write_ha_state()

    def mark_committed(self, value: bool | None = None) -> None:
        """Reset draft mode after a successful Grid First commit."""
        self._draft_dirty = False
        if value is not None:
            self._attr_is_on = value
            self._attr_available = True
            self._pending_commit_value = value
            self._pending_commit_until = monotonic() + _COMMIT_SETTLE_SECONDS
        self.async_write_ha_state()


def get_grid_first_schedule_enabled_draft(
    entity_id: str,
) -> PVAutonomyGridFirstScheduleEnabledDraft | None:
    """Return the live Grid First schedule draft switch if available."""
    return _GRID_FIRST_SCHEDULE_DRAFT_INSTANCES.get(entity_id)


def _require_write_target(hass: HomeAssistant, entity_id: str) -> None:
    """Raise unless a Grid First write target has a usable state.

    Same rule as ``_read_required_number_state``: no state, ``unknown`` or
    ``unavailable`` counts as missing. The message names the entity, so the
    user sees which control Home Assistant does not have (#364).
    """
    state = hass.states.get(entity_id)
    if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        raise HomeAssistantError(f"Grid First write target unavailable: {entity_id}")


def _read_required_number_state(
    hass: HomeAssistant,
    entity_id: str,
    *,
    label: str,
) -> float:
    """Read a required numeric state from Home Assistant."""
    state = hass.states.get(entity_id)
    if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        raise HomeAssistantError(f"{label} unavailable")
    try:
        return float(state.state)
    except (TypeError, ValueError) as exc:
        raise HomeAssistantError(f"{label} invalid: {state.state}") from exc


def _read_required_draft_time(
    hass: HomeAssistant,
    entity_id: str,
    *,
    label: str,
) -> dt_time:
    """Read a required Grid First slot time from the live entity instance."""
    entity = get_grid_first_time_entity(entity_id)
    if entity is not None and entity.native_value is not None:
        return entity.native_value

    state = hass.states.get(entity_id)
    if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        raise HomeAssistantError(f"{label} unavailable")
    try:
        return dt_time.fromisoformat(state.state)
    except (TypeError, ValueError) as exc:
        raise HomeAssistantError(f"{label} invalid: {state.state}") from exc


def _read_required_schedule_enabled(
    hass: HomeAssistant,
    entity_id: str,
) -> bool:
    """Read the current Grid First schedule draft state."""
    entity = get_grid_first_schedule_enabled_draft(entity_id)
    if entity is not None:
        if not entity.available:
            raise HomeAssistantError("Schedule Enabled unavailable")
        return entity.is_on

    state = hass.states.get(entity_id)
    if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        raise HomeAssistantError("Schedule Enabled unavailable")
    return state.state == "on"


async def async_commit_grid_first_draft(
    hass: HomeAssistant,
    *,
    device_name: str,
) -> None:
    """Commit the full Grid First draft bundle to the inverter.

    The dashboard does not call this; it stays for the service of the Ops
    Contract. This helper writes the full bundle in Growatt-like order so the
    inverter sees a coherent Grid First setup.
    Fail-closed: a missing write target or a missing/invalid required input
    raises HomeAssistantError BEFORE any service call is issued, so no part
    of the bundle is written. A start equal to the stop raises the same way,
    with a translated message, whether Schedule Enabled is on or off (E17).
    """
    priority_entity_id = f"select.{device_name}_priority_control_device"
    discharge_rate_entity_id = f"number.{device_name}_grid_first_discharge_power_rate_device"
    stop_soc_entity_id = f"number.{device_name}_grid_first_stop_soc_device"
    start_number_entity_id = f"number.{device_name}_grid_first_timeslot_1_start_device"
    stop_number_entity_id = f"number.{device_name}_grid_first_timeslot_1_stop_device"
    enable_switch_entity_id = f"switch.{device_name}_grid_first_timeslot_1_enabled_device"
    draft_start_entity_id = f"time.{device_name}_grid_first_timeslot_1_start_time"
    draft_stop_entity_id = f"time.{device_name}_grid_first_timeslot_1_stop_time"
    draft_enabled_entity_id = f"switch.{device_name}_grid_first_schedule_enabled_draft"

    # Validate ALL inputs before any write. Every write target first (#364):
    # one that is missing stops the bundle before any part of it is written.
    for target_entity_id in (
        discharge_rate_entity_id,
        stop_soc_entity_id,
        start_number_entity_id,
        stop_number_entity_id,
        enable_switch_entity_id,
        priority_entity_id,
    ):
        _require_write_target(hass, target_entity_id)
    # A time that still waits for the controller would be written back old.
    for time_entity_id in (draft_start_entity_id, draft_stop_entity_id):
        require_confirmed_slot_time(time_entity_id)

    discharge_rate = _read_required_number_state(
        hass,
        discharge_rate_entity_id,
        label="Grid First Discharge Rate",
    )
    stop_soc = _read_required_number_state(
        hass,
        stop_soc_entity_id,
        label="Grid First Stop Discharge SoC",
    )
    start_time = _read_required_draft_time(
        hass,
        draft_start_entity_id,
        label="Grid First Slot 1 Start",
    )
    stop_time = _read_required_draft_time(
        hass,
        draft_stop_entity_id,
        label="Grid First Slot 1 Stop",
    )
    slot_enabled = _read_required_schedule_enabled(hass, draft_enabled_entity_id)

    start_encoded = _encode_time_to_register(start_time)
    stop_encoded = _encode_time_to_register(stop_time)
    # [A-2c E17] Compared as the register values, as the firmware compares
    # them; seconds do not count.
    if start_encoded == stop_encoded:
        raise HomeAssistantError(
            _GRID_FIRST_START_EQUALS_STOP_MSG,
            translation_domain=DOMAIN,
            translation_key=_TK_GRID_FIRST_START_EQUALS_STOP,
        )

    _LOGGER.info(
        "Grid First commit: %s rate=%s stop_soc=%s start=%02d:%02d(%d) stop=%02d:%02d(%d) enabled=%s",
        device_name,
        discharge_rate,
        stop_soc,
        start_time.hour,
        start_time.minute,
        start_encoded,
        stop_time.hour,
        stop_time.minute,
        stop_encoded,
        slot_enabled,
    )

    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": discharge_rate_entity_id, "value": discharge_rate},
        blocking=True,
    )
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": stop_soc_entity_id, "value": stop_soc},
        blocking=True,
    )
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": start_number_entity_id, "value": start_encoded},
        blocking=True,
    )
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": stop_number_entity_id, "value": stop_encoded},
        blocking=True,
    )
    await hass.services.async_call(
        "switch",
        "turn_on" if slot_enabled else "turn_off",
        {"entity_id": enable_switch_entity_id},
        blocking=True,
    )
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": priority_entity_id, "option": _GRID_FIRST_ACTIVATE},
        blocking=True,
    )

    start_entity = get_grid_first_time_entity(draft_start_entity_id)
    if start_entity is not None:
        start_entity.mark_committed(start_time)
    stop_entity = get_grid_first_time_entity(draft_stop_entity_id)
    if stop_entity is not None:
        stop_entity.mark_committed(stop_time)
    schedule_entity = get_grid_first_schedule_enabled_draft(draft_enabled_entity_id)
    if schedule_entity is not None:
        schedule_entity.mark_committed(slot_enabled)
