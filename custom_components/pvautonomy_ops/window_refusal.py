"""Explain unsuccessful attempts to enable Battery First or Grid First window 1.

Reasons are inferred from Home Assistant states, not reported by the inverter.
Only explicit entity IDs are matched. We do not resolve device_id or area_id
targets. No switch state change is required to start an attempt.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import event, translation

from .const import DOMAIN
from .dashboard_builder import _firmware_entity_id, _load_entity_id_map

_LOGGER = logging.getLogger(__name__)
_REFUSAL_CHECK_SECONDS = 10.0
_OTHER = {"battery_first": "grid_first", "grid_first": "battery_first"}
_ENGLISH = {
    "window_refused_title": "{window} not switched on",
    "window_name_battery_first": "Battery First window 1",
    "window_name_grid_first": "Grid First slot 1",
    "window_refused_unavailable": (
        "The controller did not answer. Check that it is online, then try again."
    ),
    "window_refused_times_unknown": (
        "The times are not known yet, for example right after a restart of the controller. "
        "Wait a few minutes, then try again."
    ),
    "window_refused_equal_times": (
        "Start and stop are both {start}. Set different times, then switch Schedule "
        "Enabled on."
    ),
    "window_refused_overlap": (
        "It overlaps {other} ({other_start}–{other_stop}), which is on. The inverter "
        "accepts only windows that do not overlap. Change the times or switch {other} off."
    ),
    "window_refused_refused": (
        "The inverter refused it. Check the times of both windows and the ESPHome log."
    ),
}


def _state(hass: HomeAssistant, entity_id: str) -> str | None:
    state = hass.states.get(entity_id)
    return state.state if state is not None else None


def _time(raw: str | None) -> time | None:
    """Accept integer registers, including HA number strings like '256.0'."""
    if raw is None:
        return None
    try:
        value = float(raw)
        if not value.is_integer():
            return None
        hour, minute = divmod(int(value), 256)
        return time(hour, minute)
    except (TypeError, ValueError, OverflowError):
        return None


def _contains(start: time, stop: time, point: time) -> bool:
    """Include the stop minute, wrapping at midnight."""
    if start <= stop:
        return start <= point <= stop
    return point >= start or point <= stop


def _entity_id(device: str, window: str, field: str) -> str:
    domain = "switch" if field == "enabled" else "number"
    return f"{domain}.{device}_{window}_timeslot_1_{field}_device"


def _reason(hass: HomeAssistant, device: str, window: str) -> tuple[str, dict[str, str]]:
    """Take one snapshot before awaiting translations."""

    def read(which: str, field: str) -> str | None:
        return _state(hass, _entity_id(device, which, field))

    if read(window, "enabled") in (None, "unavailable", "unknown"):
        return "unavailable", {}
    start = _time(read(window, "start"))
    stop = _time(read(window, "stop"))
    if start is None or stop is None:
        return "times_unknown", {}
    if start == stop:
        return "equal_times", {"start": start.strftime("%H:%M")}
    other = _OTHER[window]
    if read(other, "enabled") == "on":
        begin = _time(read(other, "start"))
        end = _time(read(other, "stop"))
        # Two closed arcs on a clock overlap iff one contains the other's start.
        if begin is not None and end is not None and (
            _contains(start, stop, begin) or _contains(begin, end, start)
        ):
            return "overlap", {
                "other_start": begin.strftime("%H:%M"),
                "other_stop": end.strftime("%H:%M"),
            }
    return "refused", {}


class _Window:
    """One replaceable timer per window, including a possible early read-back."""

    def __init__(self, hass: HomeAssistant, entry_id: str, device: str, window: str) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.device = device
        self.window = window
        self.switch = _entity_id(device, window, "enabled")
        self.notice = f"{DOMAIN}_window_refused_{device}_{window}"
        self.called_at: datetime | None = None
        self.cancel_timer: CALLBACK_TYPE | None = None
        self.delivery: asyncio.Task[None] | None = None
        self.forwarding_toggle: asyncio.TimerHandle | None = None

    def _matches_registry(self) -> bool:
        """Apply the time platform's #279 rule to both windows, including the peer."""
        mapping = _load_entity_id_map(self.hass, self.device, entry_id=self.entry_id)
        for window in _OTHER:
            for field in ("enabled", "start", "stop"):
                reg_id = f"{window}_timeslot_1_{field}"
                expected = _entity_id(self.device, window, field)
                domain = expected.partition(".")[0]
                if _firmware_entity_id(self.device, reg_id, domain, mapping) != expected:
                    _LOGGER.debug(
                        "Window entity mismatch: device=%s window=%s",
                        self.device, self.window,
                    )
                    return False
        return True

    @callback
    def cancel(self) -> None:
        self.called_at = None
        if self.forwarding_toggle is not None:
            self.forwarding_toggle.cancel()
            self.forwarding_toggle = None
        if self.cancel_timer is not None:
            self.cancel_timer()
            self.cancel_timer = None
        if self.delivery is not None:
            self.delivery.cancel()
            self.delivery = None

    @callback
    def called(self, domain: str, service: str, time_fired: datetime) -> None:
        # HA dispatches homeassistant.toggle to switch.toggle via gather.
        # Ignore that echo only through the next loop turn.
        if self.forwarding_toggle is not None and (domain, service) == ("switch", "toggle"):
            self.forwarding_toggle.cancel()
            self.forwarding_toggle = None
            return
        waiting = self.cancel_timer is not None
        self.cancel()
        if (domain, service) == ("homeassistant", "toggle"):
            self.forwarding_toggle = asyncio.get_running_loop().call_later(
                0, setattr, self, "forwarding_toggle", None
            )
        if service == "turn_off" or (
            service == "toggle" and (waiting or _state(self.hass, self.switch) != "off")
        ):
            return
        if not self._matches_registry():
            return

        @callback
        def deadline(_now) -> None:
            self.evaluate()

        self.called_at = time_fired
        self.cancel_timer = event.async_call_later(
            self.hass, _REFUSAL_CHECK_SECONDS, deadline
        )

    @callback
    def changed(self, change: Event) -> None:
        if self.called_at is None:
            return
        old, new = change.data["old_state"], change.data["new_state"]
        # HA can deliver an earlier OFF after the service call. On a tie
        # leave the deadline in charge, too.
        if (
            old is not None and old.state == "on"
            and new is not None and new.state == "off"
            and new.last_changed > self.called_at
        ):
            self.evaluate()

    @callback
    def evaluate(self) -> None:
        self.cancel()
        if not self._matches_registry():
            return
        if _state(self.hass, self.switch) == "on":
            persistent_notification.async_dismiss(self.hass, self.notice)
            return
        reason, values = _reason(self.hass, self.device, self.window)
        self.delivery = self.hass.async_create_task(self._notify(reason, values))

    async def _notify(self, reason: str, values: dict[str, str]) -> None:
        try:
            texts = await translation.async_get_translations(
                self.hass, self.hass.config.language, "exceptions", {DOMAIN}
            )
        except Exception:  # A missing catalogue must not hide the refusal.
            texts = {}

        prefix = f"component.{DOMAIN}.exceptions."
        # Keep names, title and explanation in one language on partial installs.
        messages = {key: texts.get(f"{prefix}{key}.message", "") for key in _ENGLISH}
        if not all(messages.values()):
            messages = _ENGLISH

        title = messages["window_refused_title"].format(
            window=messages[f"window_name_{self.window}"]
        )
        body = messages[f"window_refused_{reason}"].format(
            other=messages[f"window_name_{_OTHER[self.window]}"], **values
        )
        # An entity may have been renamed while translations were loading.
        if not self._matches_registry():
            return
        persistent_notification.async_create(
            self.hass, body, title=title, notification_id=self.notice
        )
        _LOGGER.info(
            "Window not switched on: device=%s window=%s reason=%s",
            self.device, self.window, reason,
        )


@callback
def async_watch_windows(hass: HomeAssistant, entry: ConfigEntry, device: str) -> None:
    """Watch only calls explicitly targeting this device's two enable switches."""
    windows = [_Window(hass, entry.entry_id, device, name) for name in _OTHER]

    @callback
    def called(call: Event) -> None:
        domain = call.data.get("domain")
        if domain not in ("switch", "homeassistant"):
            return
        service = call.data.get("service")
        if service not in ("turn_on", "turn_off", "toggle"):
            return
        targets = call.data.get("service_data", {}).get("entity_id")
        if isinstance(targets, str):
            targets = [targets]
        if isinstance(targets, list):
            for window in windows:
                if window.switch in targets:
                    window.called(domain, service, call.time_fired)

    for window in windows:
        entry.async_on_unload(window.cancel)
        entry.async_on_unload(
            event.async_track_state_change_event(hass, [window.switch], window.changed)
        )
    entry.async_on_unload(hass.bus.async_listen(EVENT_CALL_SERVICE, called))
