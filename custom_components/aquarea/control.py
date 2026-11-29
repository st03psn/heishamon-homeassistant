"""Control modules in Home Assistant: inputs, cadence, shadow decisions.

The loop builds a snapshot from the hub and the configured sensors, runs the
engine on relevant changes and every minute, and keeps the decisions for the
entities. Nothing is written to the heat pump: decisions go to a
ShadowWriter. The live write path (LiveWriter, over the command bundle of
the firmware) is a separate layer that a later version fills in.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any, Optional, Protocol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .bundle_client import BundleClient
from .const import (
    CONF_CONTROL_OUTDOOR_SENSOR,
    CONF_CONTROL_ROOM_SENSOR,
    CONF_CONTROL_SECOND_ROOM_SENSOR,
    CONF_CONTROL_SHADOW,
    CONTROL_MODULE_OPTIONS,
    DOMAIN,
)
from .hub import HeatPumpHub
from .logic.control.arbiter import Decision
from .logic.control.engine import ControlEngine
from .logic.control.model import Actuator, ControlSnapshot, QuietSetting, Reason, value_as_data
from .logic.control.params import ControlParams
from .logic.state import COOLING_MODES

_LOGGER = logging.getLogger(__name__)

INTERVAL = timedelta(seconds=60)

STATE_STORE_VERSION = 1
# a changed state is written after this many seconds (and on unload and shutdown)
SAVE_DELAY = 30


def control_storage_key(entry_id: str) -> str:
    """Key of the file with the control state of one config entry."""
    return f"{DOMAIN}_control_state_{entry_id}"


def control_enabled(entry: ConfigEntry) -> bool:
    """True when the control modules run (shadow mode)."""
    return bool(entry.options.get(CONF_CONTROL_SHADOW, False))


def enabled_modules(entry: ConfigEntry) -> set[str]:
    return {key for key, option in CONTROL_MODULE_OPTIONS.items() if entry.options.get(option)}


def _float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _int(value: Any) -> Optional[int]:
    number = _float(value)
    return None if number is None else int(number)


def _flag(value: Any) -> Optional[bool]:
    number = _float(value)
    return None if number is None else number != 0


def temperature_in_celsius(value: Any, unit: Any) -> Optional[float]:
    """A sensor value in °C; None without a temperature unit (°C, °F, K)."""
    number = _float(value)
    if number is None or unit not in TemperatureConverter.VALID_UNITS:
        return None
    return TemperatureConverter.convert(number, unit, UnitOfTemperature.CELSIUS)


def build_snapshot(
    now: float,
    topics: dict[str, str],
    online: Optional[bool],
    cycles: Any,
    room: Optional[float],
    second_room: Optional[float],
    outdoor_override: Optional[float] = None,
    use_override: bool = False,
) -> ControlSnapshot:
    """The control snapshot from the payloads of the heat pump and the sensor values."""
    freq = _float(topics.get("Compressor_Freq"))
    mode = _int(topics.get("Operating_Mode_State"))
    valve = topics.get("TwoWay_Valve_State")
    room_mode: Optional[str] = None
    if valve == "1":
        room_mode = "heating"
    elif valve == "0":
        # the valve also stands on cooling during a short stop in a heating-only mode
        room_mode = "cooling" if mode is None or mode in COOLING_MODES else "heating"
    heating_mode = topics.get("Heating_Mode")
    level = _int(topics.get("Quiet_Mode_Level"))
    quiet = None
    if level is not None:
        quiet = QuietSetting(
            level, _int(topics.get("Quiet_Mode_Priority")), _int(topics.get("Heating_Control"))
        )
    run_seconds = None
    stopped_seconds = None
    if cycles is not None:
        if cycles.running:
            run_seconds = cycles.run_seconds
        elif cycles.last_stop is not None:
            stopped_seconds = max(0.0, now - cycles.last_stop)
    return ControlSnapshot(
        now=now,
        online=online,
        heatpump_on=_flag(topics.get("Heatpump_State")),
        compressor_freq=freq,
        defrosting=_flag(topics.get("Defrosting_State")),
        room_mode=room_mode,
        dhw_running=_flag(topics.get("ThreeWay_Valve_State")),
        heating_curve=None if heating_mode not in ("0", "1") else heating_mode == "0",
        shift=_float(topics.get("Z1_Heat_Request_Temp")),
        flow_temp=_float(topics.get("Main_Outlet_Temp")),
        flow_target=_float(topics.get("Z1_Water_Target_Temp")),
        outdoor=outdoor_override if use_override else _float(topics.get("Outside_Temp")),
        room=room,
        second_room=second_room,
        quiet=quiet,
        quiet_schedule=_flag(topics.get("Quiet_Mode_Schedule")),
        run_seconds=run_seconds,
        stopped_seconds=stopped_seconds,
    )


class DecisionWriter(Protocol):
    """Carries decisions out. The seam between deciding and writing."""

    async def async_apply(self, decision: Decision) -> None: ...


class ShadowWriter:
    """Writes nothing; counts the decisions that would have been written.

    The policy never sees a write in shadow mode, so a decision that may be
    written stays so on every evaluation. It is counted once, when it is new
    (another value, module or verdict), like the decision log.
    """

    def __init__(self) -> None:
        self.would_write: dict[str, int] = {}
        self._last: dict[str, Any] = {}

    async def async_apply(self, decision: Decision) -> None:
        key = decision.actuator.value
        fingerprint = (repr(decision.value), decision.module, decision.write.write)
        if self._last.get(key) == fingerprint:
            return
        self._last[key] = fingerprint
        if decision.write.write:
            self.would_write[key] = self.would_write.get(key, 0) + 1


class LiveWriter:
    """The later write path over the command bundle; not part of this version."""

    def __init__(self, client: BundleClient) -> None:
        self.client = client

    async def async_apply(self, decision: Decision) -> None:
        raise NotImplementedError("writing control decisions is not implemented yet")


class ControlLoop:
    """Runs the control engine of one config entry in shadow mode."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, hub: HeatPumpHub, params: ControlParams
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.hub = hub
        self.params = params
        options = entry.options
        self.room_sensor: Optional[str] = options.get(CONF_CONTROL_ROOM_SENSOR) or None
        self.second_room_sensor: Optional[str] = options.get(CONF_CONTROL_SECOND_ROOM_SENSOR) or None
        self.outdoor_sensor: Optional[str] = options.get(CONF_CONTROL_OUTDOOR_SENSOR) or None
        self.modules = enabled_modules(entry)
        self.engine = ControlEngine(params, self.modules, self.second_room_sensor is not None)
        self.writer: DecisionWriter = ShadowWriter()
        self.decisions: dict[Actuator, Decision] = {}
        self.last_evaluation: Optional[float] = None
        self._texts: dict[str, str] = {}
        self._fingerprint: Any = None
        self._listeners: list[Callable[[], None]] = []
        self._unsubscribe: list[CALLBACK_TYPE] = []
        self._store: Store = Store(hass, STATE_STORE_VERSION, control_storage_key(entry.entry_id))
        # the state as it was last handed to the store, without its time stamp
        self._saved: Any = None
        self._unsaved = False

    @property
    def actuators(self) -> list[Actuator]:
        return self.engine.actuators

    async def async_start(self) -> None:
        self._texts = await async_get_translations(
            self.hass, self.hass.config.language, "exceptions", [DOMAIN]
        )
        # before anything can trigger an evaluation
        await self._async_restore()
        self._unsubscribe.append(self.hub.async_add_listener(self._hub_changed))
        sensors = [s for s in (self.room_sensor, self.second_room_sensor, self.outdoor_sensor) if s]
        if sensors:
            self._unsubscribe.append(
                async_track_state_change_event(self.hass, sensors, self._sensor_changed)
            )
        self._unsubscribe.append(async_track_time_interval(self.hass, self._tick, INTERVAL))
        self.async_evaluate()

    @callback
    def async_stop(self) -> None:
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe.clear()

    async def _async_restore(self) -> None:
        """Take the saved state back before the first evaluation; never fails."""
        try:
            data = await self._store.async_load()
            now = dt_util.utcnow().timestamp()
            self.engine.restore_state(data, now)
        except Exception:  # noqa: BLE001 - a bad file must not stop the control
            _LOGGER.debug("Control state not restored", exc_info=True)
            return
        self._saved = self._state_to_save(dt_util.utcnow().timestamp())

    def _state_to_save(self, now: float) -> Any:
        state = self.engine.export_state(now)
        state.pop("saved_at", None)
        return state

    @callback
    def _save_if_changed(self) -> None:
        now = dt_util.utcnow().timestamp()
        state = self._state_to_save(now)
        if state == self._saved:
            return
        self._saved = state
        self._unsaved = True
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)

    @callback
    def _data_to_save(self) -> dict[str, Any]:
        self._unsaved = False
        return self.engine.export_state(dt_util.utcnow().timestamp())

    async def async_flush(self) -> None:
        """Write the state now (unload, reload).

        Always, not only when a delayed write is pending: that write may have
        started and not yet reached the file, and the next load must not read
        the older file.
        """
        self._unsaved = False
        await self._store.async_save(self.engine.export_state(dt_util.utcnow().timestamp()))

    def async_add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _sensor_value(self, entity_id: Optional[str]) -> Optional[float]:
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        return temperature_in_celsius(state.state, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT))

    def snapshot(self) -> ControlSnapshot:
        return build_snapshot(
            dt_util.utcnow().timestamp(),
            self.hub.topics,
            self.hub.online,
            self.hub.cycles,
            self._sensor_value(self.room_sensor),
            self._sensor_value(self.second_room_sensor),
            self._sensor_value(self.outdoor_sensor),
            self.outdoor_sensor is not None,
        )

    @callback
    def _hub_changed(self) -> None:
        self.async_evaluate(only_if_changed=True)

    @callback
    def _sensor_changed(self, _event: Event) -> None:
        self.async_evaluate(only_if_changed=True)

    @callback
    def _tick(self, _now: Any = None) -> None:
        self.async_evaluate()

    @callback
    def async_param_changed(self) -> None:
        self.async_evaluate()

    @callback
    def async_evaluate(self, only_if_changed: bool = False) -> None:
        """Run the engine; with only_if_changed, only when an input changed."""
        snapshot = self.snapshot()
        values = snapshot.__dict__.copy()
        # time and run length change on every call; the minute timer covers them
        for key in ("now", "run_seconds", "stopped_seconds"):
            values.pop(key)
        fingerprint = tuple(sorted((k, repr(v)) for k, v in values.items()))
        if only_if_changed and fingerprint == self._fingerprint:
            return
        self._fingerprint = fingerprint
        self.decisions = self.engine.evaluate(snapshot)
        self.last_evaluation = snapshot.now
        self._save_if_changed()
        for decision in self.decisions.values():
            self.hass.async_create_task(self.writer.async_apply(decision))
        for listener in list(self._listeners):
            listener()

    # --- texts ---

    def text(self, reason: Reason) -> str:
        """The reason in the language of Home Assistant."""
        template = self._texts.get(f"component.{DOMAIN}.exceptions.{reason.key}.message")
        placeholders = {k: self._placeholder(k, v) for k, v in reason.placeholders.items()}
        if template is None:
            return reason.key
        try:
            return template.format(**placeholders)
        except (KeyError, IndexError, ValueError):
            return template

    @staticmethod
    def _placeholder(key: str, value: Any) -> Any:
        if key == "until" and isinstance(value, (int, float)):
            return dt_util.as_local(dt_util.utc_from_timestamp(value)).strftime("%H:%M")
        if isinstance(value, float):
            return f"{value:g}"
        return value

    def decision_attributes(self, decision: Decision) -> dict[str, Any]:
        attributes: dict[str, Any] = {
            "module": decision.module,
            "priority_class": None if decision.priority is None else decision.priority.name.lower(),
            "reason": self.text(decision.reason),
            "reason_key": decision.reason.key,
            "would_write": decision.write.write,
            "write_reason": self.text(decision.write.reason),
            "module_value": value_as_data(decision.module_value),
            "module_name": decision.module_name,
            "manual_override_until": None
            if decision.override_until is None
            else dt_util.utc_from_timestamp(decision.override_until).isoformat(),
            "proposals": [
                {
                    "module": p.module,
                    "priority_class": p.priority.name.lower(),
                    "value": value_as_data(p.value),
                    "reason": self.text(p.reason),
                }
                for p in decision.proposals
            ],
        }
        if isinstance(decision.value, QuietSetting):
            attributes["priority"] = decision.value.priority
            attributes["heating_control"] = decision.value.heating_control
        return attributes

    def recent_log(self, count: int = 10) -> list[dict[str, Any]]:
        entries = list(self.engine.log)[-count:]
        return [
            {
                "at": dt_util.utc_from_timestamp(e.at).isoformat(),
                "actuator": e.actuator,
                "value": e.value,
                "module": e.module,
                "reason": self.text(Reason(e.reason["key"], e.reason["placeholders"])),
                "would_write": e.write,
            }
            for e in reversed(entries)
        ]

    def as_diagnostics(self) -> dict[str, Any]:
        return {
            "mode": "shadow",
            "modules": sorted(self.modules),
            "sensors": {
                "room": self.room_sensor is not None,
                "second_room": self.second_room_sensor is not None,
                "outdoor_override": self.outdoor_sensor is not None,
            },
            "params": self.params.as_dict(),
            "decisions": {
                actuator.value: {
                    "value": value_as_data(d.value),
                    "module": d.module,
                    "reason": d.reason.as_dict(),
                    "write": d.write.write,
                    "write_reason": d.write.reason.as_dict(),
                }
                for actuator, d in self.decisions.items()
            },
            "log": [e.as_dict() for e in self.engine.log],
        }
