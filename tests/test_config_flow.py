"""Config flow and options flow tests."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from pathlib import Path

import probatio
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_SCAN_INTERVAL, CONF_TOKEN
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import config_validation as cv

from custom_components.pik_comfort.api import PikComfortAPI
from custom_components.pik_comfort.config_flow import (
    CONF_REQUEST_NEW_TOKEN,
    CONF_TOKEN_TTL,
    _is_custom_base_url,
)
from custom_components.pik_comfort.const import (
    CONF_BASE_URL,
    CONF_DEVICE_NAME,
    CONF_PHONE_NUMBER,
    DEFAULT_BASE_URL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MIN_SCAN_INTERVAL,
)

from .conftest import Credentials

TRANSLATIONS = (
    Path(__file__).parent.parent
    / "custom_components"
    / "pik_comfort"
    / "translations"
)


def _require(value: str | None, name: str) -> str:
    if value is None:
        pytest.skip(f"{name} is required for this test")
    return value


async def _start_user_flow(hass):
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
    )


def _serialize_form(result):
    """Serialize a form the same way Home Assistant does for the frontend."""
    return probatio.to_field_list(
        result["data_schema"], custom_serializer=cv.custom_serializer
    )


async def test_user_form_is_shown(hass, pik_cloud):
    """The integration starts with the phone/device form."""
    result = await _start_user_flow(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {}


async def test_full_config_flow_with_password(
    hass, pik_cloud, pik_credentials: Credentials
):
    """A valid phone number and password create a config entry."""
    password = _require(pik_credentials.password, "PIK_COMFORT_PASSWORD")

    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PHONE_NUMBER: pik_credentials.phone,
            CONF_DEVICE_NAME: "pytest-device",
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "password_input"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PASSWORD: password},
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PHONE_NUMBER] == pik_credentials.phone
    assert result["data"][CONF_TOKEN]
    assert CONF_PASSWORD not in result["data"]
    assert CONF_DEVICE_NAME not in result["data"]
    assert result["options"] == {CONF_DEVICE_NAME: "pytest-device"}
    assert CONF_SCAN_INTERVAL not in result["data"]
    assert CONF_BASE_URL not in result["data"]
    assert result["result"].unique_id == pik_credentials.phone


@pytest.mark.fake_cloud
async def test_custom_base_url_is_stored(
    hass, pik_cloud, pik_credentials: Credentials, monkeypatch
):
    """An explicitly entered backend address is pinned to the entry."""
    base_url = str(pik_cloud.client.make_url("")).rstrip("/")
    # Make the fake cloud a custom address relative to the effective default.
    monkeypatch.setattr(PikComfortAPI, "BASE_PIK_URL", "http://default.invalid")

    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PHONE_NUMBER: pik_credentials.phone,
            CONF_DEVICE_NAME: "pytest-device",
            CONF_TOKEN: pik_credentials.token,
            CONF_BASE_URL: base_url + "/",
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_BASE_URL] == base_url


async def test_user_form_leaves_base_url_empty(hass, pik_cloud):
    """An empty field means the default backend; nothing is pre-pinned."""
    result = await _start_user_flow(hass)

    markers = {
        marker.schema: marker for marker in result["data_schema"].schema
    }
    assert markers[CONF_BASE_URL].description["suggested_value"] == ""


def test_custom_base_url_is_relative_to_effective_default(monkeypatch):
    """The built-in address is custom when the environment changes the default."""
    monkeypatch.setattr(
        PikComfortAPI, "BASE_PIK_URL", "http://effective.default:8765"
    )

    assert not _is_custom_base_url(None)
    assert not _is_custom_base_url("")
    assert not _is_custom_base_url("http://effective.default:8765")
    assert _is_custom_base_url(DEFAULT_BASE_URL)


async def test_base_url_field_explains_default(hass, pik_cloud):
    """The field hint names the runtime default instead of hardcoding it."""
    result = await _start_user_flow(hass)

    assert (
        result["description_placeholders"]["default_base_url"]
        == PikComfortAPI.BASE_PIK_URL
    )

    for name in ("ru.json", "en.json"):
        data = json.loads((TRANSLATIONS / name).read_text(encoding="utf-8"))
        for step in ("user", "reconfigure"):
            hint = data["config"]["step"][step]["data_description"]["base_url"]
            assert "{default_base_url}" in hint


@pytest.mark.fake_cloud
@pytest.mark.parametrize(
    "base_url",
    [
        "ftp://example.com",
        "http://",
        "http://user:password@example.com",
        "http://example.com/api?query=1",
        "http://example.com/#fragment",
    ],
)
async def test_invalid_base_url_is_rejected(
    hass, pik_cloud, pik_credentials: Credentials, base_url: str
):
    """Malformed addresses are rejected instead of reaching the network."""
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PHONE_NUMBER: pik_credentials.phone,
            CONF_DEVICE_NAME: "pytest-device",
            CONF_TOKEN: pik_credentials.token,
            CONF_BASE_URL: base_url,
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_BASE_URL: "base_url_invalid"}


async def test_password_form_is_json_serializable(
    hass, pik_cloud, pik_credentials: Credentials
):
    """The password form can be rendered by the frontend."""
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PHONE_NUMBER: pik_credentials.phone,
            CONF_DEVICE_NAME: "pytest-device",
        },
    )

    assert result["step_id"] == "password_input"
    fields = {field["name"]: field for field in _serialize_form(result)}
    assert fields[CONF_TOKEN_TTL]["type"] == "string"


def test_ttl_form_field_is_not_masked_by_frontend() -> None:
    """The frontend masks fields whose name contains password/secret/token."""
    masked_parts = ("password", "secret", "token")
    assert not any(part in CONF_TOKEN_TTL for part in masked_parts)


def test_ttl_field_translations_match_form_field() -> None:
    """Every form that asks for a token lifetime has a label for the field."""
    steps = ("password_input", "reconfigure_password", "reauth_confirm")
    for name in ("ru.json", "en.json"):
        data = json.loads((TRANSLATIONS / name).read_text(encoding="utf-8"))
        for step in steps:
            assert CONF_TOKEN_TTL in data["config"]["step"][step]["data"]


def test_default_hints_name_the_default() -> None:
    """Every field with a default explains it as a default, not as empty input."""
    expected = {
        ("config", "user"): (CONF_BASE_URL,),
        ("config", "password_input"): (CONF_TOKEN_TTL,),
        ("config", "reauth_confirm"): (CONF_TOKEN_TTL,),
        ("config", "reconfigure"): (CONF_BASE_URL,),
        ("config", "reconfigure_password"): (CONF_TOKEN_TTL,),
        ("options", "init"): (CONF_SCAN_INTERVAL,),
    }
    for name, prefix in (("ru.json", "По умолчанию:"), ("en.json", "Default:")):
        data = json.loads((TRANSLATIONS / name).read_text(encoding="utf-8"))
        for (section, step), fields in expected.items():
            hints = data[section]["step"][step]["data_description"]
            for field in fields:
                assert hints[field].startswith(prefix)


async def test_config_flow_sends_explicit_token_ttl(
    hass, pik_cloud, pik_credentials: Credentials
):
    """The optional token lifetime is sent to the API in seconds."""
    password = _require(pik_credentials.password, "PIK_COMFORT_PASSWORD")

    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PHONE_NUMBER: pik_credentials.phone,
            CONF_DEVICE_NAME: "pytest-device",
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PASSWORD: password, CONF_TOKEN_TTL: 3600},
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert pik_cloud.token_auth_requests[-1]["ttl"] == "3600"


async def test_config_flow_uses_default_token_ttl(
    hass, pik_cloud, pik_credentials: Credentials
):
    """An empty token lifetime keeps the year-long default."""
    password = _require(pik_credentials.password, "PIK_COMFORT_PASSWORD")

    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PHONE_NUMBER: pik_credentials.phone,
            CONF_DEVICE_NAME: "pytest-device",
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PASSWORD: password, CONF_TOKEN_TTL: ""},
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert pik_cloud.token_auth_requests[-1]["ttl"] == "31536000"


@pytest.mark.parametrize("ttl", ["0", "-60", "soon"])
async def test_config_flow_rejects_invalid_token_ttl(
    hass, pik_cloud, pik_credentials: Credentials, ttl: str
):
    """Token lifetime must be a positive integer number of seconds."""
    password = _require(pik_credentials.password, "PIK_COMFORT_PASSWORD")

    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PHONE_NUMBER: pik_credentials.phone,
            CONF_DEVICE_NAME: "pytest-device",
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PASSWORD: password, CONF_TOKEN_TTL: ttl},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "password_input"
    assert result["errors"] == {CONF_TOKEN_TTL: "token_ttl_invalid"}


async def test_password_is_not_logged(
    hass, pik_cloud, pik_credentials: Credentials, caplog
):
    """The password never appears in logs, including debug output."""
    password = _require(pik_credentials.password, "PIK_COMFORT_PASSWORD")
    if pik_cloud is not None:
        # The development password is an ordinary word, so it occurs in
        # unrelated log messages. Use a sentinel to test the submitted value.
        password = f"sentinel-{secrets.token_hex(8)}"
        pik_cloud.PASSWORD = password
    caplog.set_level(logging.DEBUG)

    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PHONE_NUMBER: pik_credentials.phone,
            CONF_DEVICE_NAME: "pytest-device",
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PASSWORD: password},
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert password not in caplog.text


async def test_phone_number_is_normalized(hass, pik_cloud, pik_credentials: Credentials):
    """A human-formatted Russian phone number is normalized before saving."""
    phone = pik_credentials.phone
    formatted_phone = (
        f"+{phone[0]} ({phone[1:4]}) {phone[4:7]}-{phone[7:9]}-{phone[9:11]}"
    )

    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PHONE_NUMBER: formatted_phone,
            CONF_DEVICE_NAME: "pytest-device",
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "password_input"


async def test_duplicate_phone_number_aborts(
    hass, pik_cloud, pik_credentials: Credentials, mock_config_entry
):
    """The same account cannot be configured twice."""
    mock_config_entry.add_to_hass(hass)

    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PHONE_NUMBER: pik_credentials.phone,
            CONF_DEVICE_NAME: "pytest-device",
        },
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_invalid_phone_number(hass, pik_cloud):
    """Short phone numbers are rejected without calling the API."""
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PHONE_NUMBER: "123",
            CONF_DEVICE_NAME: "pytest-device",
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"][CONF_PHONE_NUMBER] == "phone_number_invalid"


async def test_invalid_password(
    hass,
    pik_cloud,
    pik_credentials: Credentials,
    allow_negative_auth: None,
):
    """A rejected password is reported on the password field."""
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PHONE_NUMBER: pik_credentials.phone,
            CONF_DEVICE_NAME: "pytest-device",
        },
    )
    assert result["step_id"] == "password_input"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PASSWORD: "wrong-" + secrets.token_hex(8)},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "password_input"
    assert result["errors"][CONF_PASSWORD] == "password_invalid"


async def test_config_flow_with_existing_token(
    hass, pik_cloud, pik_credentials: Credentials, pik_token: str
):
    """Providing a valid token skips the password step."""
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PHONE_NUMBER: pik_credentials.phone,
            CONF_TOKEN: pik_token,
            CONF_DEVICE_NAME: "pytest-device",
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TOKEN] == pik_token


async def test_config_flow_with_invalid_token(
    hass,
    pik_cloud,
    pik_credentials: Credentials,
    allow_negative_auth: None,
):
    """An expired/invalid token is reported on the user form."""
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PHONE_NUMBER: pik_credentials.phone,
            CONF_TOKEN: "invalid-" + secrets.token_hex(8),
            CONF_DEVICE_NAME: "pytest-device",
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"]
    assert "base" in result["errors"]


async def test_server_error_payload_is_not_logged(
    hass,
    pik_cloud,
    pik_credentials: Credentials,
    pik_token: str,
    caplog,
):
    """Config-flow logging keeps the error code but not the response payload."""
    caplog.set_level(logging.ERROR)
    payload_sentinel = "config-flow-error-payload-sentinel-5b2c"
    pik_cloud.dashboard_error = {
        "code": "server_error",
        "message": payload_sentinel,
    }

    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_PHONE_NUMBER: pik_credentials.phone,
            CONF_TOKEN: pik_token,
            CONF_DEVICE_NAME: "pytest-device",
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"]["base"] == "server_error"
    assert payload_sentinel not in caplog.text
    assert "server_error" in caplog.text


async def test_options_flow_form_has_no_credentials(
    hass, pik_cloud, mock_config_entry
):
    """The options form only contains user-facing settings."""
    mock_config_entry.add_to_hass(hass)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(
        mock_config_entry.entry_id
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"

    fields = {field["name"] for field in _serialize_form(result)}
    assert fields == {CONF_DEVICE_NAME, CONF_SCAN_INTERVAL}


async def test_options_flow_updates_entry(
    hass, pik_cloud, pik_credentials: Credentials, mock_config_entry
):
    """The options flow saves a new interval and device name."""
    mock_config_entry.add_to_hass(hass)
    await hass.async_block_till_done()
    original_data = dict(mock_config_entry.data)

    result = await hass.config_entries.options.async_init(
        mock_config_entry.entry_id
    )

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_DEVICE_NAME: "pytest-device-renamed",
            "scan_interval": {"hours": 0, "minutes": 2, "seconds": 0},
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock_config_entry.options == {
        CONF_DEVICE_NAME: "pytest-device-renamed",
        CONF_SCAN_INTERVAL: 120,
    }
    # Connection data is untouched.
    assert mock_config_entry.data == original_data
    assert CONF_PHONE_NUMBER not in mock_config_entry.options


async def test_options_flow_reloads_loaded_entry(
    hass, pik_cloud, mock_config_entry
):
    """Saving options while loaded reloads the entry with the new settings."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(
        mock_config_entry.entry_id
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_DEVICE_NAME: "pytest-device-renamed",
            "scan_interval": {"minutes": 2},
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert mock_config_entry.options[CONF_SCAN_INTERVAL] == 120
    assert mock_config_entry.options[CONF_DEVICE_NAME] == "pytest-device-renamed"
    assert (
        mock_config_entry.runtime_data.coordinator.update_interval.total_seconds()
        == 120
    )


async def test_options_flow_does_not_store_default_interval(
    hass, pik_cloud, mock_config_entry
):
    """A default interval is implicit and must not be stored."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(
        mock_config_entry.entry_id
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_DEVICE_NAME: "pytest-device-renamed",
            "scan_interval": {"hours": 24},
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    assert mock_config_entry.options == {
        CONF_DEVICE_NAME: "pytest-device-renamed"
    }
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert (
        mock_config_entry.runtime_data.coordinator.update_interval.total_seconds()
        == DEFAULT_SCAN_INTERVAL
    )


async def test_options_flow_rejects_too_low_interval(
    hass, pik_cloud, pik_credentials: Credentials, mock_config_entry
):
    """Intervals below the documented minimum are rejected."""
    mock_config_entry.add_to_hass(hass)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(
        mock_config_entry.entry_id
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_DEVICE_NAME: "pytest-device",
            "scan_interval": {"seconds": MIN_SCAN_INTERVAL - 1},
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert result["errors"]["scan_interval"] == "scan_interval_too_low"


async def test_options_flow_rejects_short_device_name(
    hass, pik_cloud, pik_credentials: Credentials, mock_config_entry
):
    """The device name must stay at least three characters long."""
    mock_config_entry.add_to_hass(hass)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(
        mock_config_entry.entry_id
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_DEVICE_NAME: "ab",
            "scan_interval": {"minutes": 5},
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert result["errors"] == {CONF_DEVICE_NAME: "device_name_invalid"}


async def _start_reconfigure_flow(hass, entry):
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reconfigure", "entry_id": entry.entry_id},
    )


async def _start_reauth_flow(hass, entry):
    entry.async_start_reauth(hass)
    await hass.async_block_till_done()
    flows = [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == "reauth"
    ]
    assert len(flows) == 1
    return flows[0]


@pytest.mark.fake_cloud
@pytest.mark.parametrize(
    "path",
    [
        "user_token",
        "user_password",
        "reconfigure_token",
        "reconfigure_password",
        "reauth",
    ],
)
async def test_cancellation_propagates_from_config_flows(
    hass,
    pik_cloud,
    pik_credentials: Credentials,
    mock_config_entry,
    monkeypatch,
    path: str,
):
    """Cancelled API calls are not converted into an unknown flow error."""

    async def _cancel(*args, **kwargs):
        raise asyncio.CancelledError

    if path.endswith("_token"):
        monkeypatch.setattr(PikComfortAPI, "async_update_info", _cancel)
    else:
        monkeypatch.setattr(PikComfortAPI, "async_authenticate", _cancel)

    with pytest.raises(asyncio.CancelledError):
        if path == "user_token":
            result = await _start_user_flow(hass)
            await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {
                    CONF_PHONE_NUMBER: pik_credentials.phone,
                    CONF_TOKEN: "cancelled-token",
                    CONF_DEVICE_NAME: "pytest-device",
                },
            )
        elif path == "user_password":
            result = await _start_user_flow(hass)
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {
                    CONF_PHONE_NUMBER: pik_credentials.phone,
                    CONF_DEVICE_NAME: "pytest-device",
                },
            )
            assert result["step_id"] == "password_input"
            await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {CONF_PASSWORD: "cancelled-password"},
            )
        else:
            mock_config_entry.add_to_hass(hass)
            await hass.async_block_till_done()

            if path == "reauth":
                result = await _start_reauth_flow(hass, mock_config_entry)
                await hass.config_entries.flow.async_configure(
                    result["flow_id"],
                    {CONF_PASSWORD: "cancelled-password"},
                )
            else:
                result = await _start_reconfigure_flow(hass, mock_config_entry)
                if path == "reconfigure_password":
                    result = await hass.config_entries.flow.async_configure(
                        result["flow_id"], {CONF_REQUEST_NEW_TOKEN: True}
                    )
                    assert result["step_id"] == "reconfigure_password"
                    await hass.config_entries.flow.async_configure(
                        result["flow_id"],
                        {CONF_PASSWORD: "cancelled-password"},
                    )
                else:
                    await hass.config_entries.flow.async_configure(
                        result["flow_id"],
                        {CONF_TOKEN: "cancelled-token"},
                    )
