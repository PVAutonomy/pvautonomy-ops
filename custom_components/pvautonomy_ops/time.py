"""PVAutonomy Ops time entities for window 1 of Battery First and Grid First.

Expose the slot start and stop as native Home Assistant time entities. Each
one mirrors its firmware number. A change is written to that number at once,
and only while the window's Schedule Enabled switch is off; switching the
window on writes start, stop and enable together (firmware).

Changes of one field are written one after the other, in the order of the
calls, and each returns only when the number reports its value. Number and
switch are the entity IDs built from the device name (Ops Contract). Before
each write both are checked against the bound device's entity registry with
the dashboard's rule (#279). Confirmation checks only the number.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import time as dt_time
from weakref import WeakValueDictionary

from homeassistant.components.time import TimeEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event

from .const import DOMAIN
from .dashboard_builder import (
    _firmware_entity_id,
    _load_entity_id_map,
    load_registry,
)
from .entity_cleanup import (
    cleanup_previous_helper_entities,
    cleanup_unsupported_wrapper_entities,
    heal_grid_first_time_entities,
)
from .helper_names import async_resolve_helper_device_names
from .window_refusal import async_watch_windows

_LOGGER = logging.getLogger(__name__)

# No limit on parallel calls: the entity queues its inputs itself and has to
# know of every one that waits.
PARALLEL_UPDATES = 0

_TIME_ENTITY_SUFFIX = "_time"
_SOURCE_ENTITY_SUFFIX = "_device"
_SLOT_TIME_METRICS: tuple[str, ...] = (
    "grid_first_timeslot_1_start",
    "grid_first_timeslot_1_stop",
    "battery_first_timeslot_1_start",
    "battery_first_timeslot_1_stop",
)
# Refusals of a time change. The English text is the fallback; the catalogues
# carry it under ``exceptions``.
_TK_SCHEDULE_ENABLED_ON = "slot_times_schedule_enabled_on"
_SCHEDULE_ENABLED_ON_MSG = "Switch Schedule Enabled off to change the times."
_TK_SCHEDULE_ENABLED_UNAVAILABLE = "slot_times_schedule_enabled_unavailable"
_SCHEDULE_ENABLED_UNAVAILABLE_MSG = (
    "Schedule Enabled is not available. The times were not changed."
)
_TK_ENTITY_MISMATCH = "slot_times_entity_mismatch"
_ENTITY_MISMATCH_MSG = (
    "The time was not changed: the entity IDs of this window in Home Assistant "
    "do not match the controller."
)
# Shared budget for the service call and the number's report.
_CONFIRM_TIMEOUT_SECONDS = 10.0
_TK_NOT_CONFIRMED = "slot_times_not_confirmed"
_NOT_CONFIRMED_MSG = (
    "The controller did not confirm the time. Check it before you switch "
    "Schedule Enabled on."
)
_TK_CONFIRMATION_PENDING = "slot_times_confirmation_pending"
_CONFIRMATION_PENDING_MSG = (
    "A time is still waiting for the controller. Nothing was written. "
    "Try again in a moment."
)
_TIME_ENTITY_INSTANCES: "WeakValueDictionary[str, PVAutonomySlotTimeEntity]" = (
    WeakValueDictionary()
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up PVAutonomy time entities from a ConfigEntry."""
    # M3A/#169 WP1: the installation anchor owns no entities.
    from .installation_anchor import is_installation_anchor

    if is_installation_anchor(entry):
        return

    if _is_legacy_yaml_import_entry(entry):
        _LOGGER.info(
            "Skipping time entity setup for legacy import entry %s",
            entry.entry_id[:8],
        )
        return

    names = await async_resolve_helper_device_names(hass, entry)
    device_name = names.name
    if not device_name:
        _LOGGER.warning(
            "Skipping time entity setup for entry %s: selected device unavailable",
            entry.entry_id[:8],
        )
        return

    if names.previous:
        try:
            cleanup_previous_helper_entities(
                hass, names.previous, entry.entry_id, domain="time"
            )
        except Exception:  # noqa: BLE001 — defensive: cleanup is best-effort
            pass

    features = await _load_device_features(hass, entry)
    has_battery = features.get("battery_storage", True)

    if not has_battery:
        _LOGGER.info(
            "Skipping slot time entities for entry %s "
            "(features.battery_storage=False, device=%s)",
            entry.entry_id[:8],
            device_name,
        )
        try:
            cleanup_unsupported_wrapper_entities(hass, device_name, entry.entry_id)
        except Exception:  # noqa: BLE001 — defensive: cleanup is best-effort
            pass
        return

    try:
        healing_result = heal_grid_first_time_entities(hass, device_name, entry.entry_id)
    except Exception:  # noqa: BLE001 — defensive: heal is best-effort
        healing_result = None
    if healing_result is not None and (healing_result.deleted_count or healing_result.errors):
        _LOGGER.info(
            "Grid First time self-heal for %s: deleted=%d errors=%d",
            device_name,
            healing_result.deleted_count,
            len(healing_result.errors),
        )

    async_add_entities(
        [
            PVAutonomySlotTimeEntity(hass, entry, device_name, metric)
            for metric in _SLOT_TIME_METRICS
        ],
        True,
    )
    async_watch_windows(hass, entry, device_name)


def _is_legacy_yaml_import_entry(entry: ConfigEntry) -> bool:
    """Return True for the old YAML import entry that must not emit runtime entities."""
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


def _encode_time_to_register(value: dt_time) -> int:
    """Encode an HH:MM time into Growatt's U_WORD time format."""
    return (value.hour << 8) + value.minute


def _decode_register_to_time(raw_value: int) -> dt_time | None:
    """Decode Growatt's U_WORD time format into a Python time."""
    hour = (raw_value >> 8) & 0xFF
    minute = raw_value & 0xFF
    if hour > 23 or minute > 59:
        return None
    return dt_time(hour=hour, minute=minute)


def _merge_partial_time_write(
    previous: dt_time | None,
    incoming: dt_time,
    *,
    now_monotonic: float,
    pending_until: float,
) -> dt_time:
    """Merge split hour/minute edits from HA's time picker.

    Some clients emit two rapid writes when editing a time field, e.g.
    ``23:00`` followed by ``00:59``. During the short write window we merge
    the second partial value with the previous optimistic target so
    ``23:59`` is preserved instead of collapsing to ``00:59``.
    """
    if previous is None or now_monotonic > pending_until:
        return incoming

    if incoming.hour == 0 and previous.hour != 0 and incoming.minute != previous.minute:
        return dt_time(hour=previous.hour, minute=incoming.minute)

    if (
        incoming.minute == 0
        and previous.minute != 0
        and incoming.hour != previous.hour
    ):
        return dt_time(hour=incoming.hour, minute=previous.minute)

    return incoming


def _should_delay_partial_time_write(
    previous: dt_time | None,
    incoming: dt_time,
) -> bool:
    """Return True when a first hour-only edit likely shouldn't write yet."""
    del previous
    return incoming.minute == 0 and incoming.hour != 0


def get_grid_first_time_entity(entity_id: str) -> "PVAutonomySlotTimeEntity | None":
    """Return the live slot time entity instance if available."""
    return _TIME_ENTITY_INSTANCES.get(entity_id)


def require_confirmed_slot_time(entity_id: str) -> None:
    """Raise while a change of this time entity runs or waits its turn.

    Until then the firmware number may still hold the previous time.
    """
    entity = get_grid_first_time_entity(entity_id)
    if entity is not None and entity.awaiting_confirmation:
        raise _refusal(_CONFIRMATION_PENDING_MSG, _TK_CONFIRMATION_PENDING)


def _refusal(message: str, translation_key: str) -> HomeAssistantError:
    """A translated error; ``message`` is the English fallback."""
    return HomeAssistantError(
        message, translation_domain=DOMAIN, translation_key=translation_key
    )


def _register_value(state) -> int | None:
    """The register value of a number state, ``None`` without one."""
    if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None
    try:
        return int(round(float(state.state)))
    except (TypeError, ValueError, OverflowError):
        return None


class _PendingWrite:
    """The write that waits for the number to report ``target``."""

    def __init__(self, target: int) -> None:
        self.target = target
        # True: confirmed. False: given up.
        self.done: asyncio.Future[bool] = asyncio.get_running_loop().create_future()

    def finish(self, result: bool) -> None:
        if not self.done.done():
            self.done.set_result(result)


class PVAutonomySlotTimeEntity(TimeEntity):
    """Start or stop of window 1, Battery First or Grid First.

    The value is the firmware number's, read as hour * 256 + minute. A number
    that is missing, ``unknown``, ``unavailable`` or not the one the entity
    registry knows for this register makes the entity unavailable. A number
    that is no valid time leaves it available with an unknown value, so that
    the user can correct it.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_has_entity_name = True

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        device_name: str,
        metric: str,
    ) -> None:
        """Initialize the slot time entity."""
        window, edge = metric.rsplit("_", 1)
        self.hass = hass
        self._entry_id = entry.entry_id
        self._metric = metric
        self._device_name = device_name
        self._source_entity_id = f"number.{device_name}_{metric}{_SOURCE_ENTITY_SUFFIX}"
        self._enable_reg_id = f"{window}_enabled"
        self._enable_entity_id = (
            f"switch.{device_name}_{self._enable_reg_id}{_SOURCE_ENTITY_SUFFIX}"
        )
        # Writes of this field, one at a time and in the order of the calls.
        self._write_lock = asyncio.Lock()
        self._inputs = 0  # running or waiting their turn
        self._removals = 0
        self._pending: _PendingWrite | None = None
        self.entity_id = f"time.{device_name}_{metric}{_TIME_ENTITY_SUFFIX}"
        self._attr_unique_id = f"{device_name}_{metric}{_TIME_ENTITY_SUFFIX}"
        self._attr_suggested_object_id = f"{device_name}_{metric}{_TIME_ENTITY_SUFFIX}"
        self._attr_translation_key = f"{metric}{_TIME_ENTITY_SUFFIX}"
        self._attr_icon = "mdi:clock-start" if edge == "start" else "mdi:clock-end"
        self._attr_native_value: dt_time | None = None
        self._attr_available = False

    async def async_added_to_hass(self) -> None:
        """Load the value of the firmware number and follow its changes."""
        await super().async_added_to_hass()
        _TIME_ENTITY_INSTANCES[self.entity_id] = self
        self._sync_from_source()
        self.async_on_remove(
            async_track_state_change_event(
                self.hass,
                [self._source_entity_id],
                self._handle_source_state_change,
            )
        )

    async def async_will_remove_from_hass(self) -> None:
        """Remove this entity from the runtime lookup table."""
        _TIME_ENTITY_INSTANCES.pop(self.entity_id, None)
        self._removals += 1
        if self._pending is not None:
            self._pending.finish(False)
        await super().async_will_remove_from_hass()

    @property
    def awaiting_confirmation(self) -> bool:
        """True while any change of this field runs or waits its turn."""
        return self._inputs > 0

    @callback
    def _handle_source_state_change(self, event) -> None:
        """Mirror a change of the firmware number and confirm a waiting write."""
        if self._sync_from_source():
            self.async_write_ha_state()
        self._confirm(_register_value(event.data.get("new_state")))

    def _confirm(self, reported: int | None) -> None:
        """End the waiting write when the number reports its value.

        A number that no longer belongs to this register at that moment
        confirms nothing: the write ends with an error.
        """
        pending = self._pending
        if pending is None or reported != pending.target:
            return
        pending.finish(
            self._is_registered_as("number", self._metric, self._load_map())
        )

    def _is_registered_as(
        self,
        domain: str,
        reg_id: str,
        entity_id_map: dict[tuple[str, str], str] | None,
    ) -> bool:
        """True when the ID built for ``reg_id`` is that register's entity.

        False when the registry of the bound device has the built ID under
        another name, or the expected name under another ID. Without a bound
        device or a hit the built ID applies. A renamed ID is not followed.
        """
        built = f"{domain}.{self._device_name}_{reg_id}{_SOURCE_ENTITY_SUFFIX}"
        return (
            _firmware_entity_id(self._device_name, reg_id, domain, entity_id_map)
            == built
        )

    def _load_map(self) -> dict[tuple[str, str], str] | None:
        return _load_entity_id_map(
            self.hass, self._device_name, entry_id=self._entry_id
        )

    def _sync_from_source(self) -> bool:
        """Take over the firmware number; return True when something changed."""
        raw_value = _register_value(self.hass.states.get(self._source_entity_id))
        available = raw_value is not None and self._is_registered_as(
            "number", self._metric, self._load_map()
        )
        value = _decode_register_to_time(raw_value) if available else None
        changed = (self._attr_available, self._attr_native_value) != (available, value)
        self._attr_available = available
        self._attr_native_value = value
        return changed

    async def async_update(self) -> None:
        """Periodic re-sync from the firmware number."""
        self._sync_from_source()

    async def async_set_value(self, value: dt_time) -> None:
        """Write the time to the firmware number while the window is off.

        A call waits until the earlier ones of this field are confirmed or
        have failed. When it is its turn: with Schedule Enabled on, or without
        a state of that switch, nothing is written and the user sees why. The
        same when the number or the switch is not the registered one, or
        when the entity was removed while queued. The service call and the
        number's confirmation share one ``_CONFIRM_TIMEOUT_SECONDS`` deadline.
        After cancellation or timeout a late report can still change the
        value shown and used when switching the window on.
        """
        removals = self._removals
        # Counted before the first await, so that the service sees it.
        self._inputs += 1
        try:
            async with self._write_lock:
                if removals != self._removals:
                    raise _refusal(_NOT_CONFIRMED_MSG, _TK_NOT_CONFIRMED)
                self._require_writable()
                target = _encode_time_to_register(value)
                # Set before the write: the report may arrive during the call.
                pending = self._pending = _PendingWrite(target)
                try:
                    async with asyncio.timeout(_CONFIRM_TIMEOUT_SECONDS):
                        await self.hass.services.async_call(
                            "number",
                            "set_value",
                            {"entity_id": self._source_entity_id, "value": target},
                            blocking=True,
                        )
                        state = self.hass.states.get(self._source_entity_id)
                        self._confirm(_register_value(state))
                        if not await pending.done:
                            raise _refusal(_NOT_CONFIRMED_MSG, _TK_NOT_CONFIRMED)
                except TimeoutError:
                    raise _refusal(_NOT_CONFIRMED_MSG, _TK_NOT_CONFIRMED) from None
                finally:
                    self._pending = None
        finally:
            self._inputs -= 1

    def _require_writable(self) -> None:
        """Raise unless number and switch are registered and the window off."""
        entity_id_map = self._load_map()
        if not self._is_registered_as("number", self._metric, entity_id_map):
            if self._sync_from_source():
                self.async_write_ha_state()
            raise _refusal(_ENTITY_MISMATCH_MSG, _TK_ENTITY_MISMATCH)
        state = None
        if self._is_registered_as("switch", self._enable_reg_id, entity_id_map):
            state = self.hass.states.get(self._enable_entity_id)
        enabled = None if state is None else state.state
        if enabled == "on":
            raise _refusal(_SCHEDULE_ENABLED_ON_MSG, _TK_SCHEDULE_ENABLED_ON)
        if enabled != "off":
            raise _refusal(
                _SCHEDULE_ENABLED_UNAVAILABLE_MSG, _TK_SCHEDULE_ENABLED_UNAVAILABLE
            )

    def mark_committed(self, value: dt_time | None = None) -> None:
        """Called by ``activate_grid_first_draft`` after its writes.

        The entity keeps mirroring the firmware number; ``value`` is not taken
        over.
        """
        self._sync_from_source()
        self.async_write_ha_state()
