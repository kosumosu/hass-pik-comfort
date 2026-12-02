"""Re-authorization flow tests."""

from __future__ import annotations

import probatio
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_TOKEN
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import config_validation as cv

from custom_components.pik_comfort.config_flow import CONF_TOKEN_TTL
from custom_components.pik_comfort.const import (
    CONF_DEVICE_NAME,
    CONF_PHONE_NUMBER,
    DOMAIN,
)

from .conftest import Credentials
from .fake_cloud import FakePikCloud

pytestmark = pytest.mark.fake_cloud


async def _start_reauth(hass, entry):
    """Start the standard reauth flow and return its progress entry."""
    entry.async_start_reauth(hass)
    await hass.async_block_till_done()

    flows = [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == "reauth"
    ]
    assert len(flows) == 1
    return flows[0]


async def test_reauth_form_is_json_serializable(
    hass, pik_cloud, mock_config_entry
):
    """The reauth form can be rendered by the frontend."""
    mock_config_entry.add_to_hass(hass)
    await hass.async_block_till_done()

    flow = await _start_reauth(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {})

    assert result["type"] is FlowResultType.FORM
    fields = probatio.to_field_list(
        result["data_schema"], custom_serializer=cv.custom_serializer
    )
    assert {field["name"] for field in fields} == {
        CONF_PASSWORD,
        CONF_TOKEN,
        CONF_TOKEN_TTL,
    }


async def test_reauth_with_password(
    hass, pik_cloud, pik_credentials: Credentials, mock_config_entry
):
    """A password is exchanged for a token and the entry is reloaded."""
    mock_config_entry.add_to_hass(hass)
    await hass.async_block_till_done()

    flow = await _start_reauth(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {CONF_PASSWORD: pik_credentials.password},
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert mock_config_entry.data[CONF_TOKEN] == FakePikCloud.TOKEN
    assert CONF_PASSWORD not in mock_config_entry.data
    assert CONF_PASSWORD not in mock_config_entry.options


async def test_reauth_with_password_and_explicit_ttl(
    hass, pik_cloud, pik_credentials: Credentials, mock_config_entry
):
    """Reauth can request a token with a custom lifetime."""
    mock_config_entry.add_to_hass(hass)
    await hass.async_block_till_done()

    flow = await _start_reauth(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {CONF_PASSWORD: pik_credentials.password, CONF_TOKEN_TTL: 7200},
    )

    assert result["type"] is FlowResultType.ABORT
    assert pik_cloud.token_auth_requests[-1]["ttl"] == "7200"


async def test_reauth_uses_default_ttl_when_not_set(
    hass, pik_cloud, pik_credentials: Credentials, mock_config_entry
):
    """An empty lifetime keeps the year-long default."""
    mock_config_entry.add_to_hass(hass)
    await hass.async_block_till_done()

    flow = await _start_reauth(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {CONF_PASSWORD: pik_credentials.password},
    )

    assert result["type"] is FlowResultType.ABORT
    assert pik_cloud.token_auth_requests[-1]["ttl"] == "31536000"


async def test_reauth_with_token(
    hass, pik_cloud, pik_credentials: Credentials, mock_config_entry
):
    """A provided token is validated and stored."""
    mock_config_entry.add_to_hass(hass)
    await hass.async_block_till_done()

    flow = await _start_reauth(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {CONF_TOKEN: pik_credentials.token},
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert mock_config_entry.data[CONF_TOKEN] == pik_credentials.token


@pytest.mark.parametrize(
    "user_input",
    [
        {},
        {
            CONF_PASSWORD: FakePikCloud.PASSWORD,
            CONF_TOKEN: FakePikCloud.TOKEN,
        },
    ],
)
async def test_reauth_requires_exactly_one_credential(
    hass, pik_cloud, mock_config_entry, user_input
):
    """The form accepts either a password or a token, never both or neither."""
    mock_config_entry.add_to_hass(hass)
    await hass.async_block_till_done()

    flow = await _start_reauth(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], user_input
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "password_or_token_required"}


async def test_reauth_reports_invalid_password(
    hass, pik_cloud, mock_config_entry, allow_negative_auth: None
):
    """A wrong password is reported on the password field."""
    mock_config_entry.add_to_hass(hass)
    await hass.async_block_till_done()

    flow = await _start_reauth(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {CONF_PASSWORD: "definitely-not-the-password"},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_PASSWORD: "password_invalid"}


async def test_reauth_reports_invalid_token(
    hass, pik_cloud, mock_config_entry, allow_negative_auth: None
):
    """A wrong token is reported on the token field."""
    mock_config_entry.add_to_hass(hass)
    await hass.async_block_till_done()

    flow = await _start_reauth(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {CONF_TOKEN: "definitely-not-the-token"},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_TOKEN: "auth_token_invalid"}


async def test_reauth_keeps_entry_identity(
    hass, pik_cloud, pik_credentials: Credentials, mock_config_entry
):
    """Reauth only replaces the token; phone, device and options are kept."""
    mock_config_entry.add_to_hass(hass)
    await hass.async_block_till_done()

    original_data = dict(mock_config_entry.data)
    original_options = dict(mock_config_entry.options)
    original_unique_id = mock_config_entry.unique_id

    flow = await _start_reauth(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {CONF_PASSWORD: pik_credentials.password},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"

    assert mock_config_entry.data[CONF_PHONE_NUMBER] == original_data[CONF_PHONE_NUMBER]
    assert CONF_DEVICE_NAME not in mock_config_entry.data
    assert (
        mock_config_entry.options[CONF_DEVICE_NAME]
        == original_options[CONF_DEVICE_NAME]
    )
    assert mock_config_entry.options == original_options
    assert mock_config_entry.unique_id == original_unique_id
    assert mock_config_entry.title == "PIK Comfort test"
