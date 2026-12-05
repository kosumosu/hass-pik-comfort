"""Snapshot of the integration's public contract.

The refactoring sequence must not change anything a user can observe:
entity ids, entity unique ids, device registry entries and the fields of the
integration services. When one of these expectations fails, the change is
user visible and needs an explicit decision instead of a silent update.

The expectations are written as literals on purpose: they are a contract,
not a mirror of the implementation.
"""

from __future__ import annotations

from typing import Any

import pytest
import voluptuous as vol
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)

from custom_components.pik_comfort.const import DOMAIN

# Fields Home Assistant itself adds to every entity service. They are not part
# of this integration's contract, so they are filtered out of the snapshot.
ENTITY_SERVICE_FIELDS = frozenset(
    {
        "area_id",
        "device_id",
        "entity_id",
        "exclude",
        "floor_id",
        "label_id",
        "metadata",
    }
)

EXPECTED_ENTITIES = {
    "sensor.test_city_test_street_1_kv_1_litsevoi_schet_000000001_last_payment_000000001": (
        "79990000000__last_payment__account__account-0001",
        "pik_comfort",
    ),
    "sensor.test_city_test_street_1_kv_1_litsevoi_schet_000000001_last_receipt_000000001": (
        "79990000000__last_receipt__account__account-0001",
        "pik_comfort",
    ),
    "sensor.test_city_test_street_1_kv_1_litsevoi_schet_000000001_ticket_not_1": (
        "79990000000__ticket__ticket__ticket-0001",
        "pik_comfort",
    ),
    "sensor.test_city_test_street_1_kv_1_kvartira_1_cold_water_00000001": (
        "79990000000__meter_tariff__meter-0001__1",
        "pik_comfort",
    ),
    "binary_sensor.test_city_test_street_1_kv_1_kvartira_1_no_00000001_cold_water": (
        "79990000000__meter__meter__meter-0001",
        "pik_comfort",
    ),
    "sensor.test_city_test_street_1_dom_electricity_00000002_day": (
        "79990000000__meter_tariff__meter-0002__1",
        "pik_comfort",
    ),
    "binary_sensor.test_city_test_street_1_dom_no_00000002_electricity": (
        "79990000000__meter__meter__meter-0002",
        "pik_comfort",
    ),
}

EXPECTED_DEVICES = [
    {
        "name": "Дом",
        "identifiers": [
            ["pik_comfort", "79990000000|account-0001|building"]
        ],
        "manufacturer": "PIK Comfort",
        "model": "Building",
        "area": "Test City, Test Street, 1",
    },
    {
        "name": "Квартира 1",
        "identifiers": [["pik_comfort", "79990000000|account-0001|premise"]],
        "manufacturer": "PIK Comfort",
        "model": "Premise",
        "area": "Test City, Test Street, 1, кв. 1",
    },
    {
        "name": "Лицевой счёт 000000001",
        "identifiers": [["pik_comfort", "79990000000|account-0001"]],
        "manufacturer": "PIK Comfort",
        "model": "Account",
        "area": "Test City, Test Street, 1, кв. 1",
    },
]

EXPECTED_SERVICES = {
    "create_ticket": [
        "account_id",
        "classifier_id",
        "ignore_classifier_check",
        "message",
    ],
    "push_readings": [
        "ignore_readings",
        "incremental",
        "notification",
        "readings",
    ],
    "search_ticket_classifiers": [
        "force_update",
        "max_results",
        "notification",
        "query",
    ],
}


async def _setup_entry(hass, entry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _service_field_names(schema: Any) -> list[str]:
    """Return the field names accepted by a service schema."""
    names: set[str] = set()
    pending: list[Any] = [schema]
    while pending:
        node = pending.pop()
        if isinstance(node, vol.Schema):
            pending.append(node.schema)
        elif isinstance(node, vol.All):
            pending.extend(getattr(node, "validators", ()))
        elif isinstance(node, dict):
            for key, value in node.items():
                names.add(str(getattr(key, "schema", key)))
                pending.append(value)
        elif isinstance(node, (list, tuple)):
            pending.extend(node)
    return sorted(names - ENTITY_SERVICE_FIELDS)


def _snapshot(hass, entry) -> dict[str, Any]:
    """Collect the parts of the integration a user can observe."""
    entity_registry = er.async_get(hass)
    entities = {
        item.entity_id: (item.unique_id, item.platform)
        for item in er.async_entries_for_config_entry(
            entity_registry, entry.entry_id
        )
    }

    device_registry = dr.async_get(hass)
    area_registry = ar.async_get(hass)
    devices = [
        {
            "name": item.name,
            "identifiers": sorted([list(identifier) for identifier in item.identifiers]),
            "manufacturer": item.manufacturer,
            "model": item.model,
            "area": (
                area.name
                if item.area_id
                and (area := area_registry.async_get_area(item.area_id))
                else None
            ),
        }
        for item in dr.async_entries_for_config_entry(
            device_registry, entry.entry_id
        )
    ]

    services = {
        name: _service_field_names(service.schema)
        for name, service in hass.services.async_services_for_domain(
            DOMAIN
        ).items()
        if service.schema is not None
    }

    return {
        "entities": entities,
        "devices": sorted(devices, key=lambda item: str(item["name"])),
        "services": services,
    }


@pytest.mark.fake_cloud
async def test_public_contract(hass, pik_cloud, mock_config_entry):
    """Entity ids, unique ids, devices and service fields stay unchanged."""
    building_meter = dict(pik_cloud.account_data["meters"][0])
    building_meter.update(
        {
            "_uid": "meter-0002",
            "factory_number": "00000002",
            "resource_type": 3,
            "meter_type": 2,
            "is_individual": False,
            "unit_name": "кВт⋅ч",
            "tariffs": [{"type": 1, "value": 10.0}],
        }
    )
    pik_cloud.account_data["meters"].append(building_meter)

    await _setup_entry(hass, mock_config_entry)

    assert _snapshot(hass, mock_config_entry) == {
        "entities": EXPECTED_ENTITIES,
        "devices": EXPECTED_DEVICES,
        "services": EXPECTED_SERVICES,
    }
