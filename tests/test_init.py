"""Startup, unload and migration tests."""

from __future__ import annotations

import secrets

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_SCAN_INTERVAL, CONF_TOKEN, CONF_USERNAME
from homeassistant.helpers import entity_registry as er

from custom_components.pik_comfort import async_migrate_entry
from custom_components.pik_comfort.const import (
    CONF_DEVICE_NAME,
    CONF_PHONE_NUMBER,
    DATA_FINAL_CONFIG,
    DATA_UPDATE_ROUTINES,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

from .conftest import Credentials

EXPECTED_FAKE_ENTITIES = {
    "last_payment__account__account-0001",
    "last_receipt__account__account-0001",
    "ticket__ticket__ticket-0001",
    "meter_tariff__meter-0001__1",
    "meter__meter__meter-0001",
}


async def _setup_entry(hass, entry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_setup_succeeds(hass, pik_cloud, mock_config_entry):
    """A valid config entry loads and registers the integration data."""
    await _setup_entry(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert mock_config_entry.entry_id in hass.data[DOMAIN]
    assert hass.data[DOMAIN][mock_config_entry.entry_id].info is not None

    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(
        registry, mock_config_entry.entry_id
    )
    if pik_cloud is not None:
        assert entities
        assert any(
            request["path"] == "/api/v20/aggregate/dashboard/"
            for request in pik_cloud.requests
        )


@pytest.mark.fake_cloud
async def test_setup_creates_expected_entities(
    hass, pik_cloud, mock_config_entry
):
    """The fake cloud data produces the expected sensors and binary sensors."""
    await _setup_entry(hass, mock_config_entry)

    registry = er.async_get(hass)
    entities = {
        entry.unique_id: entry
        for entry in er.async_entries_for_config_entry(
            registry, mock_config_entry.entry_id
        )
    }

    assert EXPECTED_FAKE_ENTITIES <= entities.keys()

    states = {
        unique_id: hass.states.get(entities[unique_id].entity_id)
        for unique_id in EXPECTED_FAKE_ENTITIES
    }

    assert states["last_payment__account__account-0001"].state == "accepted"
    assert states["last_receipt__account__account-0001"].state == "600.0"
    assert states["ticket__ticket__ticket-0001"].state == "received"
    assert states["meter_tariff__meter-0001__1"].state == "123.45"
    assert states["meter__meter__meter-0001"].state == "on"


async def test_different_phones_get_separate_devices(
    hass, pik_cloud, mock_config_entry
):
    """Accounts from different phones must not be merged into one device."""
    from homeassistant.helpers import device_registry as dr
    from pytest_homeassistant.common import MockConfigEntry

    await _setup_entry(hass, mock_config_entry)

    other_phone = "79991112233"
    other_entry = MockConfigEntry(
        domain=DOMAIN,
        title="+7 (999) 111-22-33",
        version=6,
        unique_id=other_phone,
        data={
            CONF_PHONE_NUMBER: other_phone,
            CONF_TOKEN: pik_cloud.token_for_phone(other_phone),
            CONF_DEVICE_NAME: "pytest-device-2",
        },
    )
    await _setup_entry(hass, other_entry)

    device_registry = dr.async_get(hass)
    devices = [
        device
        for entry in (mock_config_entry, other_entry)
        for device in dr.async_entries_for_config_entry(
            device_registry, entry.entry_id
        )
    ]
    assert len({device.id for device in devices}) == 2
    assert {device.name for device in devices} == {
        "№ 000000001",
        f"№ {other_phone}",
    }
    assert {tuple(device.identifiers) for device in devices} == {
        ((DOMAIN, "account-0001"),),
        ((DOMAIN, f"account-0001-{other_phone}"),),
    }

    registry = er.async_get(hass)
    entities = [
        entity
        for entry in (mock_config_entry, other_entry)
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
    ]
    assert len(entities) == 10
    assert len({entity.unique_id for entity in entities}) == 10
    assert len({entity.entity_id for entity in entities}) == 10


@pytest.mark.fake_cloud
async def test_stale_devices_can_be_removed(hass, pik_cloud, mock_config_entry):
    """Devices the cloud no longer returns can be deleted, current ones cannot."""
    from homeassistant.helpers import device_registry as dr

    from custom_components.pik_comfort import async_remove_config_entry_device

    await _setup_entry(hass, mock_config_entry)

    registry = dr.async_get(hass)
    [current_device] = dr.async_entries_for_config_entry(
        registry, mock_config_entry.entry_id
    )
    stale_device = registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, "account-9999")},
    )

    assert not await async_remove_config_entry_device(
        hass, mock_config_entry, current_device
    )
    assert await async_remove_config_entry_device(
        hass, mock_config_entry, stale_device
    )


async def test_setup_fails_with_invalid_token(
    hass,
    pik_cloud,
    pik_credentials: Credentials,
    allow_negative_auth: None,
):
    """An expired token triggers the standard reauth flow instead of retrying."""
    from pytest_homeassistant.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=4,
        data={
            CONF_PHONE_NUMBER: pik_credentials.phone,
            CONF_TOKEN: "invalid-" + secrets.token_hex(8),
            CONF_DEVICE_NAME: pik_credentials.device_name,
            CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
        },
    )
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    reauth_flows = [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == "reauth"
    ]
    assert len(reauth_flows) == 1


async def test_unload_cleans_up(hass, pik_cloud, mock_config_entry):
    """Unloading removes runtime data and entities."""
    await _setup_entry(hass, mock_config_entry)
    entry_id = mock_config_entry.entry_id

    assert await hass.config_entries.async_unload(entry_id)
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.NOT_LOADED
    assert entry_id not in hass.data[DOMAIN]
    assert entry_id not in hass.data[DATA_UPDATE_ROUTINES]
    assert entry_id not in hass.data[DATA_FINAL_CONFIG]

    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry_id)
    remaining_states = {
        entity.entity_id: (
            state.state if (state := hass.states.get(entity.entity_id)) else None
        )
        for entity in entities
    }
    assert all(
        state in (None, "unavailable") for state in remaining_states.values()
    ), remaining_states


async def test_services_are_registered(hass, pik_cloud, mock_config_entry):
    """The integration registers its account-level services."""
    await _setup_entry(hass, mock_config_entry)

    assert hass.services.has_service(DOMAIN, "create_ticket")
    assert hass.services.has_service(DOMAIN, "search_ticket_classifiers")
    if pik_cloud is not None:
        assert hass.services.has_service(DOMAIN, "push_readings")


@pytest.mark.parametrize("version", [1, 2, 3, 4, 5])
async def test_migrate_entry(hass, version: int):
    """Older config entries are migrated to the current schema."""
    from pytest_homeassistant.common import MockConfigEntry

    phone_number = "79990000000"
    token = "test-migration-token"

    data = {CONF_TOKEN: token}
    if version == 1:
        data[CONF_USERNAME] = phone_number
    else:
        data[CONF_PHONE_NUMBER] = phone_number
    if version >= 3:
        data[CONF_DEVICE_NAME] = "existing-device"
    if version == 4:
        data[CONF_SCAN_INTERVAL] = DEFAULT_SCAN_INTERVAL

    entry = MockConfigEntry(domain=DOMAIN, version=version, data=data)
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 6
    assert entry.unique_id == phone_number
    assert entry.data[CONF_PHONE_NUMBER] == phone_number
    assert entry.data[CONF_TOKEN] == token
    assert entry.data[CONF_DEVICE_NAME]
    if version >= 3:
        assert entry.data[CONF_DEVICE_NAME] == "existing-device"
    assert CONF_SCAN_INTERVAL not in entry.data
    assert CONF_USERNAME not in entry.data
    # The default interval is implicit and must not be stored.
    assert entry.options == {}


async def test_migrate_v4_custom_scan_interval_goes_to_options(hass):
    """A non-default scan interval is moved from data to options."""
    from pytest_homeassistant.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=4,
        data={
            CONF_PHONE_NUMBER: "79990000000",
            CONF_TOKEN: "test-migration-token",
            CONF_DEVICE_NAME: "existing-device",
            CONF_SCAN_INTERVAL: 120,
        },
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 6
    assert entry.unique_id == "79990000000"
    assert CONF_SCAN_INTERVAL not in entry.data
    assert entry.options == {CONF_SCAN_INTERVAL: 120}


async def test_migrate_v4_merges_legacy_options(hass):
    """Fields written by the old options flow are moved to entry data."""
    from pytest_homeassistant.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=4,
        data={
            CONF_PHONE_NUMBER: "79990000000",
            CONF_TOKEN: "data-token",
            CONF_DEVICE_NAME: "data-device",
            CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
        },
        options={
            CONF_TOKEN: "options-token",
            CONF_DEVICE_NAME: "options-device",
            CONF_SCAN_INTERVAL: 300,
            "stale-key": "stale-value",
        },
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 6
    assert entry.unique_id == "79990000000"
    assert entry.data == {
        CONF_PHONE_NUMBER: "79990000000",
        CONF_TOKEN: "options-token",
        CONF_DEVICE_NAME: "options-device",
    }
    assert entry.options == {CONF_SCAN_INTERVAL: 300}
