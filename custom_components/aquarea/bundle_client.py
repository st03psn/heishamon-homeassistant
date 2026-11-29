"""Send a command bundle to HeishaMon and wait for its result.

Not used by the control loop yet: it is the write path of a later version.
The firmware answers each ``<prefix>commands/bundle`` message on
``<prefix>commands/result`` with the id of the request; see
logic/control/bundle.py for the format.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any, Optional

from homeassistant.components import mqtt
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback

from .logic.control.bundle import BundleError, BundleResult, build_request, parse_result

_LOGGER = logging.getLogger(__name__)

# the firmware answers within a second; no answer after this counts as failed
DEFAULT_TIMEOUT = 5.0


class BundleTimeoutError(BundleError, TimeoutError):
    """No result came for the bundle in time; the outcome is unknown."""


class BundleRefusedError(BundleError):
    """HeishaMon refused the bundle as a whole; nothing was run."""

    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error


class BundleClient:
    """Publishes bundles and matches the results by id.

    Whoever creates a client stops it with the config entry: call
    async_attach_to_entry(entry), or hang async_stop on entry.async_on_unload.
    """

    def __init__(self, hass: HomeAssistant, mqtt_prefix: str) -> None:
        self.hass = hass
        self.mqtt_prefix = mqtt_prefix
        self._pending: dict[str, asyncio.Future[BundleResult]] = {}
        self._unsubscribe: Optional[CALLBACK_TYPE] = None
        # two sends at the same time subscribe once
        self._subscribe_lock = asyncio.Lock()
        # a stopped client never subscribes or publishes again; create a new one
        self._stopped = False

    def async_attach_to_entry(self, entry: Any) -> None:
        """Stop the client when the config entry is unloaded."""
        entry.async_on_unload(self.async_stop)

    @property
    def request_topic(self) -> str:
        return f"{self.mqtt_prefix}commands/bundle"

    @property
    def result_topic(self) -> str:
        return f"{self.mqtt_prefix}commands/result"

    async def async_start(self) -> None:
        if self._stopped:
            raise BundleError("stopped")
        async with self._subscribe_lock:
            if self._unsubscribe is None:
                unsubscribe = await mqtt.async_subscribe(
                    self.hass, self.result_topic, self._result_received, 1
                )
                if self._stopped:
                    # stopped while the subscription was being made: do not keep it
                    unsubscribe()
                    raise BundleError("stopped")
                self._unsubscribe = unsubscribe

    @callback
    def async_stop(self) -> None:
        self._stopped = True
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        for future in self._pending.values():
            if not future.done():
                # the caller gets an error of the bundle, not a cancelled task
                future.set_exception(BundleError("stopped"))
                # nobody may be waiting any more (publish failed, caller cancelled)
                future.exception()
        self._pending.clear()

    async def async_send(
        self, commands: dict[str, Any], timeout: float = DEFAULT_TIMEOUT
    ) -> BundleResult:
        """Send the commands in one bundle and return the result.

        Raises BundleError when the bundle cannot be built, BundleRefusedError
        when HeishaMon refuses it as a whole and BundleTimeoutError when no
        result comes in time. BundleError("stopped") after the bundle went out
        means the outcome is unknown, like a timeout.
        """
        if self._stopped:
            raise BundleError("stopped")
        bundle_id = uuid.uuid4().hex[:16]
        message = build_request(bundle_id, commands)
        future: asyncio.Future[BundleResult] = self.hass.loop.create_future()
        self._pending[bundle_id] = future
        published = False
        try:
            # one limit for subscribing, publishing and waiting for the result
            async with asyncio.timeout(timeout):
                await self.async_start()
                # never retained: a retained bundle would run again on every reconnect
                published = True
                await mqtt.async_publish(self.hass, self.request_topic, message, 1, False)
                result = await future
        except TimeoutError as error:
            if not published:
                # nothing was sent, so the outcome is known
                raise BundleError("not_subscribed") from error
            raise BundleTimeoutError("no_result") from error
        finally:
            self._pending.pop(bundle_id, None)
            if future.done() and not future.cancelled():
                future.exception()
        if result.error is not None:
            raise BundleRefusedError(result.error)
        return result

    @callback
    def _result_received(self, message: mqtt.ReceiveMessage) -> None:
        result = parse_result(message.payload)
        if result is None:
            _LOGGER.debug("Ignoring a result that is not readable: %s", message.payload)
            return
        if result.id is None:
            # refused before the id was read (invalid JSON, id or size); requests
            # built here are checked against those limits, so it is someone else's
            return
        future = self._pending.get(result.id)
        if future is not None and not future.done():
            future.set_result(result)
