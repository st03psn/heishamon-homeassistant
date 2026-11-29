"""Repairs issues from the access state HeishaMon publishes (login, HTTPS, fingerprint)."""
import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
)

from custom_components.aquarea.const import (
    CONF_API_KEY,
    CONF_CERT_FINGERPRINT,
    CONF_ENTITY_MANAGEMENT,
    CONF_USE_HTTPS,
    DOMAIN,
)

PREFIX = "panasonic_heat_pump/"
IP = "192.168.1.50"
OTHER_PREFIX = "second_heat_pump/"
KEY = "0123456789abcdef0123456789abcdef"
FP = hashlib.sha256(b"heishamon certificate").hexdigest()
FP_COLONS = ":".join(FP[i : i + 2] for i in range(0, 64, 2)).upper()
FP_NEW = hashlib.sha256(b"regenerated certificate").hexdigest()
FP_NEW_COLONS = ":".join(FP_NEW[i : i + 2] for i in range(0, 64, 2)).upper()
COMPONENT = Path(__file__).parent.parent / "custom_components" / "aquarea"

API_KEY_NEEDED = "api_key_needed"
FINGERPRINT_NEEDED = "https_fingerprint_needed"
FINGERPRINT_CHANGED = "https_fingerprint_changed"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


async def _setup(hass, options=None, prefix=PREFIX):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"discovery_prefix": prefix},
        options=options or {},
        version=2,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _access(hass, prefix=PREFIX, **values):
    for name, value in values.items():
        # the broker delivers changes of a retained topic to subscribers without the retain flag
        async_fire_mqtt_message(hass, f"{prefix}access/{name}", value)
    await hass.async_block_till_done()


def _issue(hass, key, entry):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{key}_{entry.entry_id}")


def _issues(hass, entry):
    return {
        key
        for key in (API_KEY_NEEDED, FINGERPRINT_NEEDED, FINGERPRINT_CHANGED)
        if _issue(hass, key, entry) is not None
    }


async def _set_options(hass, entry, options):
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.async_block_till_done()


@pytest.fixture(autouse=True)
def served():
    """The TLS probe of the board: returns the fingerprint of the served certificate."""
    with patch(
        "custom_components.aquarea.repairs.async_served_fingerprint",
        AsyncMock(return_value=FP),
    ) as probe:
        yield probe


async def _start_fix(hass, key, entry, host=IP):
    assert await async_setup_component(hass, "repairs", {})
    if host:
        async_fire_mqtt_message(hass, f"{PREFIX}ip", host)
        await hass.async_block_till_done()
    manager = repairs_flow_manager(hass)
    return manager, await manager.async_init(
        DOMAIN, data={"issue_id": f"{key}_{entry.entry_id}"}
    )


async def test_no_issue_without_access_topics(hass, mqtt_mock):
    """Older firmware never publishes access/: nothing to report."""
    entry = await _setup(hass)
    async_fire_mqtt_message(hass, f"{PREFIX}main/Heatpump_State", "1")
    await hass.async_block_till_done()
    assert _issues(hass, entry) == set()
    assert [i for i in ir.async_get(hass).issues.values() if i.domain == DOMAIN] == []


async def test_access_off_raises_no_issue(hass, mqtt_mock):
    entry = await _setup(hass)
    await _access(hass, login="0", https="0", http_mode="0", fingerprint="")
    assert _issues(hass, entry) == set()


async def test_api_key_needed_follows_login_and_option(hass, mqtt_mock):
    entry = await _setup(hass)
    await _access(hass, login="1")
    issue = _issue(hass, API_KEY_NEEDED, entry)
    assert issue is not None
    assert issue.severity == ir.IssueSeverity.WARNING
    assert issue.is_fixable
    assert issue.translation_key == API_KEY_NEEDED

    await _access(hass, login="0")
    assert _issue(hass, API_KEY_NEEDED, entry) is None
    await _access(hass, login="1")
    assert _issue(hass, API_KEY_NEEDED, entry) is not None

    # an unrelated option change keeps it (after the reload the retained topics come again)
    await _set_options(hass, entry, {**entry.options, CONF_ENTITY_MANAGEMENT: "unavailable"})
    await _access(hass, login="1")
    assert _issue(hass, API_KEY_NEEDED, entry) is not None

    # with a key the issue goes away
    await _set_options(hass, entry, {**entry.options, CONF_API_KEY: KEY})
    await _access(hass, login="1")
    assert _issue(hass, API_KEY_NEEDED, entry) is None


async def test_no_api_key_issue_with_key(hass, mqtt_mock):
    entry = await _setup(hass, {CONF_API_KEY: KEY})
    await _access(hass, login="1")
    assert _issues(hass, entry) == set()


async def test_api_key_repair_flow_stores_key_and_keeps_options(hass, mqtt_mock):
    entry = await _setup(hass, {CONF_ENTITY_MANAGEMENT: "disable", CONF_USE_HTTPS: True,
                                CONF_CERT_FINGERPRINT: FP})
    await _access(hass, login="1")
    manager, result = await _start_fix(hass, API_KEY_NEEDED, entry)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["errors"] == {}

    result = await manager.async_configure(result["flow_id"], {CONF_API_KEY: "not a key"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_API_KEY: "invalid_api_key"}

    result = await manager.async_configure(result["flow_id"], {CONF_API_KEY: KEY.upper()})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert dict(entry.options) == {
        CONF_ENTITY_MANAGEMENT: "disable",
        CONF_USE_HTTPS: True,
        CONF_CERT_FINGERPRINT: FP,
        CONF_API_KEY: KEY,
    }
    await _access(hass, login="1")
    assert _issue(hass, API_KEY_NEEDED, entry) is None


async def test_fingerprint_needed_when_https_runs(hass, mqtt_mock):
    entry = await _setup(hass)
    await _access(hass, https="1", http_mode="0", fingerprint=FP_COLONS)
    issue = _issue(hass, FINGERPRINT_NEEDED, entry)
    assert issue is not None
    assert issue.is_fixable
    assert issue.severity == ir.IssueSeverity.WARNING
    assert issue.translation_key == FINGERPRINT_NEEDED
    assert issue.translation_placeholders["reported"] == FP_COLONS
    assert _issue(hass, FINGERPRINT_CHANGED, entry) is None

    # on but not running: nothing to pin
    await _access(hass, https="2")
    assert _issue(hass, FINGERPRINT_NEEDED, entry) is None
    await _access(hass, https="1")
    assert _issue(hass, FINGERPRINT_NEEDED, entry) is not None


async def test_no_issue_with_https_verified_by_ca(hass, mqtt_mock):
    """HTTPS without a fingerprint verifies the board's own certificate against the CAs."""
    entry = await _setup(hass, {CONF_USE_HTTPS: True})
    await _access(hass, https="1", http_mode="1", fingerprint=FP_COLONS)
    assert _issues(hass, entry) == set()
    await _access(hass, http_mode="2")
    assert _issues(hass, entry) == set()
    # switching HTTPS off in the options brings the issue
    await _set_options(hass, entry, {CONF_USE_HTTPS: False})
    await _access(hass, https="1", http_mode="1", fingerprint=FP_COLONS)
    assert _issues(hass, entry) == {FINGERPRINT_NEEDED}


async def test_fingerprint_needed_when_http_is_off(hass, mqtt_mock):
    entry = await _setup(hass)
    await _access(hass, https="2", http_mode="2", fingerprint="")
    issue = _issue(hass, FINGERPRINT_NEEDED, entry)
    assert issue is not None
    assert issue.translation_key == "https_fingerprint_needed_http_off"
    assert issue.translation_placeholders["reported"] == "-"
    await _access(hass, http_mode="1")
    assert _issue(hass, FINGERPRINT_NEEDED, entry) is None


async def test_fingerprint_needed_flow_adopts_reported_fingerprint(hass, mqtt_mock, served):
    options = {CONF_ENTITY_MANAGEMENT: "disable", CONF_API_KEY: KEY}
    entry = await _setup(hass, options)
    await _access(hass, https="1", http_mode="2", fingerprint=FP_COLONS)
    manager, result = await _start_fix(hass, FINGERPRINT_NEEDED, entry)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"]["reported"] == FP_COLONS
    # nothing is adopted before the user confirms
    assert dict(entry.options) == options
    served.assert_not_called()

    result = await manager.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # the certificate the board serves was checked
    served.assert_awaited_once_with(IP)
    await hass.async_block_till_done()
    assert dict(entry.options) == {**options, CONF_USE_HTTPS: True, CONF_CERT_FINGERPRINT: FP}
    # the entry was reloaded with the new options
    assert entry.state is ConfigEntryState.LOADED
    hub_access = hass.data[DOMAIN][entry.entry_id]["access"]
    assert hub_access.values["fingerprint"] is None  # a fresh monitor after the reload
    await _access(hass, https="1", http_mode="2", fingerprint=FP_COLONS)
    assert _issues(hass, entry) == set()


async def test_fingerprint_flow_shows_again_when_fingerprint_changes(hass, mqtt_mock, served):
    served.return_value = FP_NEW
    entry = await _setup(hass)
    await _access(hass, https="1", fingerprint=FP_COLONS)
    manager, result = await _start_fix(hass, FINGERPRINT_NEEDED, entry)
    assert result["description_placeholders"]["reported"] == FP_COLONS
    await _access(hass, fingerprint=FP_NEW_COLONS)
    result = await manager.async_configure(result["flow_id"], {})
    # not confirmed what was shown: show the new one first, with an error
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "fingerprint_changed"}
    assert result["description_placeholders"]["reported"] == FP_NEW_COLONS
    served.assert_not_called()
    assert CONF_CERT_FINGERPRINT not in entry.options
    result = await manager.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_CERT_FINGERPRINT] == FP_NEW


async def test_fingerprint_flow_aborts_without_reported_fingerprint(hass, mqtt_mock):
    entry = await _setup(hass)
    await _access(hass, http_mode="2", https="2", fingerprint="")
    manager, result = await _start_fix(hass, FINGERPRINT_NEEDED, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_fingerprint"
    assert dict(entry.options) == {}
    # an aborted flow leaves the issue
    assert _issue(hass, FINGERPRINT_NEEDED, entry) is not None


async def test_fingerprint_flow_aborts_when_https_not_running(hass, mqtt_mock, served):
    entry = await _setup(hass)
    await _access(hass, https="1", http_mode="2", fingerprint=FP_COLONS)
    manager, result = await _start_fix(hass, FINGERPRINT_NEEDED, entry)
    assert result["type"] is FlowResultType.FORM
    await _access(hass, https="2")
    result = await manager.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "https_not_running"
    assert dict(entry.options) == {}
    served.assert_not_called()
    assert _issue(hass, FINGERPRINT_NEEDED, entry) is not None
    # opened while HTTPS is not running
    _, result = await _start_fix(hass, FINGERPRINT_NEEDED, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "https_not_running"


async def test_fingerprint_flow_refuses_other_served_certificate(hass, mqtt_mock, served):
    served.return_value = FP_NEW
    entry = await _setup(hass)
    await _access(hass, https="1", fingerprint=FP_COLONS)
    manager, result = await _start_fix(hass, FINGERPRINT_NEEDED, entry)
    result = await manager.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "fingerprint_mismatch"}
    assert dict(entry.options) == {}
    # once the board serves the reported certificate, it is adopted
    served.return_value = FP
    result = await manager.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_CERT_FINGERPRINT] == FP


@pytest.mark.parametrize("error", [OSError("refused"), TimeoutError(), UnicodeError("label too long"), ValueError("NUL")])
async def test_fingerprint_flow_cannot_connect(hass, mqtt_mock, served, error):
    served.side_effect = error
    entry = await _setup(hass)
    await _access(hass, https="1", fingerprint=FP_COLONS)
    manager, result = await _start_fix(hass, FINGERPRINT_NEEDED, entry)
    result = await manager.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert dict(entry.options) == {}


async def test_fingerprint_flow_without_board_address(hass, mqtt_mock, served):
    entry = await _setup(hass)
    await _access(hass, https="1", fingerprint=FP_COLONS)
    manager, result = await _start_fix(hass, FINGERPRINT_NEEDED, entry, host=None)
    result = await manager.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "cannot_connect"}
    served.assert_not_called()
    assert dict(entry.options) == {}


async def test_fingerprint_changed(hass, mqtt_mock):
    entry = await _setup(hass, {CONF_USE_HTTPS: True, CONF_CERT_FINGERPRINT: FP})
    await _access(hass, https="1", http_mode="1", fingerprint=FP_COLONS)
    assert _issues(hass, entry) == set()
    # lowercase without colons is the same fingerprint
    await _access(hass, fingerprint=FP)
    assert _issues(hass, entry) == set()

    await _access(hass, fingerprint=FP_NEW_COLONS)
    issue = _issue(hass, FINGERPRINT_CHANGED, entry)
    assert issue is not None
    assert issue.is_fixable
    assert issue.translation_placeholders["stored"] == FP_COLONS
    assert issue.translation_placeholders["reported"] == FP_NEW_COLONS
    assert _issue(hass, FINGERPRINT_NEEDED, entry) is None

    # HTTPS not running, or no fingerprint reported: no comparison
    await _access(hass, https="2")
    assert _issues(hass, entry) == set()
    await _access(hass, https="1", fingerprint="")
    assert _issues(hass, entry) == set()
    await _access(hass, fingerprint=FP_NEW_COLONS)
    assert _issues(hass, entry) == {FINGERPRINT_CHANGED}
    await _access(hass, fingerprint=FP_COLONS)
    assert _issues(hass, entry) == set()


async def test_fingerprint_changed_flow_adopts_new_and_keeps_options(hass, mqtt_mock, served):
    served.return_value = FP_NEW
    options = {CONF_USE_HTTPS: True, CONF_CERT_FINGERPRINT: FP, CONF_API_KEY: KEY,
               CONF_ENTITY_MANAGEMENT: "unavailable"}
    entry = await _setup(hass, options)
    await _access(hass, login="1", https="1", http_mode="2", fingerprint=FP_NEW_COLONS)
    assert _issues(hass, entry) == {FINGERPRINT_CHANGED}
    manager, result = await _start_fix(hass, FINGERPRINT_CHANGED, entry)
    assert result["type"] is FlowResultType.FORM
    assert result["description_placeholders"] == {"stored": FP_COLONS, "reported": FP_NEW_COLONS}
    assert dict(entry.options) == options

    result = await manager.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert dict(entry.options) == {**options, CONF_CERT_FINGERPRINT: FP_NEW}
    await _access(hass, login="1", https="1", http_mode="2", fingerprint=FP_NEW_COLONS)
    assert _issues(hass, entry) == set()


async def test_issues_kept_on_unload_and_removed_with_entry(hass, mqtt_mock):
    entry = await _setup(hass)
    await _access(hass, login="1", https="1", fingerprint=FP_COLONS)
    assert _issues(hass, entry) == {API_KEY_NEEDED, FINGERPRINT_NEEDED}
    # the user ignores one
    ir.async_ignore_issue(hass, DOMAIN, f"{API_KEY_NEEDED}_{entry.entry_id}", True)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    # unloading keeps the issues (and the ignore)
    assert _issues(hass, entry) == {API_KEY_NEEDED, FINGERPRINT_NEEDED}
    # no longer listening
    await _access(hass, login="0", https="0")
    assert _issues(hass, entry) == {API_KEY_NEEDED, FINGERPRINT_NEEDED}

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await _access(hass, login="1", https="1", fingerprint=FP_COLONS)
    assert _issues(hass, entry) == {API_KEY_NEEDED, FINGERPRINT_NEEDED}
    assert _issue(hass, API_KEY_NEEDED, entry).dismissed_version is not None
    assert _issue(hass, FINGERPRINT_NEEDED, entry).dismissed_version is None
    await _access(hass, https="0")
    assert _issues(hass, entry) == {API_KEY_NEEDED}
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert _issues(hass, entry) == set()


async def test_issues_are_per_entry(hass, mqtt_mock):
    first = await _setup(hass)
    second = await _setup(hass, prefix=OTHER_PREFIX)
    await _access(hass, prefix=OTHER_PREFIX, login="1")
    assert _issues(hass, first) == set()
    assert _issues(hass, second) == {API_KEY_NEEDED}
    await _access(hass, login="1", https="1", fingerprint=FP_COLONS)
    assert _issues(hass, first) == {API_KEY_NEEDED, FINGERPRINT_NEEDED}
    assert _issues(hass, second) == {API_KEY_NEEDED}


def test_issue_translations():
    keys = {
        API_KEY_NEEDED,
        FINGERPRINT_NEEDED,
        "https_fingerprint_needed_http_off",
        FINGERPRINT_CHANGED,
    }
    en = json.loads((COMPONENT / "translations/en.json").read_text(encoding="utf-8"))["issues"]
    de = json.loads((COMPONENT / "translations/de.json").read_text(encoding="utf-8"))["issues"]
    assert set(en) == set(de)
    for key in keys:
        for issues in (en, de):
            issue = issues[key]
            # a fixable issue has its text in the flow (hassfest: no description)
            assert "description" not in issue
            assert "confirm" in issue["fix_flow"]["step"]
            assert "{title}" in issue["title"]
    for key in keys - {API_KEY_NEEDED}:
        for issues in (en, de):
            assert "{reported}" in issues[key]["fix_flow"]["step"]["confirm"]["description"]
            flow = issues[key]["fix_flow"]
            assert set(flow["error"]) == {"fingerprint_changed", "fingerprint_mismatch", "cannot_connect"}
            assert {"no_fingerprint", "https_not_running", "entry_not_found"} <= set(flow["abort"])
    for issues in (en, de):
        assert "{stored}" in issues[FINGERPRINT_CHANGED]["fix_flow"]["step"]["confirm"]["description"]
