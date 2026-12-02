"""Scheduling and error handling of the data update coordinator."""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.pik_comfort.const import (
    DATA_COORDINATOR,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

pytestmark = pytest.mark.fake_cloud


async def _setup_entry(hass, entry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _entity_states(hass, entry) -> list[str]:
    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert entities
    return [
        state.state
        for entity in entities
        if (state := hass.states.get(entity.entity_id)) is not None
    ]


async def test_coordinator_uses_scan_interval_option(
    hass, pik_cloud, mock_config_entry
):
    """The coordinator polls at the interval from the entry options."""
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry, options={CONF_SCAN_INTERVAL: 120}
    )
    await _setup_entry(hass, mock_config_entry)

    coordinator = hass.data[DATA_COORDINATOR][mock_config_entry.entry_id]
    assert coordinator.update_interval == timedelta(seconds=120)


async def test_periodic_update_starts_reauth_when_token_expires(
    hass, pik_cloud, mock_config_entry
):
    """An expired token during a scheduled refresh starts the reauth flow."""
    await _setup_entry(hass, mock_config_entry)

    coordinator = hass.data[DATA_COORDINATOR][mock_config_entry.entry_id]
    assert coordinator.last_update_success

    pik_cloud.token_invalidated = True
    async_fire_time_changed(
        hass,
        dt_util.utcnow() + timedelta(seconds=DEFAULT_SCAN_INTERVAL + 1),
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert not coordinator.last_update_success
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert set(_entity_states(hass, mock_config_entry)) == {"unavailable"}

    reauth_flows = [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == "reauth"
    ]
    assert len(reauth_flows) == 1


async def test_periodic_update_recovers_after_temporary_error(
    hass, pik_cloud, mock_config_entry
):
    """A non-auth failure marks entities unavailable but keeps retrying."""
    await _setup_entry(hass, mock_config_entry)

    coordinator = hass.data[DATA_COORDINATOR][mock_config_entry.entry_id]

    pik_cloud.dashboard_error = {"code": "server_error", "message": "boom"}
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert not coordinator.last_update_success
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert set(_entity_states(hass, mock_config_entry)) == {"unavailable"}

    pik_cloud.dashboard_error = None
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    states = _entity_states(hass, mock_config_entry)
    assert "unavailable" not in states
