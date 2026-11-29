"""Command bundle: request building, result parsing and the client (not used by the control yet)."""
import asyncio
import json

import pytest
from pytest_homeassistant_custom_component.common import async_fire_mqtt_message

from custom_components.aquarea.bundle_client import (
    BundleClient,
    BundleRefusedError,
    BundleTimeoutError,
)
from custom_components.aquarea.logic.control.bundle import (
    BundleError,
    Rejected,
    build_request,
    parse_result,
)

PREFIX = "panasonic_heat_pump/"


# --- pure ---


def test_build_request():
    text = build_request("abc", {"SetQuietMode": 1, "SetHeatpump": True, "SetZ1HeatRequestTemperature": -1.0})
    assert json.loads(text) == {
        "id": "abc",
        "commands": {"SetQuietMode": "1", "SetHeatpump": "1", "SetZ1HeatRequestTemperature": "-1"},
    }


@pytest.mark.parametrize(
    ("bundle_id", "commands", "error"),
    [
        ("", {"A": "1"}, "invalid_id"),
        ("x" * 33, {"A": "1"}, "invalid_id"),
        ('a"b', {"A": "1"}, "invalid_id"),
        ("a\\b", {"A": "1"}, "invalid_id"),
        ("abc\n", {"A": "1"}, "invalid_id"),
        ("abc", {}, "no_commands"),
        ("abc", {f"C{i}": "1" for i in range(11)}, "too_many_commands"),
        ("abc", {"A": None}, "invalid_value"),
        ("abc", {"A": "x" * 256}, "invalid_value"),
        ("abc", {f"Command{i}": "y" * 100 for i in range(8)}, "oversize"),
    ],
)
def test_build_request_refuses_what_the_firmware_refuses(bundle_id, commands, error):
    with pytest.raises(BundleError, match=error):
        build_request(bundle_id, commands)


def test_parse_result():
    result = parse_result(
        '{"id":"abc","accepted":["SetQuietMode"],"rejected":[{"name":"SetNoSuch","reason":"unknown_command"}]}'
    )
    assert result.id == "abc"
    assert result.accepted == ("SetQuietMode",)
    assert result.rejected == (Rejected("SetNoSuch", "unknown_command"),)
    assert not result.ok
    assert parse_result('{"id":"a","accepted":["X"],"rejected":[]}').ok
    refused = parse_result('{"id":null,"accepted":[],"rejected":[],"error":"invalid_json"}')
    assert refused.id is None and refused.error == "invalid_json" and not refused.ok
    assert parse_result(b'{"id":"a"}').id == "a"
    for bad in ("not json", "[]", '{"accepted":[]}', '{"id":5}', '{"id":"a","accepted":"x"}', None, b"\xff"):
        assert parse_result(bad) is None


# --- client ---


@pytest.fixture
def ids(monkeypatch):
    """Fixed bundle ids, in order."""
    values = iter(["id1", "id2", "id3"])

    class FakeUuid:
        def __init__(self):
            self.hex = next(values) + "0" * 29

    monkeypatch.setattr("custom_components.aquarea.bundle_client.uuid.uuid4", FakeUuid)


def _sent(mqtt_mock):
    return [c for c in mqtt_mock.async_publish.mock_calls if c.args and c.args[0] == f"{PREFIX}commands/bundle"]


async def _answer(hass, mqtt_mock, payload, wait=True):
    # wait until the bundle went out, then answer
    for _ in range(50):
        if _sent(mqtt_mock):
            break
        await asyncio.sleep(0)
    async_fire_mqtt_message(hass, f"{PREFIX}commands/result", payload)


async def test_send_and_result(hass, mqtt_mock, ids):
    client = BundleClient(hass, PREFIX)
    await client.async_start()
    task = hass.async_create_task(client.async_send({"SetQuietMode": "1", "SetNoSuch": "1"}))
    await _answer(hass, mqtt_mock, '{"id":"other","accepted":[],"rejected":[]}')
    await _answer(hass, mqtt_mock, "garbage")
    await _answer(
        hass, mqtt_mock,
        '{"id":"id1' + "0" * 13 + '","accepted":["SetQuietMode"],"rejected":[{"name":"SetNoSuch","reason":"unknown_command"}]}',
    )
    result = await task
    assert result.accepted == ("SetQuietMode",)
    assert result.rejected == (Rejected("SetNoSuch", "unknown_command"),)
    [call] = _sent(mqtt_mock)
    assert json.loads(call.args[1])["id"] == "id1" + "0" * 13
    # not retained
    assert call.args[3] is False
    assert client._pending == {}
    client.async_stop()


async def test_send_times_out_on_mismatched_id(hass, mqtt_mock, ids):
    client = BundleClient(hass, PREFIX)
    task = hass.async_create_task(client.async_send({"SetQuietMode": "1"}, timeout=0.05))
    await _answer(hass, mqtt_mock, '{"id":"id2' + "0" * 13 + '","accepted":["SetQuietMode"],"rejected":[]}')
    with pytest.raises(BundleTimeoutError):
        await task
    assert client._pending == {}
    client.async_stop()


async def test_send_refused_as_a_whole(hass, mqtt_mock, ids):
    client = BundleClient(hass, PREFIX)
    task = hass.async_create_task(client.async_send({"SetQuietMode": "1"}))
    await _answer(hass, mqtt_mock, '{"id":"id1' + "0" * 13 + '","accepted":[],"rejected":[],"error":"no_commands"}')
    with pytest.raises(BundleRefusedError) as error:
        await task
    assert error.value.error == "no_commands"
    client.async_stop()


async def test_result_without_id_is_ignored(hass, mqtt_mock, ids):
    client = BundleClient(hass, PREFIX)
    task = hass.async_create_task(client.async_send({"SetQuietMode": "1"}, timeout=0.05))
    await _answer(hass, mqtt_mock, '{"id":null,"accepted":[],"rejected":[],"error":"invalid_json"}')
    with pytest.raises(BundleTimeoutError):
        await task
    client.async_stop()


async def test_invalid_bundle_is_not_sent(hass, mqtt_mock):
    client = BundleClient(hass, PREFIX)
    with pytest.raises(BundleError):
        await client.async_send({})
    assert _sent(mqtt_mock) == []
    client.async_stop()


async def test_two_sends_subscribe_once(hass, mqtt_mock, ids, monkeypatch):
    calls = []
    real = __import__("homeassistant.components.mqtt", fromlist=["async_subscribe"]).async_subscribe

    async def counting(*args, **kwargs):
        calls.append(args[1])
        await asyncio.sleep(0)
        return await real(*args, **kwargs)

    monkeypatch.setattr("custom_components.aquarea.bundle_client.mqtt.async_subscribe", counting)
    client = BundleClient(hass, PREFIX)
    first = hass.async_create_task(client.async_send({"SetQuietMode": "1"}, timeout=0.05))
    second = hass.async_create_task(client.async_send({"SetQuietMode": "2"}, timeout=0.05))
    for task in (first, second):
        with pytest.raises(BundleTimeoutError):
            await task
    assert calls == [f"{PREFIX}commands/result"]
    client.async_stop()


async def test_stop_ends_waiting_sends_with_a_bundle_error(hass, mqtt_mock, ids):
    client = BundleClient(hass, PREFIX)
    task = hass.async_create_task(client.async_send({"SetQuietMode": "1"}, timeout=5))
    for _ in range(50):
        if client._pending and _sent(mqtt_mock):
            break
        await asyncio.sleep(0)
    client.async_stop()
    with pytest.raises(BundleError, match="stopped"):
        await task
    assert not isinstance(task.exception(), asyncio.CancelledError)


async def test_attach_to_entry_stops_on_unload(hass, mqtt_mock):
    class Entry:
        def __init__(self):
            self.callbacks = []

        def async_on_unload(self, func):
            self.callbacks.append(func)

    entry = Entry()
    client = BundleClient(hass, PREFIX)
    await client.async_start()
    client.async_attach_to_entry(entry)
    assert entry.callbacks == [client.async_stop]
    entry.callbacks[0]()
    assert client._unsubscribe is None
