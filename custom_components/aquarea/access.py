"""Repairs issues from the access state HeishaMon publishes on MQTT.

Newer firmware publishes, retained, below ``<prefix>access/``:

- ``login``: ``1`` a web password is set, ``0`` no login
- ``https``: ``0`` off, ``1`` running, ``2`` on but not running
- ``http_mode``: ``0`` on, ``1`` redirect to HTTPS, ``2`` off
- ``fingerprint``: SHA-256 of the board's certificate, uppercase hex with colons

Reboot and firmware upload from Home Assistant need the API key once a login
is set, and HTTPS with the board's fingerprint once HTTPS is running. The
monitor keeps one Repairs issue per problem and config entry in step with what
the board reports. It never changes the options itself: a new fingerprint is
only adopted by the user in the repair flow. Older firmware never publishes
these topics, then no issue is raised.
"""
from __future__ import annotations

import logging
from typing import Optional

from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .auth import normalize_fingerprint
from .const import CONF_API_KEY, CONF_CERT_FINGERPRINT, CONF_USE_HTTPS, DOMAIN

_LOGGER = logging.getLogger(__name__)

ISSUE_API_KEY_NEEDED = "api_key_needed"
ISSUE_FINGERPRINT_NEEDED = "https_fingerprint_needed"
ISSUE_FINGERPRINT_CHANGED = "https_fingerprint_changed"
ISSUES = (ISSUE_API_KEY_NEEDED, ISSUE_FINGERPRINT_NEEDED, ISSUE_FINGERPRINT_CHANGED)
# translation of https_fingerprint_needed when the board serves no plain HTTP
TRANSLATION_HTTP_OFF = "https_fingerprint_needed_http_off"

TOPICS = ("login", "https", "http_mode", "fingerprint")
HTTPS_RUNNING = "1"
HTTP_MODE_OFF = "2"


def issue_id(key: str, entry_id: str) -> str:
    """Id of an issue of one config entry."""
    return f"{key}_{entry_id}"


def format_fingerprint(fingerprint: str) -> str:
    """64 hex characters as the board shows them: uppercase pairs with colons."""
    upper = fingerprint.upper()
    return ":".join(upper[i : i + 2] for i in range(0, len(upper), 2))


@callback
def async_delete_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Remove every access issue of a config entry."""
    for key in ISSUES:
        ir.async_delete_issue(hass, DOMAIN, issue_id(key, entry_id))


class AccessMonitor:
    """Follows ``<prefix>access/+`` and raises or clears the issues of one entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, mqtt_prefix: str) -> None:
        self.hass = hass
        self.entry = entry
        self.mqtt_prefix = mqtt_prefix
        # last payload of each access topic; None until it arrives
        self.values: dict[str, Optional[str]] = dict.fromkeys(TOPICS)
        # address of the board from <prefix>ip, for the certificate check
        self.host: Optional[str] = None
        self._unsubscribe: list[CALLBACK_TYPE] = []

    @property
    def reported_fingerprint(self) -> str:
        """Fingerprint the board reports, normalised; "" if none or not valid."""
        return normalize_fingerprint(self.values["fingerprint"]) or ""

    @property
    def https_running(self) -> bool:
        return self.values["https"] == HTTPS_RUNNING

    async def async_start(self) -> None:
        self._unsubscribe.append(
            await mqtt.async_subscribe(
                self.hass, f"{self.mqtt_prefix}access/+", self._message_received, 1
            )
        )
        self._unsubscribe.append(
            await mqtt.async_subscribe(
                self.hass, f"{self.mqtt_prefix}ip", self._ip_received, 1
            )
        )

    @callback
    def _ip_received(self, msg: mqtt.ReceiveMessage) -> None:
        payload = msg.payload
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8", errors="replace")
        self.host = str(payload).strip() or None

    @callback
    def async_stop(self) -> None:
        """Stop listening.

        The issues stay: deleting them on every reload would drop the user's
        "Ignore". They are removed when their condition is gone or the entry
        is removed.
        """
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe = []

    @callback
    def _message_received(self, msg: mqtt.ReceiveMessage) -> None:
        name = msg.topic.removeprefix(f"{self.mqtt_prefix}access/")
        if name not in self.values:
            return
        payload = msg.payload
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8", errors="replace")
        self.values[name] = str(payload).strip()
        self.async_update_issues()

    @callback
    def async_update_issues(self) -> None:
        """Bring the issues of this entry in line with the reported state."""
        options = self.entry.options
        has_key = bool(options.get(CONF_API_KEY))
        use_https = bool(options.get(CONF_USE_HTTPS))
        stored = options.get(CONF_CERT_FINGERPRINT) or ""
        reported = self.reported_fingerprint
        https_running = self.https_running
        http_off = self.values["http_mode"] == HTTP_MODE_OFF

        self._set(
            ISSUE_API_KEY_NEEDED,
            self.values["login"] == "1" and not has_key,
            ISSUE_API_KEY_NEEDED,
            {},
        )

        # HTTPS without a stored fingerprint is a mode of its own: the board's
        # certificate is then verified against the CAs Home Assistant trusts
        needed = not use_https and (https_running or http_off)
        self._set(
            ISSUE_FINGERPRINT_NEEDED,
            needed,
            TRANSLATION_HTTP_OFF if http_off else ISSUE_FINGERPRINT_NEEDED,
            {"reported": format_fingerprint(reported) if reported else "-"},
        )

        changed = (
            use_https
            and bool(stored)
            and https_running
            and bool(reported)
            and reported != normalize_fingerprint(stored)
        )
        self._set(
            ISSUE_FINGERPRINT_CHANGED,
            changed,
            ISSUE_FINGERPRINT_CHANGED,
            {
                "stored": format_fingerprint(stored),
                "reported": format_fingerprint(reported) if reported else "-",
            },
        )

    @callback
    def _set(
        self,
        key: str,
        active: bool,
        translation_key: str,
        placeholders: dict[str, str],
    ) -> None:
        the_id = issue_id(key, self.entry.entry_id)
        if not active:
            ir.async_delete_issue(self.hass, DOMAIN, the_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            the_id,
            data={"entry_id": self.entry.entry_id, "issue": key},
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=translation_key,
            translation_placeholders={"title": self.entry.title, **placeholders},
        )
