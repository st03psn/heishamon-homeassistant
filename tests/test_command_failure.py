"""Test what happens when the heat pump does not take over a command."""
import asyncio

import pytest
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_mqtt_message,
)

from custom_components.aquarea.const import DOMAIN
from custom_components.aquarea.retry_mixin import EVENT_COMMAND_FAILED, CommandRetryMixin

PREFIX = "panasonic_heat_pump/"
NUMBER = "number.panasonic_heat_pump_main_z1_heat_request_temp"
ISSUE = f"command_failed_{NUMBER}"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    monkeypatch.setattr(CommandRetryMixin, "RETRY_TIMEOUT", 0.01)
    monkeypatch.setattr(CommandRetryMixin, "RETRY_JITTER", 0.0)


async def set_value(hass, value):
    await hass.services.async_call(
        "number", "set_value", {"entity_id": NUMBER, "value": value}, blocking=True
    )


async def test_issue_and_event_after_the_last_retry(hass, mqtt_mock):
    entry = MockConfigEntry(domain=DOMAIN, data={"discovery_prefix": PREFIX}, version=2)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    async_fire_mqtt_message(hass, f"{PREFIX}main/Z1_Heat_Request_Temp", "0")
    await hass.async_block_till_done()
    events = async_capture_events(hass, EVENT_COMMAND_FAILED)
    registry = ir.async_get(hass)

    await set_value(hass, 2)
    # the heat pump keeps reporting the old value
    for _ in range(20):
        async_fire_mqtt_message(hass, f"{PREFIX}main/Z1_Heat_Request_Temp", "0")
        await asyncio.sleep(0.01)
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data == {
        "entity_id": NUMBER,
        "expected": "2.0",
        "received": "0",
        "attempts": 4,
    }
    issue = registry.async_get_issue(DOMAIN, ISSUE)
    assert issue is not None
    assert issue.translation_placeholders["expected"] == "2.0"
    # initial command and three retries
    topic = f"{PREFIX}commands/SetZ1HeatRequestTemperature"
    sent = [call for call in mqtt_mock.async_publish.mock_calls if call.args[0] == topic]
    assert len(sent) == 4

    # the next command is taken over: the issue goes away
    await set_value(hass, 1)
    async_fire_mqtt_message(hass, f"{PREFIX}main/Z1_Heat_Request_Temp", "1")
    await hass.async_block_till_done()
    assert registry.async_get_issue(DOMAIN, ISSUE) is None
    assert len(events) == 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_issue_is_removed_with_the_entry(hass, mqtt_mock):
    entry = MockConfigEntry(domain=DOMAIN, data={"discovery_prefix": PREFIX}, version=2)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = ir.async_get(hass)
    await set_value(hass, 2)
    for _ in range(20):
        async_fire_mqtt_message(hass, f"{PREFIX}main/Z1_Heat_Request_Temp", "0")
        await asyncio.sleep(0.01)
    await hass.async_block_till_done()
    assert registry.async_get_issue(DOMAIN, ISSUE) is not None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get_issue(DOMAIN, ISSUE) is None


SELECT = "select.panasonic_heat_pump_main_room_heater_state"
SELECT_ISSUE = f"command_failed_{SELECT}"
SELECT_STATE = f"{PREFIX}main/Room_Heater_State"
SELECT_COMMAND = f"{PREFIX}commands/SetRoomHeaterState"


async def select_option(hass, option):
    await hass.services.async_call(
        "select", "select_option", {"entity_id": SELECT, "option": option}, blocking=True
    )


async def setup_entry(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={"discovery_prefix": PREFIX}, version=2)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def sent_payloads(mqtt_mock, topic):
    return [call.args[1] for call in mqtt_mock.async_publish.mock_calls if call.args[0] == topic]


async def test_value_that_is_already_set_is_no_failure(hass, mqtt_mock):
    """HeishaMon only publishes changes, so nothing answers a command that changes nothing."""
    entry = await setup_entry(hass)
    events = async_capture_events(hass, EVENT_COMMAND_FAILED)
    async_fire_mqtt_message(hass, SELECT_STATE, "1")
    await hass.async_block_till_done()

    await select_option(hass, "free")
    await asyncio.sleep(0.1)
    await hass.async_block_till_done()

    assert sent_payloads(mqtt_mock, SELECT_COMMAND) == ["1"]  # sent once, no retry
    assert events == []
    assert ir.async_get(hass).async_get_issue(DOMAIN, SELECT_ISSUE) is None
    assert hass.states.get(SELECT).attributes["retry_pending_command"] is False

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_back_to_the_reported_value_before_it_changed(hass, mqtt_mock):
    """The first command is replaced before the heat pump took it over: nothing is published."""
    entry = await setup_entry(hass)
    events = async_capture_events(hass, EVENT_COMMAND_FAILED)
    async_fire_mqtt_message(hass, SELECT_STATE, "1")
    await hass.async_block_till_done()

    await select_option(hass, "blocked")
    await select_option(hass, "free")
    await asyncio.sleep(0.1)
    await hass.async_block_till_done()

    assert sent_payloads(mqtt_mock, SELECT_COMMAND) == ["0", "1"]
    assert events == []

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_failure_names_the_last_known_value(hass, mqtt_mock):
    """No message after the command: the value reported before it is still the current one."""
    entry = await setup_entry(hass)
    events = async_capture_events(hass, EVENT_COMMAND_FAILED)
    async_fire_mqtt_message(hass, SELECT_STATE, "0")
    await hass.async_block_till_done()

    await select_option(hass, "free")
    await asyncio.sleep(0.2)
    await hass.async_block_till_done()

    assert len(sent_payloads(mqtt_mock, SELECT_COMMAND)) == 4
    assert len(events) == 1
    assert events[0].data["received"] == "blocked"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, SELECT_ISSUE)
    assert issue.translation_placeholders["received"] == "blocked"

    # already taken over in the meantime: the next command removes the issue, also without a new message
    async_fire_mqtt_message(hass, SELECT_STATE, "1")
    await hass.async_block_till_done()
    await select_option(hass, "free")
    await asyncio.sleep(0.1)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, SELECT_ISSUE) is None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_optimistic_value_is_not_a_report(hass, mqtt_mock):
    """A number shows the new value at once; only what the heat pump reports counts."""
    entry = await setup_entry(hass)
    events = async_capture_events(hass, EVENT_COMMAND_FAILED)
    async_fire_mqtt_message(hass, f"{PREFIX}main/Z1_Heat_Request_Temp", "0")
    await hass.async_block_till_done()

    await set_value(hass, 2)
    await asyncio.sleep(0.2)
    await hass.async_block_till_done()
    assert len(events) == 1
    assert events[0].data["received"] == "0"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def test_reports_of_different_kinds_are_kept_apart():
    """Climate and DHW entities report temperatures and modes through the same mixin."""
    entity = CommandRetryMixin()
    entity.verify_command_confirmation(1.0)
    assert not entity._already_reported(True, None)
    entity.verify_command_confirmation(False)
    assert entity._already_reported(1, 0.1)
    assert entity._already_reported(False, None)
    assert not entity._already_reported("heat", None)
