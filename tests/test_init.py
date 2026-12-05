"""Startup, unload and migration tests."""

from __future__ import annotations

import secrets

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_SCAN_INTERVAL, CONF_TOKEN, CONF_USERNAME
from homeassistant.helpers import entity_registry as er

from custom_components.pik_comfort import async_migrate_entry, UUID_VALIDATOR
from custom_components.pik_comfort.sensor import PikComfortLastPaymentSensor
from custom_components.pik_comfort.const import (
    CONF_BASE_URL,
    CONF_DEVICE_NAME,
    CONF_PHONE_NUMBER,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

from .conftest import Credentials


def test_package_public_names_resolve():
    """Every exported package name exists and username masking is unchanged."""
    import custom_components.pik_comfort as package

    for name in package.__all__:
        assert hasattr(package, name), name

    assert package.mask_username("79990000000") == "***000"
    assert package.mask_username("ab") == "***ab"


EXPECTED_FAKE_ENTITIES = {
    "79990000000__last_payment__account__account-0001",
    "79990000000__last_receipt__account__account-0001",
    "79990000000__ticket__ticket__ticket-0001",
    "79990000000__meter_tariff__meter-0001__1",
    "79990000000__meter__meter__meter-0001",
}


async def _setup_entry(hass, entry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_setup_succeeds(hass, pik_cloud, mock_config_entry):
    """A valid config entry loads and registers the integration data."""
    await _setup_entry(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert mock_config_entry.runtime_data.api_object.info is not None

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

    assert states["79990000000__last_payment__account__account-0001"].state == "accepted"
    assert states["79990000000__last_receipt__account__account-0001"].state == "600.0"
    assert states["79990000000__ticket__ticket__ticket-0001"].state == "received"
    assert states["79990000000__meter_tariff__meter-0001__1"].state == "123.45"
    assert states["79990000000__meter__meter__meter-0001"].state == "on"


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
        version=8,
        unique_id=other_phone,
        data={
            CONF_PHONE_NUMBER: other_phone,
            CONF_TOKEN: pik_cloud.token_for_phone(other_phone),
        },
        options={CONF_DEVICE_NAME: "pytest-device-2"},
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
    assert len({device.id for device in devices}) == 4
    assert {device.name for device in devices} == {
        "Лицевой счёт 000000001",
        f"Лицевой счёт {other_phone}",
        "Квартира 1",
    }
    assert {tuple(device.identifiers) for device in devices} == {
        ((DOMAIN, f"{mock_config_entry.data[CONF_PHONE_NUMBER]}|account-0001"),),
        ((DOMAIN, f"{other_phone}|account-0001-{other_phone}"),),
        (
            (
                DOMAIN,
                f"{mock_config_entry.data[CONF_PHONE_NUMBER]}"
                "|account-0001|premise",
            ),
        ),
        (
            (
                DOMAIN,
                f"{other_phone}|account-0001-{other_phone}|premise",
            ),
        ),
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


def _copy_meter(meter: dict, **changes) -> dict:
    """Return a meter fixture copy with the given fields replaced."""
    result = dict(meter)
    result.update(changes)
    return result


@pytest.mark.fake_cloud
async def test_meters_are_split_into_premise_and_building_devices(
    hass, pik_cloud, mock_config_entry
):
    """Meter type decides between the premise and the building device."""
    from homeassistant.helpers import device_registry as dr

    from tests.fake_cloud import FakePikCloud

    base_meter = pik_cloud.account_data["meters"][0]
    pik_cloud.account_data["meters"].extend(
        [
            _copy_meter(
                base_meter,
                _uid="meter-0002",
                factory_number="00000002",
                resource_type=3,
                meter_type=2,
                is_individual=False,
                is_auto=True,
                has_user_readings=False,
                unit_name="кВт⋅ч",
                tariffs=[{"type": 1, "value": 10.0, "previous_value": 5.0}],
            ),
            _copy_meter(
                base_meter,
                _uid="meter-0003",
                factory_number="00000003",
                meter_type=3,
                is_individual=False,
                tariffs=[{"type": 1, "value": 7.0, "previous_value": 5.0}],
            ),
        ]
    )

    await _setup_entry(hass, mock_config_entry)

    device_registry = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(
        device_registry, mock_config_entry.entry_id
    )
    by_identifier = {
        next(iter(device.identifiers))[1]: device for device in devices
    }

    account_id = f"{FakePikCloud.PHONE}|account-0001"
    premise_id = f"{account_id}|premise"
    building_id = f"{account_id}|building"
    account_device = by_identifier[account_id]
    premise_device = by_identifier[premise_id]
    building_device = by_identifier[building_id]

    assert account_device.name == "Лицевой счёт 000000001"
    assert premise_device.name == "Квартира 1"
    assert building_device.name == "Дом"
    assert premise_device.model == "Premise"
    assert building_device.model == "Building"
    assert premise_device.area_id == account_device.area_id
    assert premise_device.area_id != building_device.area_id
    assert premise_device.via_device_id == account_device.id
    assert building_device.via_device_id == account_device.id

    entity_registry = er.async_get(hass)

    def device_for(domain: str, unique_id: str) -> str | None:
        entity_id = entity_registry.async_get_entity_id(
            domain, DOMAIN, unique_id
        )
        assert entity_id is not None
        return entity_registry.async_get(entity_id).device_id

    prefix = FakePikCloud.PHONE
    # Type 1 and type 3 belong to the premise, type 2 to the building.
    for meter_id in ("meter-0001", "meter-0003"):
        assert (
            device_for("sensor", f"{prefix}__meter_tariff__{meter_id}__1")
            == premise_device.id
        )
        assert (
            device_for(
                "binary_sensor", f"{prefix}__meter__meter__{meter_id}"
            )
            == premise_device.id
        )
    assert (
        device_for("sensor", f"{prefix}__meter_tariff__meter-0002__1")
        == building_device.id
    )
    assert (
        device_for("binary_sensor", f"{prefix}__meter__meter__meter-0002")
        == building_device.id
    )

    states = {
        unique_id: hass.states.get(
            entity_registry.async_get_entity_id(
                "sensor" if "tariff" in unique_id else "binary_sensor",
                DOMAIN,
                unique_id,
            )
        )
        for unique_id in (
            f"{prefix}__meter_tariff__meter-0002__1",
            f"{prefix}__meter_tariff__meter-0003__1",
            f"{prefix}__meter__meter__meter-0002",
            f"{prefix}__meter__meter__meter-0003",
        )
    }
    assert states[f"{prefix}__meter_tariff__meter-0002__1"].attributes[
        "meter_type"
    ] == 2
    assert states[f"{prefix}__meter_tariff__meter-0003__1"].attributes[
        "meter_type"
    ] == 3
    assert states[f"{prefix}__meter__meter__meter-0002"].attributes[
        "meter_type"
    ] == 2
    assert states[f"{prefix}__meter__meter__meter-0003"].attributes[
        "meter_type"
    ] == 3
    assert (
        states[f"{prefix}__meter__meter__meter-0003"].attributes[
            "is_individual"
        ]
        is False
    )
    for state in states.values():
        assert "meter_group" not in state.attributes


@pytest.mark.fake_cloud
async def test_meter_type_change_moves_existing_entities(
    hass, pik_cloud, mock_config_entry
):
    """Existing meter entities follow installation type changes in the cloud."""
    from homeassistant.helpers import device_registry as dr

    await _setup_entry(hass, mock_config_entry)

    entity_registry = er.async_get(hass)
    phone_number = mock_config_entry.data[CONF_PHONE_NUMBER]
    entity_keys = (
        ("sensor", f"{phone_number}__meter_tariff__meter-0001__1"),
        ("binary_sensor", f"{phone_number}__meter__meter__meter-0001"),
    )

    def entity_entry(domain: str, unique_id: str):
        entity_id = entity_registry.async_get_entity_id(
            domain, DOMAIN, unique_id
        )
        assert entity_id is not None
        entry = entity_registry.async_get(entity_id)
        assert entry is not None
        return entry

    original_entries = {
        unique_id: entity_entry(domain, unique_id)
        for domain, unique_id in entity_keys
    }
    premise_device_id = next(iter(original_entries.values())).device_id
    assert premise_device_id is not None
    assert {
        entry.device_id for entry in original_entries.values()
    } == {premise_device_id}

    pik_cloud.account_data["meters"][0].update(
        {"meter_type": 2, "is_individual": False}
    )
    await mock_config_entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    device_registry = dr.async_get(hass)
    building_device = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{phone_number}|account-0001|building"),
        mock_config_entry.entry_id,
    )
    assert building_device is not None
    for domain, unique_id in entity_keys:
        moved_entry = entity_entry(domain, unique_id)
        assert moved_entry.device_id == building_device.id
        assert moved_entry.entity_id == original_entries[unique_id].entity_id
        assert moved_entry.unique_id == original_entries[unique_id].unique_id

    pik_cloud.account_data["meters"][0].update(
        {"meter_type": 1, "is_individual": True}
    )
    await mock_config_entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    for domain, unique_id in entity_keys:
        assert entity_entry(domain, unique_id).device_id == premise_device_id


@pytest.mark.fake_cloud
async def test_premise_device_uses_user_premise_name(
    hass, pik_cloud, mock_config_entry
):
    """A user-defined premise name wins over the generated one."""
    from homeassistant.helpers import device_registry as dr

    from tests.fake_cloud import FakePikCloud

    pik_cloud.account_data["premise"]["user_premise_name"] = "Моя квартира"

    await _setup_entry(hass, mock_config_entry)

    device_registry = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(
        device_registry, mock_config_entry.entry_id
    )
    premise_device = next(
        device
        for device in devices
        if device.identifiers
        == {(DOMAIN, f"{FakePikCloud.PHONE}|account-0001|premise")}
    )

    assert premise_device.name == "Моя квартира"


@pytest.mark.fake_cloud
async def test_entry_uses_its_own_base_url(
    hass, pik_cloud, entry_data, monkeypatch
):
    """A custom backend address from the entry wins over the global default."""
    from custom_components.pik_comfort.api import PikComfortAPI
    from pytest_homeassistant.common import MockConfigEntry

    base_url = str(pik_cloud.client.make_url("")).rstrip("/")
    data = dict(entry_data)
    data[CONF_BASE_URL] = base_url

    # The global default now points nowhere: only the entry URL can work.
    monkeypatch.setattr(PikComfortAPI, "BASE_PIK_URL", "http://127.0.0.1:1")

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=8,
        unique_id=data[CONF_PHONE_NUMBER],
        data=data,
        options={CONF_DEVICE_NAME: "pytest-device"},
    )
    await _setup_entry(hass, entry)

    api_object = entry.runtime_data.api_object
    assert api_object.base_url == base_url
    assert api_object.info is not None


@pytest.mark.fake_cloud
async def test_entries_can_use_different_backends(
    hass, pik_cloud, entry_data, aiohttp_client
):
    """Two entries can talk to two independent clouds at the same time."""
    from pytest_homeassistant.common import MockConfigEntry

    from tests.fake_cloud import FakePikCloud

    first_url = str(pik_cloud.client.make_url("")).rstrip("/")
    second_cloud = FakePikCloud()
    second_client = await aiohttp_client(second_cloud.create_app())
    second_url = str(second_client.make_url("")).rstrip("/")
    second_phone = "79991112233"

    first_entry = MockConfigEntry(
        domain=DOMAIN,
        version=8,
        unique_id=entry_data[CONF_PHONE_NUMBER],
        data={**entry_data, CONF_BASE_URL: first_url},
        options={CONF_DEVICE_NAME: "pytest-device"},
    )
    second_entry = MockConfigEntry(
        domain=DOMAIN,
        version=8,
        unique_id=second_phone,
        data={
            CONF_PHONE_NUMBER: second_phone,
            CONF_TOKEN: FakePikCloud.token_for_phone(second_phone),
            CONF_BASE_URL: second_url,
        },
        options={CONF_DEVICE_NAME: "pytest-device-2"},
    )

    await _setup_entry(hass, first_entry)
    await _setup_entry(hass, second_entry)

    assert first_entry.runtime_data.api_object.base_url == first_url
    assert second_entry.runtime_data.api_object.base_url == second_url
    assert pik_cloud.requests
    assert second_cloud.requests


async def test_migrate_v6_leaves_effective_default_implicit(hass, monkeypatch):
    """The backend used by default is not pinned during migration."""
    from custom_components.pik_comfort.api import PikComfortAPI
    from pytest_homeassistant.common import MockConfigEntry

    monkeypatch.setattr(PikComfortAPI, "BASE_PIK_URL", "http://fake.local:8765")

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=6,
        data={
            CONF_PHONE_NUMBER: "79990000000",
            CONF_TOKEN: "test-migration-token",
            CONF_DEVICE_NAME: "existing-device",
        },
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry)

    assert entry.version == 8
    assert CONF_BASE_URL not in entry.data
    assert CONF_DEVICE_NAME not in entry.data
    assert entry.options[CONF_DEVICE_NAME] == "existing-device"


@pytest.mark.parametrize(
    ("default_base_url", "stored_base_url"),
    [
        ("http://fake.local:8765", "http://fake.local:8765"),
        ("http://fake.local:8765", "http://fake.local:8765/"),
        ("http://fake.local:8765/", "http://fake.local:8765/"),
    ],
)
async def test_migrate_v6_drops_stored_default_base_url(
    hass, monkeypatch, default_base_url, stored_base_url
):
    """A stored address equal to the effective default is removed."""
    from custom_components.pik_comfort.api import PikComfortAPI
    from pytest_homeassistant.common import MockConfigEntry

    monkeypatch.setattr(PikComfortAPI, "BASE_PIK_URL", default_base_url)

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=6,
        data={
            CONF_PHONE_NUMBER: "79990000000",
            CONF_TOKEN: "test-migration-token",
            CONF_DEVICE_NAME: "existing-device",
            CONF_BASE_URL: stored_base_url,
        },
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry)

    assert CONF_BASE_URL not in entry.data


async def test_migrate_v6_keeps_custom_base_url(hass, monkeypatch):
    """A pinned address that differs from the effective default is kept."""
    from custom_components.pik_comfort.api import PikComfortAPI
    from pytest_homeassistant.common import MockConfigEntry

    monkeypatch.setattr(PikComfortAPI, "BASE_PIK_URL", "http://effective.default:8765")

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=6,
        data={
            CONF_PHONE_NUMBER: "79990000000",
            CONF_TOKEN: "test-migration-token",
            CONF_DEVICE_NAME: "existing-device",
            CONF_BASE_URL: "http://custom.example:8765/",
        },
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry)

    assert entry.data[CONF_BASE_URL] == "http://custom.example:8765"


async def test_migrate_v6_scopes_registry_ids(hass):
    """Registry keys get the phone number; entity ids and history survive."""
    from homeassistant.helpers import (
        device_registry as dr,
        entity_registry as er,
    )
    from pytest_homeassistant.common import MockConfigEntry

    phone_number = "79990000000"
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=6,
        unique_id=phone_number,
        data={
            CONF_PHONE_NUMBER: phone_number,
            CONF_TOKEN: "test-migration-token",
            CONF_DEVICE_NAME: "existing-device",
        },
    )
    entry.add_to_hass(hass)

    entity_registry = er.async_get(hass)
    entity = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "last_payment__account__account-0001",
        config_entry=entry,
        suggested_object_id="payment",
    )
    entity_id = entity.entity_id

    device_registry = dr.async_get(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "account-0001")},
    )
    device_id = device.id

    assert await async_migrate_entry(hass, entry)

    assert (
        entity_registry.async_get(entity_id).unique_id
        == f"{phone_number}__last_payment__account__account-0001"
    )
    assert device_registry.async_get(device_id).identifiers == {
        (DOMAIN, f"{phone_number}|account-0001")
    }

    # Running the same migration again must not add the prefix twice.
    hass.config_entries.async_update_entry(entry, version=6)
    assert await async_migrate_entry(hass, entry)
    assert (
        entity_registry.async_get(entity_id).unique_id
        == f"{phone_number}__last_payment__account__account-0001"
    )
    assert device_registry.async_get(device_id).identifiers == {
        (DOMAIN, f"{phone_number}|account-0001")
    }


@pytest.mark.fake_cloud
async def test_stale_devices_can_be_removed(hass, pik_cloud, mock_config_entry):
    """Devices the cloud no longer returns can be deleted, current ones cannot."""
    from homeassistant.helpers import device_registry as dr

    from custom_components.pik_comfort import async_remove_config_entry_device

    await _setup_entry(hass, mock_config_entry)

    registry = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(
        registry, mock_config_entry.entry_id
    )
    account_device = next(
        device for device in devices if device.model == "Account"
    )
    premise_device = next(
        device for device in devices if device.model == "Premise"
    )
    stale_device = registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, "account-9999")},
    )
    phone_number = mock_config_entry.data[CONF_PHONE_NUMBER]
    legacy_group_device = registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={
            (DOMAIN, f"{phone_number}|account-0001|meters|individual")
        },
    )
    empty_building_device = registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, f"{phone_number}|account-0001|building")},
    )

    assert not await async_remove_config_entry_device(
        hass, mock_config_entry, account_device
    )
    assert not await async_remove_config_entry_device(
        hass, mock_config_entry, premise_device
    )
    assert await async_remove_config_entry_device(
        hass, mock_config_entry, stale_device
    )
    assert await async_remove_config_entry_device(
        hass, mock_config_entry, legacy_group_device
    )
    assert await async_remove_config_entry_device(
        hass, mock_config_entry, empty_building_device
    )


@pytest.mark.fake_cloud
async def test_building_device_can_be_removed_after_its_meter_disappears(
    hass, pik_cloud, mock_config_entry
):
    """A child device is active only while its meter category is present."""
    from homeassistant.helpers import device_registry as dr

    from custom_components.pik_comfort import async_remove_config_entry_device

    pik_cloud.account_data["meters"].append(
        _copy_meter(
            pik_cloud.account_data["meters"][0],
            _uid="meter-0002",
            factory_number="00000002",
            meter_type=2,
            is_individual=False,
        )
    )
    await _setup_entry(hass, mock_config_entry)

    phone_number = mock_config_entry.data[CONF_PHONE_NUMBER]
    registry = dr.async_get(hass)

    def device_by_role(role: str):
        device = registry.async_get_device_by_identifier(
            (DOMAIN, f"{phone_number}|account-0001|{role}"),
            mock_config_entry.entry_id,
        )
        assert device is not None
        return device

    building_device = device_by_role("building")
    premise_device = device_by_role("premise")
    assert not await async_remove_config_entry_device(
        hass, mock_config_entry, building_device
    )

    pik_cloud.account_data["meters"] = [
        meter
        for meter in pik_cloud.account_data["meters"]
        if meter["_uid"] != "meter-0002"
    ]
    await mock_config_entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert await async_remove_config_entry_device(
        hass, mock_config_entry, building_device
    )
    assert not await async_remove_config_entry_device(
        hass, mock_config_entry, premise_device
    )


@pytest.mark.fake_cloud
async def test_incomplete_meter_response_keeps_building_device_protected(
    hass, pik_cloud, mock_config_entry
):
    """A malformed item cannot make an existing building device stale."""
    from homeassistant.helpers import device_registry as dr

    from custom_components.pik_comfort import async_remove_config_entry_device

    pik_cloud.account_data["meters"].append(
        _copy_meter(
            pik_cloud.account_data["meters"][0],
            _uid="meter-0002",
            factory_number="00000002",
            meter_type=2,
            is_individual=False,
        )
    )
    await _setup_entry(hass, mock_config_entry)

    pik_cloud.account_data["meters"] = [
        pik_cloud.account_data["meters"][0],
        {"_uid": "malformed-meter"},
    ]
    await mock_config_entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    account = mock_config_entry.runtime_data.api_object.info.accounts[0]
    assert {meter.id for meter in account.meters} == {
        "meter-0001",
        "meter-0002",
    }
    phone_number = mock_config_entry.data[CONF_PHONE_NUMBER]
    building_device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, f"{phone_number}|account-0001|building"),
        mock_config_entry.entry_id,
    )
    assert building_device is not None
    assert not await async_remove_config_entry_device(
        hass, mock_config_entry, building_device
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
    assert not hasattr(mock_config_entry, "runtime_data")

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


async def test_entity_removal_is_idempotent(hass, pik_cloud, mock_config_entry):
    """Removing an entity twice does not raise during teardown."""
    await _setup_entry(hass, mock_config_entry)
    runtime = mock_config_entry.runtime_data
    entity = runtime.entities[PikComfortLastPaymentSensor][0]

    await entity.async_remove()
    assert entity not in runtime.entities[PikComfortLastPaymentSensor]

    await entity.async_remove()


@pytest.mark.parametrize("suffix", ["-extra", "\n"])
def test_uuid_validator_rejects_trailing_characters(suffix: str) -> None:
    """The validator matches the whole string, not just its prefix."""
    value = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

    assert UUID_VALIDATOR(value.upper()) == value

    with pytest.raises(vol.Invalid):
        UUID_VALIDATOR(value + suffix)


async def test_services_are_registered(hass, pik_cloud, mock_config_entry):
    """The integration registers its account-level services."""
    await _setup_entry(hass, mock_config_entry)

    assert hass.services.has_service(DOMAIN, "create_ticket")
    assert hass.services.has_service(DOMAIN, "search_ticket_classifiers")
    if pik_cloud is not None:
        assert hass.services.has_service(DOMAIN, "push_readings")


@pytest.mark.fake_cloud
async def test_search_ticket_classifiers_uses_loaded_entry(
    hass, pik_cloud, mock_config_entry
):
    """The service resolves the API object through the loaded entry runtime."""
    await _setup_entry(hass, mock_config_entry)

    events = []
    hass.bus.async_listen(f"{DOMAIN}_search_ticket_classifiers", events.append)

    await hass.services.async_call(
        DOMAIN,
        "search_ticket_classifiers",
        {"query": "test", "notification": True},
        blocking=True,
    )
    await hass.async_block_till_done()

    assert len(events) == 1
    event_data = events[0].data
    assert event_data["config_entry_id"] == mock_config_entry.entry_id
    assert event_data["count"] == 1
    assert event_data["results"] == {"classifier-0001": "Test classifier"}
    assert (
        f"{DOMAIN}_search_ticket_classifiers"
        in hass.data["persistent_notification"]
    )


@pytest.mark.parametrize("version", [1, 2, 3, 4, 5, 6, 7])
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

    assert entry.version == 8
    assert entry.unique_id == phone_number
    assert entry.data[CONF_PHONE_NUMBER] == phone_number
    assert entry.data[CONF_TOKEN] == token
    assert CONF_DEVICE_NAME not in entry.data
    assert entry.options[CONF_DEVICE_NAME]
    if version >= 3:
        assert entry.options[CONF_DEVICE_NAME] == "existing-device"
    assert CONF_SCAN_INTERVAL not in entry.data
    assert CONF_BASE_URL not in entry.data
    assert CONF_USERNAME not in entry.data
    # The default interval is implicit and must not be stored.
    assert CONF_SCAN_INTERVAL not in entry.options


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

    assert entry.version == 8
    assert entry.unique_id == "79990000000"
    assert CONF_SCAN_INTERVAL not in entry.data
    assert CONF_DEVICE_NAME not in entry.data
    assert entry.options == {
        CONF_DEVICE_NAME: "existing-device",
        CONF_SCAN_INTERVAL: 120,
    }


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

    assert entry.version == 8
    assert entry.unique_id == "79990000000"
    assert entry.data == {
        CONF_PHONE_NUMBER: "79990000000",
        CONF_TOKEN: "options-token",
    }
    assert entry.options == {
        CONF_DEVICE_NAME: "options-device",
        CONF_SCAN_INTERVAL: 300,
    }
