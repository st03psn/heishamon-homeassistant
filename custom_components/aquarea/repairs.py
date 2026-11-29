"""Repair flows of the access issues (API key, HTTPS fingerprint)."""
from __future__ import annotations

import logging

from typing import Any, Optional

import voluptuous as vol

from homeassistant import data_entry_flow
from homeassistant.components.repairs import RepairsFlow
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from .access import ISSUE_API_KEY_NEEDED, AccessMonitor, format_fingerprint
from .auth import async_served_fingerprint, normalize_api_key
from .const import CONF_API_KEY, CONF_CERT_FINGERPRINT, CONF_USE_HTTPS, DOMAIN

_LOGGER = logging.getLogger(__name__)


class _EntryRepairFlow(RepairsFlow):
    """Repair flow that changes the options of one config entry."""

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> data_entry_flow.FlowResult:
        """The repairs manager passes the issue id as input: not an answer of the user."""
        return await self.async_step_confirm()

    def _entry(self) -> Optional[ConfigEntry]:
        return self.hass.config_entries.async_get_entry(self._entry_id)

    def _update_options(self, entry: ConfigEntry, changes: dict[str, Any]) -> None:
        """Merge the changes into the options; the update listener reloads the entry."""
        self.hass.config_entries.async_update_entry(
            entry, options={**entry.options, **changes}
        )


class ApiKeyRepairFlow(_EntryRepairFlow):
    """Ask for the API key the board needs since a login is set."""

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> data_entry_flow.FlowResult:
        entry = self._entry()
        if entry is None:
            return self.async_abort(reason="entry_not_found")
        errors: dict[str, str] = {}
        if user_input is not None:
            key = normalize_api_key(user_input.get(CONF_API_KEY))
            if key:
                self._update_options(entry, {CONF_API_KEY: key})
                return self.async_create_entry(data={})
            errors[CONF_API_KEY] = "invalid_api_key"
        return self.async_show_form(
            step_id="confirm",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_API_KEY): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    )
                }
            ),
        )


class FingerprintRepairFlow(_EntryRepairFlow):
    """Show the fingerprint the board reports and adopt it once the user confirms."""

    def __init__(self, entry_id: str) -> None:
        super().__init__(entry_id)
        # fingerprint shown in the form; only this one is adopted
        self._shown: Optional[str] = None

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> data_entry_flow.FlowResult:
        entry = self._entry()
        if entry is None:
            return self.async_abort(reason="entry_not_found")
        monitor: Optional[AccessMonitor] = (
            self.hass.data.get(DOMAIN, {}).get(self._entry_id, {}).get("access")
        )
        reported = monitor.reported_fingerprint if monitor is not None else ""
        if not reported:
            return self.async_abort(reason="no_fingerprint")
        # never switch to HTTPS against a board that does not serve it
        if not monitor.https_running:
            return self.async_abort(reason="https_not_running")
        errors: dict[str, str] = {}
        if user_input is not None:
            if self._shown != reported:
                # the user compared another fingerprint than the one reported now
                errors["base"] = "fingerprint_changed"
            elif (error := await self._check_served(monitor.host, reported)) is not None:
                errors["base"] = error
            else:
                self._update_options(
                    entry, {CONF_USE_HTTPS: True, CONF_CERT_FINGERPRINT: reported}
                )
                return self.async_create_entry(data={})
        self._shown = reported
        stored = entry.options.get(CONF_CERT_FINGERPRINT) or ""
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders={
                "reported": format_fingerprint(reported),
                "stored": format_fingerprint(stored) if stored else "-",
            },
        )

    async def _check_served(self, host: Optional[str], reported: str) -> Optional[str]:
        """Error key unless the board serves the certificate it reports over MQTT."""
        if not host:
            return "cannot_connect"
        try:
            served = await async_served_fingerprint(host)
        except (OSError, TimeoutError, ValueError) as err:
            _LOGGER.debug("No TLS connection to HeishaMon at %s: %r", host, err)
            return "cannot_connect"
        if served != reported:
            _LOGGER.warning(
                "HeishaMon at %s serves a certificate with SHA-256 %s, but reports %s",
                host,
                served,
                reported,
            )
            return "fingerprint_mismatch"
        return None


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Create the flow of an access issue."""
    data = data or {}
    entry_id = str(data.get("entry_id", ""))
    if data.get("issue") == ISSUE_API_KEY_NEEDED:
        return ApiKeyRepairFlow(entry_id)
    return FingerprintRepairFlow(entry_id)
