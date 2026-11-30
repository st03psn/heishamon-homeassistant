"""Control modules in Home Assistant: options, entities, shadow mode, heartbeat, firmware info."""
import json
from datetime import timedelta

import pytest
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
    async_fire_time_changed,
)

from custom_components.aquarea import control_device_identifier
from custom_components.aquarea.const import (
    CONF_CONTROL_OVERHEAT,
    CONF_CONTROL_QUIET_MODE,
    CONF_CONTROL_ROOM_SENSOR,
    CONF_CONTROL_RUN_EXTENSION,
    CONF_CONTROL_SECOND_ROOM_SENSOR,
    CONF_CONTROL_SHADOW,
    CONF_ENTITY_MANAGEMENT,
    CONF_FAILSAFE_HEARTBEAT,
    DOMAIN,
)
from custom_components.aquarea.diagnostics import async_get_config_entry_diagnostics

PREFIX = "panasonic_heat_pump/"
ROOM = "sensor.reference_room"
SECOND = "sensor.second_room"
CONTROL = {
    CONF_CONTROL_SHADOW: True,
    CONF_CONTROL_ROOM_SENSOR: ROOM,
    CONF_CONTROL_QUIET_MODE: True,
    CONF_CONTROL_OVERHEAT: True,
    CONF_CONTROL_RUN_EXTENSION: True,
}
HEATING = {
    "Heatpump_State": "1",
    "Compressor_Freq": "18",
    "Defrosting_State": "0",
    "TwoWay_Valve_State": "1",
    "ThreeWay_Valve_State": "0",
    "Operating_Mode_State": "0",
    "Heating_Mode": "0",
    "Z1_Heat_Request_Temp": "0",
    "Main_Outlet_Temp": "34",
    "Z1_Water_Target_Temp": "30",
    "Outside_Temp": "5",
    "Quiet_Mode_Level": "0",
    "Quiet_Mode_Priority": "0",
    "Heating_Control": "0",
}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


async def _setup(hass, options=None):
    entry = MockConfigEntry(
        domain=DOMAIN, data={"discovery_prefix": PREFIX}, options=options or {}, version=2
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _heat_pump(hass, **changes):
    async_fire_mqtt_message(hass, f"{PREFIX}LWT", "Online")
    for name, value in {**HEATING, **changes}.items():
        async_fire_mqtt_message(hass, f"{PREFIX}main/{name}", value)
    await hass.async_block_till_done()


async def _minutes(hass, freezer, count):
    for _ in range(count):
        freezer.tick(timedelta(minutes=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()


def _command_publishes(mqtt_mock):
    return [
        call for call in mqtt_mock.async_publish.mock_calls
        if call.args and str(call.args[0]).startswith(f"{PREFIX}commands/")
    ]


def _room(hass, value, entity_id=ROOM, unit="°C"):
    attributes = {"device_class": "temperature"}
    if unit is not None:
        attributes["unit_of_measurement"] = unit
    hass.states.async_set(entity_id, str(value), attributes)


def test_temperature_in_celsius():
    from custom_components.aquarea.control import temperature_in_celsius

    assert temperature_in_celsius("21.5", "°C") == 21.5
    assert temperature_in_celsius("68", "°F") == pytest.approx(20.0)
    assert temperature_in_celsius("294.15", "K") == pytest.approx(21.0)
    assert temperature_in_celsius("21", None) is None
    assert temperature_in_celsius("21", "%") is None
    assert temperature_in_celsius("abc", "°C") is None


def test_snapshot_reads_the_quiet_mode_time_program():
    from custom_components.aquarea.control import build_snapshot

    def snapshot(**topics):
        return build_snapshot(0.0, dict(HEATING, **topics), True, None, 21.0, None)

    assert snapshot(Quiet_Mode_Schedule="1").quiet_schedule is True
    assert snapshot(Quiet_Mode_Schedule="0").quiet_schedule is False
    # an older firmware does not publish it
    assert snapshot().quiet_schedule is None


# --- options flow ---


async def _init(hass, entry, **extra):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_ENTITY_MANAGEMENT: "enable_only", **extra}
    )


async def test_options_flow_control_step(hass, mqtt_mock):
    entry = await _setup(hass)
    _room(hass, 21)
    result = await _init(hass, entry, configure_control=True, failsafe_heartbeat=True)
    assert result["type"] == "form" and result["step_id"] == "control"
    # overheat protection without a room sensor is refused
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_CONTROL_SHADOW: True, CONF_CONTROL_OVERHEAT: True},
    )
    assert result["type"] == "form"
    assert result["errors"] == {CONF_CONTROL_ROOM_SENSOR: "room_sensor_required"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_CONTROL_SHADOW: True, CONF_CONTROL_OVERHEAT: True, CONF_CONTROL_ROOM_SENSOR: ROOM},
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.options[CONF_CONTROL_SHADOW] is True
    assert entry.options[CONF_CONTROL_ROOM_SENSOR] == ROOM
    assert entry.options[CONF_CONTROL_OVERHEAT] is True
    assert entry.options[CONF_CONTROL_QUIET_MODE] is False
    assert CONF_CONTROL_SECOND_ROOM_SENSOR not in entry.options
    assert entry.options[CONF_FAILSAFE_HEARTBEAT] is True
    assert "configure_control" not in entry.options
    assert hass.data[DOMAIN][entry.entry_id]["control"] is not None

    # saving the first step alone keeps the control options
    result = await _init(hass, entry)
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.options[CONF_CONTROL_ROOM_SENSOR] == ROOM
    assert entry.options[CONF_CONTROL_SHADOW] is True
    assert entry.options[CONF_FAILSAFE_HEARTBEAT] is True
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


# --- entities ---


async def test_no_control_entities_without_shadow_mode(hass, mqtt_mock):
    entry = await _setup(hass)
    registry = er.async_get(hass)
    keys = {e.translation_key for e in er.async_entries_for_config_entry(registry, entry.entry_id)}
    assert "control_status" not in keys and "control_run_ext_target" not in keys
    assert "failsafe_state" in keys and "firmware_info" in keys
    assert hass.data[DOMAIN][entry.entry_id].get("control") is None
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_control_entities_on_their_own_device(hass, mqtt_mock):
    hass.config.language = "de"
    entry = await _setup(hass, CONTROL)
    registry = er.async_get(hass)
    [device] = [
        d for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        if control_device_identifier(PREFIX) in d.identifiers
    ]
    assert device.name == "HeishaMon control"
    on_device = {
        e.entity_id: e for e in er.async_entries_for_device(registry, device.id)
    }
    assert "sensor.panasonic_heat_pump_control_status" in on_device
    assert "sensor.panasonic_heat_pump_control_shadow_shift" in on_device
    assert "sensor.panasonic_heat_pump_control_shadow_main_switch" in on_device
    assert "sensor.panasonic_heat_pump_control_shadow_quiet_mode" in on_device
    number = on_device["number.panasonic_heat_pump_control_overheat_off_above"]
    assert number.entity_category == "config"
    assert on_device["switch.panasonic_heat_pump_control_quiet_time_blocks"].entity_category == "config"
    state = hass.states.get("number.panasonic_heat_pump_control_overheat_off_above")
    assert state.attributes["friendly_name"] == "HeishaMon control Überheizschutz aus über"
    assert hass.states.get("sensor.panasonic_heat_pump_control_status").state == "shadow"
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_every_control_entity_has_a_translated_name(hass, mqtt_mock):
    en = json.loads((pytest.importorskip("pathlib").Path(__file__).parent.parent / "custom_components/aquarea/translations/en.json").read_text())["entity"]
    entry = await _setup(hass, CONTROL)
    registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(registry, entry.entry_id)
    control = [e for e in entries if (e.translation_key or "").startswith(("control_", "failsafe", "firmware_info"))]
    assert len(control) > 30
    assert [e.entity_id for e in control if e.translation_key not in en.get(e.domain, {})] == []
    keys = [(e.domain, e.translation_key) for e in entries]
    assert len(keys) == len(set(keys))
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


# --- shadow mode ---


async def test_shadow_mode_decides_and_writes_nothing(hass, mqtt_mock, freezer):
    _room(hass, 20.0)
    entry = await _setup(hass, CONTROL)
    await _heat_pump(hass)
    await _minutes(hass, freezer, 3)

    shift = hass.states.get("sensor.panasonic_heat_pump_control_shadow_shift")
    # flow 4 K above its target, room below target: run extension
    assert float(shift.state) == 1.0
    assert shift.attributes["module"] == "run_extension"
    assert shift.attributes["priority_class"] == "comfort"
    assert shift.attributes["would_write"] is True
    assert "Shutdown near" in shift.attributes["reason"]
    assert {p["module"] for p in shift.attributes["proposals"]} == {"run_extension", "shift_base"}

    quiet = hass.states.get("sensor.panasonic_heat_pump_control_shadow_quiet_mode")
    assert quiet.state == "1", quiet.attributes
    assert quiet.attributes["priority"] == 1 and quiet.attributes["heating_control"] == 1

    main = hass.states.get("sensor.panasonic_heat_pump_control_shadow_main_switch")
    assert main.state == "unknown"
    assert main.attributes["module"] is None

    # a warm room at minimum speed: overheat protection wants off
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": "number.panasonic_heat_pump_control_overheat_min_runtime_minutes", "value": 0},
        blocking=True,
    )
    _room(hass, 24.0)
    await hass.async_block_till_done()
    await _minutes(hass, freezer, 12)
    main = hass.states.get("sensor.panasonic_heat_pump_control_shadow_main_switch")
    assert main.state == "off"
    assert main.attributes["module"] == "overheat_protection"
    # the run extension stops above the overheat threshold, the base shift wins
    shift = hass.states.get("sensor.panasonic_heat_pump_control_shadow_shift")
    assert float(shift.state) == 0.0 and shift.attributes["module"] == "shift_base"

    status = hass.states.get("sensor.panasonic_heat_pump_control_status")
    assert status.attributes["recent_decisions"]
    assert status.attributes["modules"] == ["overheat_protection", "quiet_mode", "run_extension"]

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["control"]["mode"] == "shadow"
    assert diagnostics["control"]["log"]
    assert diagnostics["control"]["decisions"]["main_switch"]["value"] is False

    assert _command_publishes(mqtt_mock) == []
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_manual_change_holds_the_shadow_decision(hass, mqtt_mock, freezer):
    _room(hass, 20.0)
    entry = await _setup(hass, CONTROL)
    await _heat_pump(hass)
    await _minutes(hass, freezer, 2)
    async_fire_mqtt_message(hass, f"{PREFIX}main/Z1_Heat_Request_Temp", "-2")
    await hass.async_block_till_done()
    shift = hass.states.get("sensor.panasonic_heat_pump_control_shadow_shift")
    assert shift.attributes["module"] == "manual_override"
    assert float(shift.state) == -2.0
    assert shift.attributes["module_name"] in ("run_extension", "shift_base")
    assert shift.attributes["manual_override_until"] is not None
    assert _command_publishes(mqtt_mock) == []
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_sensor_unavailable_gives_no_opinion(hass, mqtt_mock, freezer):
    hass.states.async_set(ROOM, "unavailable")
    entry = await _setup(hass, CONTROL)
    await _heat_pump(hass)
    await _minutes(hass, freezer, 3)
    shift = hass.states.get("sensor.panasonic_heat_pump_control_shadow_shift")
    run_ext = [p for p in shift.attributes["proposals"] if p["module"] == "run_extension"][0]
    assert run_ext["value"] is None
    # only the base shift is left
    assert shift.attributes["module"] == "shift_base"
    assert _command_publishes(mqtt_mock) == []
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_parameters_survive_a_restart(hass, mqtt_mock):
    entry = await _setup(hass, CONTROL)
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": "number.panasonic_heat_pump_control_quiet_band_low", "value": 1.5},
        blocking=True,
    )
    await hass.services.async_call(
        "switch", "turn_on",
        {"entity_id": "switch.panasonic_heat_pump_control_quiet_time_blocks"},
        blocking=True,
    )
    params = hass.data[DOMAIN][entry.entry_id]["control_params"]
    assert params.quiet_band_low == 1.5 and params.quiet_time_blocks is True
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    params = hass.data[DOMAIN][entry.entry_id]["control_params"]
    assert params.quiet_band_low == 1.5 and params.quiet_time_blocks is True
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


# --- state over a restart ---


def _state_key(entry):
    from custom_components.aquarea.control import control_storage_key

    return control_storage_key(entry.entry_id)


async def test_control_state_survives_a_reload(hass, mqtt_mock, hass_storage):
    from homeassistant.util import dt as dt_util

    from custom_components.aquarea.logic.control.model import Actuator

    entry = await _setup(hass, CONTROL)
    control = hass.data[DOMAIN][entry.entry_id]["control"]
    until = dt_util.utcnow().timestamp() + 1800
    control.engine.arbiters[Actuator.SHIFT].override_until = until
    control.async_evaluate()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    saved = hass_storage[_state_key(entry)]["data"]
    assert saved["version"] == 1 and saved["arbiters"]["shift"]["override_until"] == until
    control = hass.data[DOMAIN][entry.entry_id]["control"]
    assert control.engine.arbiters[Actuator.SHIFT].override_until == until
    assert _command_publishes(mqtt_mock) == []
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    "stored",
    [
        {"version": 1, "minor_version": 1, "data": "garbage"},
        {"version": 1, "minor_version": 1, "data": {"version": 99}},
        {"version": 1, "minor_version": 1, "data": {"version": 1, "modules": 5, "arbiters": {"shift": "x"}}},
        {"version": 7, "minor_version": 1, "data": {"version": 1}},
    ],
)
async def test_unreadable_control_state_starts_fresh(hass, mqtt_mock, hass_storage, stored):
    from custom_components.aquarea.logic.control.model import Actuator

    entry = MockConfigEntry(domain=DOMAIN, data={"discovery_prefix": PREFIX}, options=CONTROL, version=2)
    entry.add_to_hass(hass)
    hass_storage[_state_key(entry)] = {"key": _state_key(entry), **stored}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    control = hass.data[DOMAIN][entry.entry_id]["control"]
    assert control.engine.arbiters[Actuator.SHIFT].override_until is None
    assert control.decisions
    # nothing of it was taken over: the state is that of a fresh engine
    from custom_components.aquarea.logic.control.engine import ControlEngine

    fresh = ControlEngine(control.params, control.modules, control.second_room_sensor is not None)
    assert control.engine.export_state(0.0)["modules"] == fresh.export_state(0.0)["modules"]
    assert control.engine.export_state(0.0)["arbiters"] == fresh.export_state(0.0)["arbiters"]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_removing_the_entry_removes_the_control_state(hass, mqtt_mock, hass_storage):
    entry = await _setup(hass, CONTROL)
    from homeassistant.util import dt as dt_util

    from custom_components.aquarea.logic.control.model import Actuator

    control = hass.data[DOMAIN][entry.entry_id]["control"]
    control.engine.arbiters[Actuator.SHIFT].override_until = dt_util.utcnow().timestamp() + 600
    control.async_evaluate()
    await control.async_flush()
    assert _state_key(entry) in hass_storage
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert _state_key(entry) not in hass_storage


# --- heartbeat and firmware info ---


def _heartbeats(mqtt_mock):
    return [
        call for call in mqtt_mock.async_publish.mock_calls
        if call.args and call.args[0] == f"{PREFIX}failsafe/heartbeat"
    ]


async def test_heartbeat_off_by_default(hass, mqtt_mock, freezer):
    entry = await _setup(hass)
    await _minutes(hass, freezer, 3)
    assert _heartbeats(mqtt_mock) == []
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_heartbeat_every_minute_not_retained(hass, mqtt_mock, freezer):
    entry = await _setup(hass, {CONF_FAILSAFE_HEARTBEAT: True})
    assert len(_heartbeats(mqtt_mock)) == 1
    await _minutes(hass, freezer, 3)
    beats = _heartbeats(mqtt_mock)
    assert len(beats) == 4
    for call in beats:
        # topic, payload, qos, retain
        assert call.args[3] is False
        assert call.args[1].isdigit()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    # stops with the entry
    await _minutes(hass, freezer, 2)
    assert len(_heartbeats(mqtt_mock)) == 4


async def test_failsafe_state_and_info(hass, mqtt_mock):
    entry = await _setup(hass)
    failsafe = "sensor.panasonic_heat_pump_failsafe_state"
    info = "sensor.panasonic_heat_pump_firmware_info"
    # older firmware: nothing arrives, the values stay unknown
    assert hass.states.get(failsafe).state == "unknown"
    assert hass.states.get(info).state == "unknown"
    async_fire_mqtt_message(hass, f"{PREFIX}failsafe/state", "1")
    async_fire_mqtt_message(
        hass,
        f"{PREFIX}info",
        json.dumps({"version": "4.4.1-test", "board": "esp32", "model": None, "capabilities": ["bundle", "failsafe"]}),
    )
    await hass.async_block_till_done()
    assert hass.states.get(failsafe).state == "armed"
    state = hass.states.get(info)
    assert state.state == "4.4.1-test"
    assert state.attributes["board"] == "esp32"
    assert state.attributes["model"] is None
    assert state.attributes["capabilities"] == ["bundle", "failsafe"]
    # unreadable info and unknown states change nothing / give unknown
    async_fire_mqtt_message(hass, f"{PREFIX}info", "not json")
    async_fire_mqtt_message(hass, f"{PREFIX}failsafe/state", "9")
    await hass.async_block_till_done()
    assert hass.states.get(info).state == "4.4.1-test"
    assert hass.states.get(failsafe).state == "unknown"
    for payload, expected in (("0", "off"), ("2", "triggered"), ("3", "never_armed")):
        async_fire_mqtt_message(hass, f"{PREFIX}failsafe/state", payload)
        await hass.async_block_till_done()
        assert hass.states.get(failsafe).state == expected
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_room_sensor_in_fahrenheit_and_without_unit(hass, mqtt_mock, freezer):
    _room(hass, 68.0, unit="°F")
    entry = await _setup(hass, CONTROL)
    loop = hass.data[DOMAIN][entry.entry_id]["control"]
    assert loop.snapshot().room == pytest.approx(20.0)
    _room(hass, 20.0, unit=None)
    await hass.async_block_till_done()
    assert loop.snapshot().room is None
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_would_write_counts_each_decision_once(hass, mqtt_mock, freezer):
    _room(hass, 20.0)
    entry = await _setup(hass, CONTROL)
    await _heat_pump(hass)
    await _minutes(hass, freezer, 2)
    loop = hass.data[DOMAIN][entry.entry_id]["control"]
    counts = dict(loop.writer.would_write)
    assert counts.get("shift") == 1
    await _minutes(hass, freezer, 5)
    assert loop.writer.would_write.get("shift") == 1
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def test_changing_attributes_are_not_recorded():
    from custom_components.aquarea.control_entities import ControlStatusSensor, ShadowDecisionSensor

    assert {"recent_decisions", "would_write"} <= ControlStatusSensor._unrecorded_attributes
    assert "proposals" in ShadowDecisionSensor._unrecorded_attributes
