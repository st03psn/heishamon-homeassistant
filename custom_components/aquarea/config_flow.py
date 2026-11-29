"""Config flow to configure HeishaMon integration."""
from __future__ import annotations

from collections.abc import Awaitable
import logging
import re
from typing import Any, Optional

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.config_entry_flow import DiscoveryFlowHandler
from homeassistant.helpers.service_info.mqtt import MqttServiceInfo

from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .auth import normalize_api_key, normalize_fingerprint
from .const import (
    CONF_API_KEY,
    CONF_CERT_FINGERPRINT,
    CONF_CONTROL_OUTDOOR_SENSOR,
    CONF_CONTROL_OVERHEAT,
    CONF_CONTROL_QUIET_MODE,
    CONF_CONTROL_ROOM_SENSOR,
    CONF_CONTROL_RUN_EXTENSION,
    CONF_CONTROL_SECOND_ROOM_SENSOR,
    CONF_CONTROL_SHADOW,
    CONF_ENTITY_MANAGEMENT,
    CONF_FAILSAFE_HEARTBEAT,
    CONTROL_OPTIONS,
    CONF_FIRMWARE_REPOSITORY,
    CONF_FIRMWARE_SOURCE,
    CONF_HIDE_WITHOUT_EFFECT,
    CONF_SETTINGS_GUARD,
    CONF_USE_HTTPS,
    DEFAULT_FIRMWARE_SOURCE,
    DOMAIN,
    ENTITY_MANAGEMENT_MODES,
    FIRMWARE_REPOSITORY_PATTERN,
    FIRMWARE_SOURCE_CUSTOM,
    FIRMWARE_SOURCES,
    MODE_ENABLE_ONLY,
)

_LOGGER = logging.getLogger(__name__)

# not stored: go on to the step of the control modules
CONF_CONFIGURE_CONTROL = "configure_control"
SENSOR_OPTIONS = (
    CONF_CONTROL_ROOM_SENSOR,
    CONF_CONTROL_SECOND_ROOM_SENSOR,
    CONF_CONTROL_OUTDOOR_SENSOR,
)


async def _async_has_devices(_: HomeAssistant) -> bool:
    """MQTT is set as dependency, so that should be sufficient."""
    return True


class HeishaMonFlowHandler(DiscoveryFlowHandler[Awaitable[bool]], domain=DOMAIN):
    """Handle HeishaMon config flow. The MQTT step is inherited from the parent class."""

    VERSION = 2

    def __init__(self) -> None:
        """Set up the config flow."""

        self._prefix: Optional[str] = None
        super().__init__(DOMAIN, "HeishaMon", _async_has_devices)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return HeishaMonOptionsFlow()

    async def async_step_mqtt(self, discovery_info: MqttServiceInfo) -> FlowResult:
        """Handle a flow initialized by MQTT discovery"""
        _LOGGER.debug(
            f"Starting MQTT discovery for heishamon with {discovery_info.topic}"
        )
        if not discovery_info.topic.endswith("main/Heatpump_State"):
            # not a heishamon message
            return self.async_abort(reason="invalid_discovery_info")
        self._prefix = discovery_info.topic.replace("main/Heatpump_State", "")
        _LOGGER.debug(f"The integration will use prefix '{self._prefix}'")

        unique_id = f"{DOMAIN}-{self._prefix}"
        existing_ids = self._async_current_ids()
        # backward compatibility with < 0.9.0
        if "aquarea" in existing_ids and unique_id == "aquarea-panasonic_heat_pump/":
            existing_ids.add("aquarea-panasonic_heat_pump/")
        if unique_id in existing_ids:
            _LOGGER.debug(
                f"[{self._prefix}] ignoring because it has already been configured"
            )
            return self.async_abort(reason="instance_already_configured")

        await self.async_set_unique_id(unique_id)
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm setup to user and create the entry"""

        if not self._prefix:
            return self.async_abort(reason="unsupported_manual_setup")

        data = {"discovery_prefix": self._prefix}

        if user_input is None:
            return self.async_show_form(
                step_id="confirm",
                description_placeholders={
                    "discovery_topic": self._prefix,
                },
            )

        return self.async_create_entry(
            title=f"HeishaMon via {self._prefix} topic", data=data
        )


class HeishaMonOptionsFlow(OptionsFlow):
    """Choose how entities follow the installation reported by the heat pump."""

    def __init__(self) -> None:
        self._general: dict[str, Any] = {}

    def _control_options(self) -> dict[str, Any]:
        return {k: v for k, v in self.config_entry.options.items() if k in CONTROL_OPTIONS}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = dict(user_input)
            key = normalize_api_key(user_input.get(CONF_API_KEY))
            fingerprint = normalize_fingerprint(user_input.get(CONF_CERT_FINGERPRINT))
            if key is None:
                errors[CONF_API_KEY] = "invalid_api_key"
            if fingerprint is None:
                errors[CONF_CERT_FINGERPRINT] = "invalid_cert_fingerprint"
            repository = (user_input.get(CONF_FIRMWARE_REPOSITORY) or "").strip()
            if user_input.get(CONF_FIRMWARE_SOURCE) == FIRMWARE_SOURCE_CUSTOM:
                if not re.fullmatch(FIRMWARE_REPOSITORY_PATTERN, repository):
                    errors[CONF_FIRMWARE_REPOSITORY] = "invalid_firmware_repository"
            if not errors:
                # no login: store no key at all
                if key:
                    user_input[CONF_API_KEY] = key
                else:
                    user_input.pop(CONF_API_KEY, None)
                # no fingerprint: verify against the CAs Home Assistant trusts
                if fingerprint:
                    user_input[CONF_CERT_FINGERPRINT] = fingerprint
                else:
                    user_input.pop(CONF_CERT_FINGERPRINT, None)
                # the repository is only used by the custom source
                if user_input.get(CONF_FIRMWARE_SOURCE) == FIRMWARE_SOURCE_CUSTOM:
                    user_input[CONF_FIRMWARE_REPOSITORY] = repository
                else:
                    user_input.pop(CONF_FIRMWARE_REPOSITORY, None)
                configure_control = user_input.pop(CONF_CONFIGURE_CONTROL, False)
                if configure_control:
                    self._general = user_input
                    return await self.async_step_control()
                # the control options are set in their own step and kept here
                return self.async_create_entry(data={**self._control_options(), **user_input})
        values = user_input if user_input is not None else self.config_entry.options
        return self.async_show_form(
            step_id="init",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ENTITY_MANAGEMENT,
                        default=values.get(CONF_ENTITY_MANAGEMENT, MODE_ENABLE_ONLY),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=ENTITY_MANAGEMENT_MODES,
                            mode=SelectSelectorMode.LIST,
                            translation_key=CONF_ENTITY_MANAGEMENT,
                        )
                    ),
                    vol.Required(
                        CONF_HIDE_WITHOUT_EFFECT,
                        default=values.get(CONF_HIDE_WITHOUT_EFFECT, True),
                    ): bool,
                    vol.Required(
                        CONF_SETTINGS_GUARD,
                        default=values.get(CONF_SETTINGS_GUARD, True),
                    ): bool,
                    # suggested value, not default: clearing the field must work
                    vol.Optional(
                        CONF_API_KEY,
                        description={"suggested_value": values.get(CONF_API_KEY, "")},
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                    vol.Required(
                        CONF_USE_HTTPS,
                        default=values.get(CONF_USE_HTTPS, False),
                    ): bool,
                    vol.Optional(
                        CONF_CERT_FINGERPRINT,
                        description={
                            "suggested_value": values.get(CONF_CERT_FINGERPRINT, "")
                        },
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Required(
                        CONF_FIRMWARE_SOURCE,
                        default=values.get(CONF_FIRMWARE_SOURCE, DEFAULT_FIRMWARE_SOURCE),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=FIRMWARE_SOURCES,
                            mode=SelectSelectorMode.LIST,
                            translation_key=CONF_FIRMWARE_SOURCE,
                        )
                    ),
                    vol.Optional(
                        CONF_FIRMWARE_REPOSITORY,
                        description={
                            "suggested_value": values.get(CONF_FIRMWARE_REPOSITORY, "")
                        },
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Required(
                        CONF_FAILSAFE_HEARTBEAT,
                        default=values.get(CONF_FAILSAFE_HEARTBEAT, False),
                    ): bool,
                    vol.Required(CONF_CONFIGURE_CONTROL, default=False): bool,
                }
            ),
        )

    async def async_step_control(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Control modules (beta): shadow mode, sensors, modules."""
        errors: dict[str, str] = {}
        if user_input is not None and CONF_CONTROL_SHADOW in user_input:
            control = {k: user_input.get(k, False) for k in (
                CONF_CONTROL_SHADOW,
                CONF_CONTROL_QUIET_MODE,
                CONF_CONTROL_OVERHEAT,
                CONF_CONTROL_RUN_EXTENSION,
            )}
            for key in SENSOR_OPTIONS:
                if user_input.get(key):
                    control[key] = user_input[key]
            needs_room = control[CONF_CONTROL_OVERHEAT] or control[CONF_CONTROL_RUN_EXTENSION]
            if control[CONF_CONTROL_SHADOW] and needs_room and not control.get(CONF_CONTROL_ROOM_SENSOR):
                errors[CONF_CONTROL_ROOM_SENSOR] = "room_sensor_required"
            else:
                return self.async_create_entry(data={**self._general, **control})
            values: dict[str, Any] = user_input
        else:
            values = dict(self.config_entry.options)
        temperature = EntitySelector(
            EntitySelectorConfig(domain="sensor", device_class="temperature")
        )
        schema: dict[Any, Any] = {
            vol.Required(CONF_CONTROL_SHADOW, default=values.get(CONF_CONTROL_SHADOW, False)): bool,
        }
        for key in SENSOR_OPTIONS:
            # suggested value, not default: clearing the field must work
            schema[vol.Optional(key, description={"suggested_value": values.get(key)})] = temperature
        for key in (CONF_CONTROL_QUIET_MODE, CONF_CONTROL_OVERHEAT, CONF_CONTROL_RUN_EXTENSION):
            schema[vol.Required(key, default=values.get(key, False))] = bool
        return self.async_show_form(
            step_id="control", errors=errors, data_schema=vol.Schema(schema)
        )
