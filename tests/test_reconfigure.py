"""Reconfigure flow tests."""

from __future__ import annotations

import probatio
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import config_validation as cv

from custom_components.pik_comfort.const import CONF_DEVICE_NAME, DOMAIN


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


async def test_reconfigure_form_shows_only_device_name(
    hass, pik_cloud, mock_config_entry
):
    """Reconfigure exposes the cosmetic device name and nothing else."""
    await _setup_entry(hass, mock_config_entry)

    result = await _start_reconfigure(hass, mock_config_entry)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {}

    fields = {field["name"]: field for field in _serialize_form(result)}
    assert set(fields) == {CONF_DEVICE_NAME}
    assert fields[CONF_DEVICE_NAME]["default"] == mock_config_entry.data[CONF_DEVICE_NAME]


async def test_reconfigure_updates_device_name_and_reloads(
    hass, pik_cloud, mock_config_entry
):
    """Saving a new device name updates the entry and reloads it."""
    await _setup_entry(hass, mock_config_entry)
    original_data = dict(mock_config_entry.data)

    result = await _start_reconfigure(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_DEVICE_NAME: "renamed-device"},
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert mock_config_entry.data[CONF_DEVICE_NAME] == "renamed-device"
    # Nothing else is touched.
    original_data[CONF_DEVICE_NAME] = "renamed-device"
    assert mock_config_entry.data == original_data

    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize("device_name", ["ab", "   "])
async def test_reconfigure_rejects_short_device_name(
    hass, pik_cloud, mock_config_entry, device_name: str
):
    """Short or blank names are reported without changing the entry."""
    await _setup_entry(hass, mock_config_entry)
    original = mock_config_entry.data[CONF_DEVICE_NAME]

    result = await _start_reconfigure(hass, mock_config_entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_DEVICE_NAME: device_name},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {CONF_DEVICE_NAME: "device_name_invalid"}
    assert mock_config_entry.data[CONF_DEVICE_NAME] == original
