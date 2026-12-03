"""Reconfigure flow tests."""

from __future__ import annotations

import secrets

import probatio
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_TOKEN
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import config_validation as cv

from custom_components.pik_comfort.api import PikComfortAPI
from custom_components.pik_comfort.config_flow import (
    CONF_REQUEST_NEW_TOKEN,
    CONF_TOKEN_TTL,
    PikComfortConfigFlow,
)
from custom_components.pik_comfort.const import (
    CONF_BASE_URL,
    CONF_DEVICE_NAME,
    DEFAULT_BASE_URL,
    DOMAIN,
)

from .conftest import Credentials
from .fake_cloud import FakePikCloud


def _serialize_form(result):
    """Serialize a form the same way Home Assistant does for the frontend."""
    return probatio.to_field_list(
        result["data_schema"], custom_serializer=cv.custom_serializer
    )


async def _start_reconfigure(hass, entry):
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reconfigure", "entry_id": entry.entry_id},
    )


async def _setup_entry(hass, entry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_reconfigure_form_shows_current_token(
    hass, pik_cloud, mock_config_entry
):
    """Reconfigure exposes the connection data and the password re-auth option."""
    await _setup_entry(hass, mock_config_entry)

    result = await _start_reconfigure(hass, mock_config_entry)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {}
    assert (
        result["description_placeholders"]["default_base_url"]
        == PikComfortAPI.BASE_PIK_URL
    )

    fields = {field["name"]: field for field in _serialize_form(result)}
    assert set(fields) == {CONF_TOKEN, CONF_BASE_URL, CONF_REQUEST_NEW_TOKEN}
    assert fields[CONF_TOKEN]["default"] == mock_config_entry.data[CONF_TOKEN]
    assert fields[CONF_TOKEN]["type"] == "string"

    markers = {
        marker.schema: marker for marker in result["data_schema"].schema
    }
    assert markers[CONF_BASE_URL].description["suggested_value"] == ""


async def test_reconfigure_with_same_token_keeps_entry(
    hass, pik_cloud, mock_config_entry
):
    """Re-submitting the current token is a no-op."""
    await _setup_entry(hass, mock_config_entry)
    original_data = dict(mock_config_entry.data)
    original_options = dict(mock_config_entry.options)

    result = await _start_reconfigure(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_TOKEN: mock_config_entry.data[CONF_TOKEN]},
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert mock_config_entry.data == original_data
    assert mock_config_entry.options == original_options
    assert mock_config_entry.state is ConfigEntryState.LOADED


@pytest.mark.fake_cloud
async def test_reconfigure_reports_invalid_token(
    hass,
    pik_cloud,
    mock_config_entry,
    allow_negative_auth: None,
):
    """A rejected token is reported without changing the entry."""
    await _setup_entry(hass, mock_config_entry)
    original_token = mock_config_entry.data[CONF_TOKEN]

    result = await _start_reconfigure(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_TOKEN: "invalid-" + secrets.token_hex(8)},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {CONF_TOKEN: "auth_token_invalid"}
    assert mock_config_entry.data[CONF_TOKEN] == original_token


async def test_reconfigure_can_request_new_token(
    hass, pik_cloud, pik_credentials: Credentials, mock_config_entry
):
    """The checkbox routes to the password step instead of using the token."""
    await _setup_entry(hass, mock_config_entry)

    result = await _start_reconfigure(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_TOKEN: mock_config_entry.data[CONF_TOKEN],
            CONF_REQUEST_NEW_TOKEN: True,
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure_password"
    fields = {field["name"] for field in _serialize_form(result)}
    assert fields == {CONF_PASSWORD, CONF_TOKEN_TTL}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PASSWORD: pik_credentials.password},
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert mock_config_entry.data[CONF_TOKEN] == FakePikCloud.TOKEN
    assert CONF_PASSWORD not in mock_config_entry.data
    assert CONF_PASSWORD not in mock_config_entry.options
    # The device name and other settings are untouched.
    assert mock_config_entry.options[CONF_DEVICE_NAME] == pik_credentials.device_name


async def test_reconfigure_password_with_explicit_ttl(
    hass, pik_cloud, pik_credentials: Credentials, mock_config_entry
):
    """Requesting a token by password can set its lifetime."""
    await _setup_entry(hass, mock_config_entry)

    result = await _start_reconfigure(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_REQUEST_NEW_TOKEN: True},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PASSWORD: pik_credentials.password, CONF_TOKEN_TTL: 7200},
    )

    assert result["type"] is FlowResultType.ABORT
    assert pik_cloud.token_auth_requests[-1]["ttl"] == "7200"


async def test_reconfigure_password_uses_default_ttl(
    hass, pik_cloud, pik_credentials: Credentials, mock_config_entry
):
    """An empty lifetime keeps the year-long default."""
    await _setup_entry(hass, mock_config_entry)

    result = await _start_reconfigure(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_REQUEST_NEW_TOKEN: True},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PASSWORD: pik_credentials.password, CONF_TOKEN_TTL: ""},
    )

    assert result["type"] is FlowResultType.ABORT
    assert pik_cloud.token_auth_requests[-1]["ttl"] == "31536000"


async def test_reconfigure_reports_invalid_password(
    hass, pik_cloud, mock_config_entry, allow_negative_auth: None
):
    """A wrong password is reported on the password field."""
    await _setup_entry(hass, mock_config_entry)

    result = await _start_reconfigure(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_REQUEST_NEW_TOKEN: True},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PASSWORD: "definitely-not-the-password"},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure_password"
    assert result["errors"] == {CONF_PASSWORD: "password_invalid"}


@pytest.mark.fake_cloud
async def test_reconfigure_keeps_base_url(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """Reconfigure keeps the pinned backend address when it is unchanged."""
    base_url = str(pik_cloud.client.make_url("")).rstrip("/")
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry,
        data={**mock_config_entry.data, CONF_BASE_URL: base_url},
    )
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    # The fake cloud is a custom backend relative to the effective default.
    monkeypatch.setattr(PikComfortAPI, "BASE_PIK_URL", "http://default.invalid")

    result = await _start_reconfigure(hass, mock_config_entry)
    markers = {
        marker.schema: marker for marker in result["data_schema"].schema
    }
    assert (
        markers[CONF_BASE_URL].description["suggested_value"] == base_url
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_TOKEN: mock_config_entry.data[CONF_TOKEN],
            CONF_BASE_URL: base_url,
        },
    )

    assert result["type"] is FlowResultType.ABORT
    assert mock_config_entry.data[CONF_BASE_URL] == base_url


@pytest.mark.fake_cloud
async def test_reconfigure_default_with_trailing_slash_is_not_pinned(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """The normalized default is not pinned when the default has a slash."""
    base_url = str(pik_cloud.client.make_url("")).rstrip("/")

    await _setup_entry(hass, mock_config_entry)
    monkeypatch.setattr(PikComfortAPI, "BASE_PIK_URL", base_url + "/")
    original_data = dict(mock_config_entry.data)

    result = await _start_reconfigure(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_TOKEN: mock_config_entry.data[CONF_TOKEN],
            CONF_BASE_URL: base_url,
        },
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert CONF_BASE_URL not in mock_config_entry.data
    assert mock_config_entry.data == original_data
    assert mock_config_entry.state is ConfigEntryState.LOADED


@pytest.mark.fake_cloud
async def test_reconfigure_stores_custom_url_when_default_has_trailing_slash(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """A genuinely custom address is still pinned when the default has a slash."""
    base_url = str(pik_cloud.client.make_url("")).rstrip("/")

    await _setup_entry(hass, mock_config_entry)
    assert CONF_BASE_URL not in mock_config_entry.data
    monkeypatch.setattr(PikComfortAPI, "BASE_PIK_URL", "http://default.invalid/")

    result = await _start_reconfigure(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_TOKEN: mock_config_entry.data[CONF_TOKEN],
            CONF_BASE_URL: base_url + "/",
        },
    )

    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert mock_config_entry.data[CONF_BASE_URL] == base_url


@pytest.mark.fake_cloud
async def test_reconfigure_stores_custom_base_url(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """A new backend address is validated and pinned to the entry."""
    base_url = str(pik_cloud.client.make_url("")).rstrip("/")

    await _setup_entry(hass, mock_config_entry)
    assert CONF_BASE_URL not in mock_config_entry.data
    # The fake cloud is a custom backend relative to the effective default.
    monkeypatch.setattr(PikComfortAPI, "BASE_PIK_URL", "http://default.invalid")

    result = await _start_reconfigure(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_TOKEN: mock_config_entry.data[CONF_TOKEN],
            CONF_BASE_URL: base_url + "/",
        },
    )

    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.LOADED
    # The trailing slash is normalized away.
    assert mock_config_entry.data[CONF_BASE_URL] == base_url


def test_reconfigure_stores_builtin_url_when_default_overridden(
    mock_config_entry, monkeypatch
):
    """The built-in URL is custom when the environment changes the default."""
    monkeypatch.setattr(PikComfortAPI, "BASE_PIK_URL", "http://default.invalid")
    flow = PikComfortConfigFlow()
    flow._base_url = DEFAULT_BASE_URL
    captured = {}

    def _finish(entry, **kwargs):
        captured.update(kwargs)
        return {"type": FlowResultType.ABORT}

    monkeypatch.setattr(flow, "async_update_reload_and_abort", _finish)

    flow._async_reconfigure_finish(mock_config_entry, "new-token")

    assert captured["data"][CONF_BASE_URL] == DEFAULT_BASE_URL


@pytest.mark.fake_cloud
async def test_reconfigure_resets_base_url_to_default(
    hass, pik_cloud, mock_config_entry
):
    """An empty address removes the pinned backend and falls back to default."""
    base_url = str(pik_cloud.client.make_url("")).rstrip("/")
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry,
        data={**mock_config_entry.data, CONF_BASE_URL: base_url},
    )
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    result = await _start_reconfigure(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_TOKEN: mock_config_entry.data[CONF_TOKEN],
            CONF_BASE_URL: "",
        },
    )

    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert CONF_BASE_URL not in mock_config_entry.data

    # Reopening the form must not resurrect the default address: the field
    # shows only a pinned custom address, and an empty field means default.
    result = await _start_reconfigure(hass, mock_config_entry)
    markers = {
        marker.schema: marker for marker in result["data_schema"].schema
    }
    assert markers[CONF_BASE_URL].description["suggested_value"] == ""


@pytest.mark.fake_cloud
async def test_reconfigure_cleared_base_url_stays_empty_after_error(
    hass, pik_cloud, mock_config_entry, allow_negative_auth: None
):
    """Clearing the address is not undone when token validation fails."""
    base_url = str(pik_cloud.client.make_url("")).rstrip("/")
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry,
        data={**mock_config_entry.data, CONF_BASE_URL: base_url},
    )
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    result = await _start_reconfigure(hass, mock_config_entry)
    # The frontend omits an optional text field that the user emptied.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_TOKEN: "invalid-" + secrets.token_hex(8)},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {CONF_TOKEN: "auth_token_invalid"}
    markers = {
        marker.schema: marker for marker in result["data_schema"].schema
    }
    assert markers[CONF_BASE_URL].description["suggested_value"] == ""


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
async def test_reconfigure_rejects_invalid_base_url(
    hass, pik_cloud, mock_config_entry, base_url: str
):
    """Malformed addresses are rejected before touching the network."""
    await _setup_entry(hass, mock_config_entry)
    original_data = dict(mock_config_entry.data)

    result = await _start_reconfigure(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_TOKEN: mock_config_entry.data[CONF_TOKEN],
            CONF_BASE_URL: base_url,
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {CONF_BASE_URL: "base_url_invalid"}
    assert mock_config_entry.data == original_data


@pytest.mark.fake_cloud
async def test_reconfigure_password_uses_new_base_url(
    hass, pik_cloud, pik_credentials: Credentials, mock_config_entry, monkeypatch
):
    """The password is exchanged against the newly entered backend address."""
    base_url = str(pik_cloud.client.make_url("")).rstrip("/")

    await _setup_entry(hass, mock_config_entry)
    # The fake cloud is a custom backend relative to the effective default.
    monkeypatch.setattr(PikComfortAPI, "BASE_PIK_URL", "http://default.invalid")

    result = await _start_reconfigure(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_BASE_URL: base_url, CONF_REQUEST_NEW_TOKEN: True},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PASSWORD: pik_credentials.password},
    )

    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert mock_config_entry.data[CONF_BASE_URL] == base_url
    assert mock_config_entry.data[CONF_TOKEN] == FakePikCloud.TOKEN
