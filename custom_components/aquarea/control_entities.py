"""Entities of the control modules and of the firmware self report."""
from __future__ import annotations

from typing import Any, Optional

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import slugify

from . import build_device_info
from .const import DOMAIN, DeviceType
from .logic.control.model import Actuator, QuietSetting
from .logic.control.params import NUMBER_SPECS, NumberSpec, switch_keys


def _data(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    return hass.data[DOMAIN][entry.entry_id]


def _slug(entry: ConfigEntry) -> str:
    return slugify(entry.data["discovery_prefix"].replace("/", "_"))


class _ControlEntity:
    """Common parts: device, names from translations."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def _setup(self, hass: HomeAssistant, entry: ConfigEntry, domain: str, key: str, device: DeviceType) -> None:
        self.hass = hass
        self._entry = entry
        self._device_type = device
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}-{key}"
        self.entity_id = f"{domain}.{_slug(entry)}_{key}"

    @property
    def device_info(self):
        return build_device_info(
            self.hass, self._device_type, self._entry.data["discovery_prefix"], self._entry.entry_id
        )


# --- control: decisions ---

DECISION_KEYS = {
    Actuator.SHIFT: "control_shadow_shift",
    Actuator.MAIN_SWITCH: "control_shadow_main_switch",
    Actuator.QUIET: "control_shadow_quiet_mode",
}


class ShadowDecisionSensor(_ControlEntity, SensorEntity):
    """The decision of one arbiter: chosen value, winning module, reason, all proposals."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # long and changing with every measured value: not for the recorder
    _unrecorded_attributes = frozenset({"proposals"})

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, actuator: Actuator) -> None:
        self._setup(hass, entry, "sensor", DECISION_KEYS[actuator], DeviceType.CONTROL)
        self._actuator = actuator
        self._loop = _data(hass, entry)["control"]
        if actuator is Actuator.MAIN_SWITCH:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = ["on", "off"]
        elif actuator is Actuator.QUIET:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = ["0", "1", "2", "3", "4"]
        else:
            self._attr_native_unit_of_measurement = "K"
        self._update()

    def _update(self) -> None:
        decision = self._loop.decisions.get(self._actuator)
        if decision is None:
            self._attr_native_value = None
            self._attr_extra_state_attributes = {}
            return
        value = decision.value
        if value is None:
            self._attr_native_value = None
        elif self._actuator is Actuator.MAIN_SWITCH:
            self._attr_native_value = "on" if value else "off"
        elif isinstance(value, QuietSetting):
            self._attr_native_value = str(value.level)
        else:
            self._attr_native_value = float(value)
        self._attr_extra_state_attributes = self._loop.decision_attributes(decision)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._loop.async_add_listener(self._changed))

    @callback
    def _changed(self) -> None:
        self._update()
        self.async_write_ha_state()


class ControlStatusSensor(_ControlEntity, SensorEntity):
    """Mode of the control, the enabled modules and the latest decisions."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["shadow"]
    _unrecorded_attributes = frozenset({"recent_decisions", "would_write"})

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._setup(hass, entry, "sensor", "control_status", DeviceType.CONTROL)
        self._loop = _data(hass, entry)["control"]
        self._attr_native_value = "shadow"
        self._update()

    def _update(self) -> None:
        loop = self._loop
        self._attr_extra_state_attributes = {
            "modules": sorted(loop.modules),
            "actuators": [a.value for a in loop.actuators],
            "room_sensor": loop.room_sensor,
            "second_room_sensor": loop.second_room_sensor,
            "outdoor_sensor": loop.outdoor_sensor,
            "would_write": dict(getattr(loop.writer, "would_write", {})),
            "recent_decisions": loop.recent_log(),
        }

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._loop.async_add_listener(self._changed))

    @callback
    def _changed(self) -> None:
        self._update()
        self.async_write_ha_state()


# --- control: parameters ---


class ControlParamNumber(_ControlEntity, RestoreNumber):
    """One number parameter of the control; kept over restarts."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, spec: NumberSpec) -> None:
        self._setup(hass, entry, "number", f"control_{spec.key}", DeviceType.CONTROL)
        self._key = spec.key
        self._params = _data(hass, entry)["control_params"]
        self._attr_native_min_value = spec.minimum
        self._attr_native_max_value = spec.maximum
        self._attr_native_step = spec.step
        self._attr_native_unit_of_measurement = spec.unit
        self._attr_native_value = getattr(self._params, spec.key)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            value = min(max(last.native_value, self.native_min_value), self.native_max_value)
            self._params.update(self._key, value)
            self._attr_native_value = value
            self._changed_param()

    async def async_set_native_value(self, value: float) -> None:
        self._params.update(self._key, value)
        self._attr_native_value = value
        self.async_write_ha_state()
        self._changed_param()

    def _changed_param(self) -> None:
        loop = _data(self.hass, self._entry).get("control")
        if loop is not None and loop.decisions:
            loop.async_param_changed()


class ControlParamSwitch(_ControlEntity, SwitchEntity, RestoreEntity):
    """One on/off parameter of the control; kept over restarts."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, key: str) -> None:
        self._setup(hass, entry, "switch", f"control_{key}", DeviceType.CONTROL)
        self._key = key
        self._params = _data(hass, entry)["control_params"]
        self._attr_is_on = getattr(self._params, key)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state in ("on", "off"):
            self._set(last.state == STATE_ON, write=False)

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._set(False)

    def _set(self, value: bool, write: bool = True) -> None:
        self._params.update(self._key, value)
        self._attr_is_on = value
        if write:
            self.async_write_ha_state()
        loop = _data(self.hass, self._entry).get("control")
        if loop is not None and loop.decisions:
            loop.async_param_changed()


# --- firmware self report ---


class FailsafeStateSensor(_ControlEntity, SensorEntity):
    """State of the firmware failsafe; unknown with firmware that has none."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["off", "armed", "triggered", "never_armed"]

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._setup(hass, entry, "sensor", "failsafe_state", DeviceType.HEISHAMON)
        self._monitor = _data(hass, entry)["firmware"]
        self._attr_native_value = self._monitor.failsafe_state
        self._attr_extra_state_attributes = {"heartbeat": self._monitor.heartbeat_enabled}

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._monitor.async_add_listener(self._changed))

    @callback
    def _changed(self) -> None:
        self._attr_native_value = self._monitor.failsafe_state
        self.async_write_ha_state()


class FirmwareInfoSensor(_ControlEntity, SensorEntity):
    """Version of the firmware, with board, model code and capabilities as attributes."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._setup(hass, entry, "sensor", "firmware_info", DeviceType.HEISHAMON)
        self._monitor = _data(hass, entry)["firmware"]
        self._update()

    def _update(self) -> None:
        info: Optional[dict[str, Any]] = self._monitor.info
        if info is None:
            self._attr_native_value = None
            self._attr_extra_state_attributes = {}
            return
        self._attr_native_value = info.get("version")
        self._attr_extra_state_attributes = {
            "board": info.get("board"),
            "model": info.get("model"),
            "capabilities": info.get("capabilities", []),
        }

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._monitor.async_add_listener(self._changed))

    @callback
    def _changed(self) -> None:
        self._update()
        self.async_write_ha_state()


def build_control_sensors(hass: HomeAssistant, entry: ConfigEntry) -> list[SensorEntity]:
    data = _data(hass, entry)
    sensors: list[SensorEntity] = [FailsafeStateSensor(hass, entry), FirmwareInfoSensor(hass, entry)]
    loop = data.get("control")
    if loop is not None:
        sensors.append(ControlStatusSensor(hass, entry))
        sensors.extend(ShadowDecisionSensor(hass, entry, a) for a in loop.actuators)
    return sensors


def build_control_numbers(hass: HomeAssistant, entry: ConfigEntry) -> list[ControlParamNumber]:
    if _data(hass, entry).get("control") is None:
        return []
    return [ControlParamNumber(hass, entry, spec) for spec in NUMBER_SPECS]


def build_control_switches(hass: HomeAssistant, entry: ConfigEntry) -> list[ControlParamSwitch]:
    if _data(hass, entry).get("control") is None:
        return []
    return [ControlParamSwitch(hass, entry, key) for key in switch_keys()]
