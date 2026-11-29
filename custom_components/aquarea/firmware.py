"""What newer firmware of the fork reports about itself, and the failsafe heartbeat.

- ``<prefix>info`` (retained JSON): version, board, model, capabilities
- ``<prefix>failsafe/state`` (retained): 0 off, 1 armed, 2 triggered, 3 on but never armed
- ``<prefix>failsafe/heartbeat``: any payload arms the failsafe; sent by
  Home Assistant every minute when the option is on, never retained

Older firmware publishes none of this: the values stay unknown.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any, Optional

from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import CONF_FAILSAFE_HEARTBEAT

_LOGGER = logging.getLogger(__name__)

HEARTBEAT_INTERVAL = timedelta(seconds=60)
FAILSAFE_STATES = {"0": "off", "1": "armed", "2": "triggered", "3": "never_armed"}


def parse_info(payload: Any) -> Optional[dict[str, Any]]:
    """Read the info JSON; None when it is not readable."""
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    capabilities = data.get("capabilities")
    return {
        "version": data.get("version") if isinstance(data.get("version"), str) else None,
        "board": data.get("board") if isinstance(data.get("board"), str) else None,
        "model": data.get("model") if isinstance(data.get("model"), str) else None,
        "capabilities": [str(c) for c in capabilities] if isinstance(capabilities, list) else [],
    }


class FirmwareMonitor:
    """Follows info and failsafe state, sends the heartbeat."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, mqtt_prefix: str) -> None:
        self.hass = hass
        self.entry = entry
        self.mqtt_prefix = mqtt_prefix
        self.info: Optional[dict[str, Any]] = None
        self.failsafe_state: Optional[str] = None
        self.heartbeats_sent = 0
        self._listeners: list[Callable[[], None]] = []
        self._unsubscribe: list[CALLBACK_TYPE] = []

    @property
    def heartbeat_enabled(self) -> bool:
        return bool(self.entry.options.get(CONF_FAILSAFE_HEARTBEAT, False))

    async def async_start(self) -> None:
        self._unsubscribe.append(
            await mqtt.async_subscribe(
                self.hass, f"{self.mqtt_prefix}info", self._info_received, 1
            )
        )
        self._unsubscribe.append(
            await mqtt.async_subscribe(
                self.hass, f"{self.mqtt_prefix}failsafe/state", self._state_received, 1
            )
        )
        if self.heartbeat_enabled:
            self._unsubscribe.append(
                async_track_time_interval(self.hass, self._heartbeat, HEARTBEAT_INTERVAL)
            )
            await self._async_send_heartbeat()

    @callback
    def async_stop(self) -> None:
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe.clear()

    def async_add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _changed(self) -> None:
        for listener in list(self._listeners):
            listener()

    @callback
    def _info_received(self, message: mqtt.ReceiveMessage) -> None:
        info = parse_info(message.payload)
        if info is None:
            _LOGGER.debug("Ignoring info that is not readable: %s", message.payload)
            return
        self.info = info
        self._changed()

    @callback
    def _state_received(self, message: mqtt.ReceiveMessage) -> None:
        self.failsafe_state = FAILSAFE_STATES.get(str(message.payload).strip())
        self._changed()

    async def _heartbeat(self, _now: Any = None) -> None:
        await self._async_send_heartbeat()

    async def _async_send_heartbeat(self) -> None:
        try:
            # not retained: a retained heartbeat would arm the failsafe after Home Assistant is gone
            await mqtt.async_publish(
                self.hass,
                f"{self.mqtt_prefix}failsafe/heartbeat",
                str(int(dt_util.utcnow().timestamp())),
                0,
                False,
            )
        except Exception as error:  # MQTT down: try again with the next one
            _LOGGER.debug("Failsafe heartbeat not sent: %s", error)
            return
        self.heartbeats_sent += 1

    def as_diagnostics(self) -> dict[str, Any]:
        return {
            "info": self.info,
            "failsafe_state": self.failsafe_state,
            "heartbeat": self.heartbeat_enabled,
            "heartbeats_sent": self.heartbeats_sent,
        }
