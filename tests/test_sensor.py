"""Meter tariff sensor behaviour against the fake cloud."""

from __future__ import annotations

import copy

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import translation

from .fake_cloud import FakePikCloud

from custom_components.pik_comfort.api import _identity_failure
from custom_components.pik_comfort.binary_sensor import PikComfortMeterSensor
from custom_components.pik_comfort.const import DOMAIN
from custom_components.pik_comfort.sensor import (
    PikComfortLastPaymentSensor,
    PikComfortLastReceiptSensor,
    PikComfortMeterTariffSensor,
    PikComfortTicketSensor,
)

pytestmark = pytest.mark.fake_cloud

TARIFF_UNIQUE_ID = f"{FakePikCloud.PHONE}__meter_tariff__meter-0001__1"


async def _setup_entry(hass: HomeAssistant, entry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _entity_id_for_unique_id(hass: HomeAssistant, entry, unique_id: str) -> str:
    registry = er.async_get(hass)
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.unique_id == unique_id:
            return item.entity_id
    raise AssertionError(f"{unique_id} is not registered")


def _entity_id(hass: HomeAssistant, entry) -> str:
    return _entity_id_for_unique_id(hass, entry, TARIFF_UNIQUE_ID)


def _owned_issues(hass: HomeAssistant, entry) -> dict[str, object]:
    registry = ir.async_get(hass)
    return {
        issue_id: issue
        for (domain, issue_id), issue in registry.issues.items()
        if domain == DOMAIN and issue.config_entry_id == entry.entry_id
    }


def _registered_unique_ids(hass: HomeAssistant, entry) -> set[str]:
    registry = er.async_get(hass)
    return {
        item.unique_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
    }


def _meter_tariff_unique_id(meter_id: str, tariff_type: int = 1) -> str:
    return (
        f"{FakePikCloud.PHONE}__meter_tariff__{meter_id}__{tariff_type}"
    )


def _meter_binary_unique_id(meter_id: str) -> str:
    return f"{FakePikCloud.PHONE}__meter__meter__{meter_id}"


def _ticket_unique_id(ticket_id: str, ticket_type: str = "ticket") -> str:
    return f"{FakePikCloud.PHONE}__ticket__{ticket_type}__{ticket_id}"


def _add_ticket(
    pik_cloud: FakePikCloud,
    ticket_id: str,
    number: str,
    status: int = 200,
) -> dict:
    ticket = copy.deepcopy(pik_cloud.account_data["tickets"][0])
    ticket.update({"_uid": ticket_id, "number": number, "status": status})
    pik_cloud.account_data["tickets"].append(ticket)
    return ticket


TICKET_READING_ATTRIBUTES = {
    "number",
    "description",
    "created",
    "updated",
    "last_status_changed",
    "is_viewed",
    "is_commentable",
    "is_liked",
    "comments_count",
    "attachments_count",
    "id",
    "type",
    "account_id",
    "account_type",
    "account_number",
}

LAST_PAYMENT_UNIQUE_ID = (
    f"{FakePikCloud.PHONE}__last_payment__account__account-0001"
)

PAYMENT_READING_ATTRIBUTES = {
    "amount",
    "status_id",
    "check_url",
    "bank_id",
    "timestamp",
    "payment_type",
    "source_name",
    "id",
    "type",
    "account_id",
    "account_type",
    "account_number",
}


def _add_payment(
    pik_cloud: FakePikCloud,
    payment_id: str,
    payment_date: str,
    status: int = 2,
) -> dict:
    payment = copy.deepcopy(pik_cloud.account_data["payments"][0])
    payment.update(
        {
            "_uid": payment_id,
            "payment_date": payment_date,
            "status": status,
        }
    )
    pik_cloud.account_data["payments"].append(payment)
    return payment


LAST_RECEIPT_UNIQUE_ID = (
    f"{FakePikCloud.PHONE}__last_receipt__account__account-0001"
)

RECEIPT_READING_ATTRIBUTES = {
    "type",
    "period",
    "charge",
    "corrections",
    "payment",
    "initial",
    "subsidy",
    "total",
    "penalty",
    "paid",
    "debt",
    "account_id",
    "account_type",
    "account_number",
}


def _add_receipt(
    pik_cloud: FakePikCloud,
    period: str,
    **changes,
) -> dict:
    receipt = copy.deepcopy(pik_cloud.account_data["receipts"][0])
    receipt.update(
        {
            "_uid": f"receipt-{period}",
            "period": period,
            **changes,
        }
    )
    pik_cloud.account_data["receipts"].append(receipt)
    return receipt


def _set_tariff(pik_cloud: FakePikCloud, **changes) -> None:
    pik_cloud.account_data["meters"][0]["tariffs"][0].update(changes)


async def _tariff_state(hass, pik_cloud, entry):
    await _setup_entry(hass, entry)
    return hass.states.get(_entity_id(hass, entry))


def test_unidentified_meter_failure_keys_are_account_scoped() -> None:
    """Two accounts cannot collapse their unidentified items into one issue."""
    first = _identity_failure(0, {"_type": "meter"}, "account", "account-0001")
    second = _identity_failure(0, {"_type": "meter"}, "account", "account-0002")

    assert first.label == second.label == "item-0"
    assert first.key != second.key
    assert "account-0001" in first.key
    assert "account-0002" in second.key


async def test_zero_reading_is_available(hass, pik_cloud, mock_config_entry) -> None:
    """A zero reading is a real value, not a missing one."""
    _set_tariff(pik_cloud, value=0.0)

    state = await _tariff_state(hass, pik_cloud, mock_config_entry)

    assert state.state == "0.0"


async def test_known_unit_is_converted(
    hass, pik_cloud, mock_config_entry
) -> None:
    """Heating values are converted from Gcal to GJ."""
    pik_cloud.account_data["meters"][0]["unit_name"] = "Гкал"
    _set_tariff(pik_cloud, value=2.0)

    state = await _tariff_state(hass, pik_cloud, mock_config_entry)

    assert state.state == "8.3736"
    assert state.attributes["unit_of_measurement"] == "GJ"


UNKNOWN_UNIT = "ГДж"


async def test_unknown_unit_hides_readings_and_reports_issue(
    hass, pik_cloud, mock_config_entry
) -> None:
    """An unfamiliar unit makes the meter unreadable until it is understood."""
    second_meter = copy.deepcopy(pik_cloud.account_data["meters"][0])
    second_meter["_uid"] = "meter-0002"
    second_meter["factory_number"] = "00000002"
    second_meter["tariffs"][0]["value"] = 7.0
    pik_cloud.account_data["meters"].append(second_meter)

    await _setup_entry(hass, mock_config_entry)

    coordinator = mock_config_entry.runtime_data.coordinator
    tariff_entity_id = _entity_id(hass, mock_config_entry)
    second_tariff_entity_id = _entity_id_for_unique_id(
        hass,
        mock_config_entry,
        f"{FakePikCloud.PHONE}__meter_tariff__meter-0002__1",
    )
    meter_entity_id = _entity_id_for_unique_id(
        hass,
        mock_config_entry,
        f"{FakePikCloud.PHONE}__meter__meter__meter-0001",
    )
    second_meter_entity_id = _entity_id_for_unique_id(
        hass,
        mock_config_entry,
        f"{FakePikCloud.PHONE}__meter__meter__meter-0002",
    )
    ticket_entity_id = _entity_id_for_unique_id(
        hass,
        mock_config_entry,
        f"{FakePikCloud.PHONE}__ticket__ticket__ticket-0001",
    )
    ticket_state = hass.states.get(ticket_entity_id)
    assert ticket_state is not None
    assert ticket_state.state != "unavailable"

    pik_cloud.account_data["meters"][0]["unit_name"] = UNKNOWN_UNIT
    _set_tariff(pik_cloud, value=5.0)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    state = hass.states.get(tariff_entity_id)
    assert state is not None
    assert state.state == "unavailable"
    assert state.state != "5.0"
    assert "unit_of_measurement" not in state.attributes
    assert {
        "type",
        "value",
        "user_value",
        "user_value_created",
        "user_value_updated",
    }.isdisjoint(state.attributes)

    # The entity property itself must not leak the raw reading either.
    tariff_entity = next(
        entity
        for entity in mock_config_entry.runtime_data.entities[
            PikComfortMeterTariffSensor
        ]
        if entity.meter_id == "meter-0001"
    )
    assert tariff_entity.extra_state_attributes == {}

    # The binary meter sensor stays on, but omits every tariff reading.
    meter_state = hass.states.get(meter_entity_id)
    assert meter_state is not None
    assert meter_state.state != "unavailable"
    assert meter_state.attributes["factory_number"] == "00000001"
    assert meter_state.attributes["unit_name"] == UNKNOWN_UNIT
    assert meter_state.attributes["has_user_readings"] is True
    assert {
        "tariff_1_value",
        "tariff_1_monthly_average",
        "tariff_1_submitted_value",
        "tariff_1_submitted_at",
    }.isdisjoint(meter_state.attributes)

    # A different meter with a known unit keeps publishing its value.
    second_state = hass.states.get(second_tariff_entity_id)
    assert second_state is not None
    assert second_state.state == "7.0"
    assert second_state.attributes["unit_of_measurement"] == "m³"
    assert second_state.attributes["value"] == 7.0
    assert second_state.attributes["user_value"] == 123.0

    second_meter_state = hass.states.get(second_meter_entity_id)
    assert second_meter_state is not None
    assert second_meter_state.attributes["tariff_1_value"] == 7.0
    assert second_meter_state.attributes["tariff_1_monthly_average"] == 4.5
    assert second_meter_state.attributes["tariff_1_submitted_value"] == 123.0

    # Unrelated entities keep working with the same snapshot.
    other_state = hass.states.get(ticket_entity_id)
    assert other_state is not None
    assert other_state.state == ticket_state.state

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue = next(iter(issues.values()))
    assert issue.translation_key == "unknown_meter_unit"
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False
    assert issue.translation_placeholders == {
        "meter": "00000001",
        "unit": UNKNOWN_UNIT,
    }
    issue_id = issue.issue_id

    english = await translation.async_get_translations(
        hass, "en", "issues", {"pik_comfort"}
    )
    russian = await translation.async_get_translations(
        hass, "ru", "issues", {"pik_comfort"}
    )
    title_key = "component.pik_comfort.issues.unknown_meter_unit.title"
    description_key = (
        "component.pik_comfort.issues.unknown_meter_unit.description"
    )
    assert english[title_key]
    assert "{unit}" in english[description_key]
    assert russian[title_key]
    assert "{unit}" in russian[description_key]

    # A second successful refresh must not add another issue.
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert set(_owned_issues(hass, mock_config_entry)) == {issue_id}

    # A failed fetch must not clear the issue: there is no authoritative
    # snapshot proving that the unit became known again.
    pik_cloud.dashboard_error = {"code": "server_error", "message": "boom"}
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert set(_owned_issues(hass, mock_config_entry)) == {issue_id}
    pik_cloud.dashboard_error = None

    # Recovery removes the issue and restores a usable state.
    pik_cloud.account_data["meters"][0]["unit_name"] = "м³"
    _set_tariff(pik_cloud, value=6.0)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert _owned_issues(hass, mock_config_entry) == {}
    state = hass.states.get(tariff_entity_id)
    assert state is not None
    assert state.state == "6.0"
    assert state.attributes["unit_of_measurement"] == "m³"


async def test_unknown_unit_issue_is_removed_when_meter_disappears(
    hass, pik_cloud, mock_config_entry
) -> None:
    """A missing meter keeps its entities while clearing its issue."""
    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    tariff_unique_id = _meter_tariff_unique_id("meter-0001")
    binary_unique_id = _meter_binary_unique_id("meter-0001")
    tariff_entity_id = _entity_id_for_unique_id(
        hass, mock_config_entry, tariff_unique_id
    )
    binary_entity_id = _entity_id_for_unique_id(
        hass, mock_config_entry, binary_unique_id
    )
    registry = er.async_get(hass)
    assert registry.async_get(tariff_entity_id).unique_id == tariff_unique_id
    assert registry.async_get(binary_entity_id).unique_id == binary_unique_id
    tariff_entity = next(
        entity
        for entity in mock_config_entry.runtime_data.entities[
            PikComfortMeterTariffSensor
        ]
        if entity.meter_id == "meter-0001"
    )
    binary_entity = next(
        entity
        for entity in mock_config_entry.runtime_data.entities[
            PikComfortMeterSensor
        ]
        if entity.meter_id == "meter-0001"
    )
    registered_unique_ids = _registered_unique_ids(hass, mock_config_entry)
    meters = copy.deepcopy(pik_cloud.account_data["meters"])

    pik_cloud.account_data["meters"][0]["unit_name"] = UNKNOWN_UNIT
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(_owned_issues(hass, mock_config_entry)) == 1

    pik_cloud.account_data["meters"] = []
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert _owned_issues(hass, mock_config_entry) == {}
    assert {
        tariff_unique_id,
        binary_unique_id,
    } <= _registered_unique_ids(hass, mock_config_entry)
    assert registry.async_get(tariff_entity_id) is not None
    assert registry.async_get(binary_entity_id) is not None
    assert registry.async_get(tariff_entity_id).unique_id == tariff_unique_id
    assert registry.async_get(binary_entity_id).unique_id == binary_unique_id
    assert hass.states.get(tariff_entity_id).state == "unavailable"
    assert hass.states.get(binary_entity_id).state == "unavailable"
    assert tariff_entity in mock_config_entry.runtime_data.entities[
        PikComfortMeterTariffSensor
    ]
    assert binary_entity in mock_config_entry.runtime_data.entities[
        PikComfortMeterSensor
    ]

    pik_cloud.account_data["meters"] = meters
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(tariff_entity_id).state == "123.45"
    assert hass.states.get(binary_entity_id).state != "unavailable"
    assert _registered_unique_ids(hass, mock_config_entry) == registered_unique_ids
    assert tariff_entity in mock_config_entry.runtime_data.entities[
        PikComfortMeterTariffSensor
    ]
    assert binary_entity in mock_config_entry.runtime_data.entities[
        PikComfortMeterSensor
    ]


async def test_missing_reading_is_unknown_not_unavailable(
    hass, pik_cloud, mock_config_entry
) -> None:
    """A known unit with no reading is a valid unknown value."""
    _set_tariff(pik_cloud, value=None)

    state = await _tariff_state(hass, pik_cloud, mock_config_entry)

    assert state is not None
    assert state.state == "unknown"
    assert state.attributes["unit_of_measurement"] == "m³"


async def test_unload_removes_only_owned_unit_issues(
    hass, pik_cloud, mock_config_entry
) -> None:
    """Unloading the entry cleans up its issues and leaves others alone."""
    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    pik_cloud.account_data["meters"][0]["unit_name"] = UNKNOWN_UNIT
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue_id = next(iter(issues))

    ir.async_create_issue(
        hass,
        "other_integration",
        "foreign_issue",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="foreign_issue",
    )

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    registry = ir.async_get(hass)
    assert (DOMAIN, issue_id) not in registry.issues
    assert ("other_integration", "foreign_issue") in registry.issues


async def test_malformed_meter_is_isolated_and_recovers(
    hass, pik_cloud, mock_config_entry
) -> None:
    """One bad meter does not fail the account or other meters."""
    second_meter = copy.deepcopy(pik_cloud.account_data["meters"][0])
    second_meter["_uid"] = "meter-0002"
    second_meter["factory_number"] = "00000002"
    second_meter["tariffs"][0]["value"] = 7.0
    pik_cloud.account_data["meters"].append(second_meter)

    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    first_tariff_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _meter_tariff_unique_id("meter-0001")
    )
    first_binary_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _meter_binary_unique_id("meter-0001")
    )
    second_tariff_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _meter_tariff_unique_id("meter-0002")
    )
    second_binary_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _meter_binary_unique_id("meter-0002")
    )
    ticket_id = _entity_id_for_unique_id(
        hass,
        mock_config_entry,
        f"{FakePikCloud.PHONE}__ticket__ticket__ticket-0001",
    )

    # Break one meter and update an unrelated entity in the same snapshot.
    pik_cloud.account_data["meters"][0].pop("factory_number")
    pik_cloud.account_data["tickets"][0]["status"] = 202
    _set_tariff(pik_cloud, value=8.0)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert hass.states.get(ticket_id).state == "completed"
    assert hass.states.get(second_tariff_id).state == "7.0"
    assert hass.states.get(second_binary_id).state != "unavailable"

    # The failed meter keeps its entities but publishes no reading.
    first_tariff_state = hass.states.get(first_tariff_id)
    assert first_tariff_state is not None
    assert first_tariff_state.state == "unavailable"
    assert {
        "type",
        "value",
        "user_value",
        "user_value_created",
        "user_value_updated",
    }.isdisjoint(first_tariff_state.attributes)

    first_tariff_entity = next(
        entity
        for entity in mock_config_entry.runtime_data.entities[
            PikComfortMeterTariffSensor
        ]
        if entity.meter_id == "meter-0001"
    )
    assert first_tariff_entity.extra_state_attributes == {}

    first_binary_state = hass.states.get(first_binary_id)
    assert first_binary_state is not None
    assert first_binary_state.state == "unavailable"

    first_binary_entity = next(
        entity
        for entity in mock_config_entry.runtime_data.entities[
            PikComfortMeterSensor
        ]
        if entity.meter_id == "meter-0001"
    )
    assert {
        "tariff_1_value",
        "tariff_1_monthly_average",
        "tariff_1_submitted_value",
        "tariff_1_submitted_at",
    }.isdisjoint(first_binary_entity.extra_state_attributes)

    # Failed entities stay registered for identity and reconciliation.
    registered = _registered_unique_ids(hass, mock_config_entry)
    assert {
        _meter_tariff_unique_id("meter-0001"),
        _meter_binary_unique_id("meter-0001"),
        _meter_tariff_unique_id("meter-0002"),
        _meter_binary_unique_id("meter-0002"),
    } <= registered

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue = next(iter(issues.values()))
    assert issue.translation_key == "malformed_meter"
    assert issue.translation_placeholders["meter"] == "meter-0001"
    assert "factory_number" in issue.translation_placeholders["error"]

    # Repeated refreshes do not duplicate the issue.
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(_owned_issues(hass, mock_config_entry)) == 1

    # Recovery replaces the failed object and restores both entities.
    pik_cloud.account_data["meters"][0]["factory_number"] = "00000001"
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert _owned_issues(hass, mock_config_entry) == {}
    assert hass.states.get(first_tariff_id).state == "8.0"
    assert hass.states.get(first_binary_id).state != "unavailable"


async def test_malformed_new_meter_does_not_block_other_additions(
    hass, pik_cloud, mock_config_entry
) -> None:
    """A bad new meter is reported without blocking a valid new meter."""
    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    malformed = copy.deepcopy(pik_cloud.account_data["meters"][0])
    malformed["_uid"] = "meter-0003"
    malformed["factory_number"] = "00000003"
    malformed["tariffs"][0].pop("value")

    valid = copy.deepcopy(pik_cloud.account_data["meters"][0])
    valid["_uid"] = "meter-0004"
    valid["factory_number"] = "00000004"
    valid["tariffs"][0]["value"] = 9.0
    pik_cloud.account_data["meters"].extend([malformed, valid])

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    registered = _registered_unique_ids(hass, mock_config_entry)
    assert _meter_tariff_unique_id("meter-0004") in registered
    assert _meter_binary_unique_id("meter-0004") in registered
    assert _meter_tariff_unique_id("meter-0003") not in registered
    assert _meter_binary_unique_id("meter-0003") not in registered

    valid_tariff_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _meter_tariff_unique_id("meter-0004")
    )
    assert hass.states.get(valid_tariff_id).state == "9.0"
    assert hass.states.get(_entity_id(hass, mock_config_entry)).state == "123.45"

    issue = next(iter(_owned_issues(hass, mock_config_entry).values()))
    assert issue.translation_key == "malformed_meter"
    assert issue.translation_placeholders["meter"] == "meter-0003"
    assert "value" in issue.translation_placeholders["error"]


@pytest.mark.parametrize(
    ("location", "field", "value"),
    [
        ("meter", "unit_name", []),
        ("meter", "is_auto", "yes"),
        ("meter", "has_user_readings", 1),
        ("meter", "resource_type", True),
        ("tariff", "type", True),
        ("tariff", "value", "bad"),
    ],
)
async def test_invalid_meter_types_are_isolated(
    hass, pik_cloud, mock_config_entry, location, field, value
) -> None:
    """Invalid values fail only their own meter instead of the refresh."""
    second_meter = copy.deepcopy(pik_cloud.account_data["meters"][0])
    second_meter["_uid"] = "meter-0002"
    second_meter["factory_number"] = "00000002"
    second_meter["tariffs"][0]["value"] = 7.0
    pik_cloud.account_data["meters"].append(second_meter)

    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    first_tariff_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _meter_tariff_unique_id("meter-0001")
    )
    first_binary_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _meter_binary_unique_id("meter-0001")
    )
    second_tariff_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _meter_tariff_unique_id("meter-0002")
    )

    if location == "meter":
        pik_cloud.account_data["meters"][0][field] = value
    else:
        pik_cloud.account_data["meters"][0]["tariffs"][0][field] = value
    pik_cloud.account_data["meters"][1]["tariffs"][0]["value"] = 9.0

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert hass.states.get(second_tariff_id).state == "9.0"

    first_tariff_state = hass.states.get(first_tariff_id)
    assert first_tariff_state is not None
    assert first_tariff_state.state == "unavailable"
    assert {
        "type",
        "value",
        "user_value",
        "user_value_created",
        "user_value_updated",
    }.isdisjoint(first_tariff_state.attributes)
    assert hass.states.get(first_binary_id).state == "unavailable"

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue = next(iter(issues.values()))
    assert issue.translation_key == "malformed_meter"
    assert issue.translation_placeholders["meter"] == "meter-0001"
    assert field in issue.translation_placeholders["error"]


async def test_incomplete_meters_section_does_not_delete_entities(
    hass, pik_cloud, mock_config_entry
) -> None:
    """An unconfirmed section keeps entities but hides stale readings."""
    second_meter = copy.deepcopy(pik_cloud.account_data["meters"][0])
    second_meter["_uid"] = "meter-0002"
    second_meter["factory_number"] = "00000002"
    second_meter["tariffs"][0]["value"] = 7.0
    pik_cloud.account_data["meters"].append(second_meter)
    valid_meters = copy.deepcopy(pik_cloud.account_data["meters"])

    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator
    unique_ids = {
        _meter_tariff_unique_id("meter-0001"),
        _meter_binary_unique_id("meter-0001"),
        _meter_tariff_unique_id("meter-0002"),
        _meter_binary_unique_id("meter-0002"),
    }
    assert unique_ids <= _registered_unique_ids(hass, mock_config_entry)

    first_tariff_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _meter_tariff_unique_id("meter-0001")
    )
    second_tariff_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _meter_tariff_unique_id("meter-0002")
    )
    first_binary_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _meter_binary_unique_id("meter-0001")
    )
    second_binary_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _meter_binary_unique_id("meter-0002")
    )

    # No usable identity: the item cannot be reconciled or deleted safely.
    pik_cloud.account_data["meters"] = [{"_type": "meter"}]
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert unique_ids <= _registered_unique_ids(hass, mock_config_entry)

    for entity_id in (first_tariff_id, second_tariff_id):
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == "unavailable"
        assert {
            "type",
            "value",
            "user_value",
            "user_value_created",
            "user_value_updated",
        }.isdisjoint(state.attributes)

    for entity_id in (first_binary_id, second_binary_id):
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == "unavailable"

    # The entity properties themselves must not expose stale readings either.
    for entity in mock_config_entry.runtime_data.entities[
        PikComfortMeterTariffSensor
    ]:
        if entity.meter_id in {"meter-0001", "meter-0002"}:
            assert entity.extra_state_attributes == {}

    for entity in mock_config_entry.runtime_data.entities[
        PikComfortMeterSensor
    ]:
        if entity.meter_id in {"meter-0001", "meter-0002"}:
            assert {
                "tariff_1_value",
                "tariff_1_monthly_average",
                "tariff_1_submitted_value",
                "tariff_1_submitted_at",
            }.isdisjoint(entity.extra_state_attributes)

    issues = list(_owned_issues(hass, mock_config_entry).values())
    assert len(issues) == 3
    assert all(issue.translation_key == "malformed_meter" for issue in issues)
    assert {
        issue.translation_placeholders["meter"] for issue in issues
    } == {"item-0", "meter-0001", "meter-0002"}
    assert any(
        "incomplete response" in issue.translation_placeholders["error"]
        for issue in issues
    )

    # A later complete valid section confirms both meters and clears repairs.
    pik_cloud.account_data["meters"] = valid_meters
    pik_cloud.account_data["meters"][0]["tariffs"][0]["value"] = 5.0
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert _owned_issues(hass, mock_config_entry) == {}
    assert hass.states.get(first_tariff_id).state == "5.0"
    assert hass.states.get(second_tariff_id).state == "7.0"
    assert hass.states.get(first_binary_id).state != "unavailable"


async def test_malformed_ticket_is_isolated_and_recovers(
    hass, pik_cloud, mock_config_entry
) -> None:
    """One bad ticket does not block other tickets or fail the snapshot."""
    _add_ticket(pik_cloud, "ticket-0002", "T-2", status=201)

    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    first_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _ticket_unique_id("ticket-0001")
    )
    second_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _ticket_unique_id("ticket-0002")
    )

    # Break one ticket and update another one in the same snapshot.
    pik_cloud.account_data["tickets"][0].pop("number")
    pik_cloud.account_data["tickets"][1]["status"] = 202
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert hass.states.get(second_id).state == "completed"

    first_state = hass.states.get(first_id)
    assert first_state is not None
    assert first_state.state == "unavailable"
    assert TICKET_READING_ATTRIBUTES.isdisjoint(first_state.attributes)

    first_entity = next(
        entity
        for entity in mock_config_entry.runtime_data.entities[
            PikComfortTicketSensor
        ]
        if entity.ticket_id == "ticket-0001"
    )
    assert first_entity.available is False
    assert first_entity.native_value is None
    assert first_entity.extra_state_attributes == {}

    # The failed ticket keeps its entity for identity and reconciliation.
    assert _ticket_unique_id("ticket-0001") in _registered_unique_ids(
        hass, mock_config_entry
    )

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue = next(iter(issues.values()))
    assert issue.translation_key == "malformed_ticket"
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False
    assert issue.translation_placeholders["ticket"] == "ticket-0001"
    assert "number" in issue.translation_placeholders["error"]
    issue_id = issue.issue_id

    english = await translation.async_get_translations(
        hass, "en", "issues", {"pik_comfort"}
    )
    russian = await translation.async_get_translations(
        hass, "ru", "issues", {"pik_comfort"}
    )
    title_key = "component.pik_comfort.issues.malformed_ticket.title"
    description_key = (
        "component.pik_comfort.issues.malformed_ticket.description"
    )
    assert english[title_key]
    assert "{ticket}" in english[description_key]
    assert russian[title_key]
    assert "{ticket}" in russian[description_key]

    # Repeating the same failure must not duplicate the repair.
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert set(_owned_issues(hass, mock_config_entry)) == {issue_id}

    # Recovery clears the repair and restores the entity.
    pik_cloud.account_data["tickets"][0]["number"] = "T-1"
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert _owned_issues(hass, mock_config_entry) == {}
    assert hass.states.get(first_id).state == "received"
    assert hass.states.get(second_id).state == "completed"

    # An authoritative snapshot without the ticket removes it and its issue.
    pik_cloud.account_data["tickets"].pop(0)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert _owned_issues(hass, mock_config_entry) == {}
    assert all(
        entity.ticket_id != "ticket-0001"
        for entity in mock_config_entry.runtime_data.entities[
            PikComfortTicketSensor
        ]
    )


@pytest.mark.parametrize(
    ("field", "value", "fragment"),
    [
        ("status", 999, "status"),
        ("created", "not-a-date", "created"),
        ("is_viewed", "yes", "is_viewed"),
        ("is_commentable", 1, "is_commentable"),
        ("comments", "not-a-list", "comments"),
        ("attachments", "not-a-list", "attachments"),
        # A nested comment or attachment fails the whole ticket atomically.
        ("comments", [{"_type": "comment", "_uid": "comment-0001"}], "attachments"),
        ("attachments", [{"uid": "attachment-0001"}], "created"),
    ],
)
async def test_invalid_ticket_values_are_isolated(
    hass, pik_cloud, mock_config_entry, field, value, fragment
) -> None:
    """Invalid ticket values fail only that ticket before entities use them."""
    _add_ticket(pik_cloud, "ticket-0002", "T-2", status=201)

    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    first_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _ticket_unique_id("ticket-0001")
    )
    second_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _ticket_unique_id("ticket-0002")
    )

    pik_cloud.account_data["tickets"][0][field] = value
    pik_cloud.account_data["tickets"][1]["status"] = 202
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert hass.states.get(second_id).state == "completed"

    first_state = hass.states.get(first_id)
    assert first_state is not None
    assert first_state.state == "unavailable"
    assert TICKET_READING_ATTRIBUTES.isdisjoint(first_state.attributes)

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue = next(iter(issues.values()))
    assert issue.translation_key == "malformed_ticket"
    assert issue.translation_placeholders["ticket"] == "ticket-0001"
    assert fragment in issue.translation_placeholders["error"]


async def test_malformed_new_ticket_does_not_block_valid_additions(
    hass, pik_cloud, mock_config_entry
) -> None:
    """A bad new ticket is reported without blocking a valid new ticket."""
    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    malformed = copy.deepcopy(pik_cloud.account_data["tickets"][0])
    malformed.update({"_uid": "ticket-0003", "number": "T-3"})
    malformed.pop("created")

    valid = copy.deepcopy(pik_cloud.account_data["tickets"][0])
    valid.update({"_uid": "ticket-0004", "number": "T-4", "status": 201})
    pik_cloud.account_data["tickets"].extend([malformed, valid])

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    registered = _registered_unique_ids(hass, mock_config_entry)
    assert _ticket_unique_id("ticket-0004") in registered
    assert _ticket_unique_id("ticket-0003") not in registered

    valid_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _ticket_unique_id("ticket-0004")
    )
    assert hass.states.get(valid_id).state == "processing"

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue = next(iter(issues.values()))
    assert issue.translation_key == "malformed_ticket"
    assert issue.translation_placeholders["ticket"] == "ticket-0003"
    assert "created" in issue.translation_placeholders["error"]


async def test_incomplete_tickets_section_does_not_delete_entities(
    hass, pik_cloud, mock_config_entry
) -> None:
    """An unconfirmed tickets section keeps entities but hides stale data."""
    _add_ticket(pik_cloud, "ticket-0002", "T-2", status=201)

    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator
    valid_tickets = copy.deepcopy(pik_cloud.account_data["tickets"])
    unique_ids = {
        _ticket_unique_id("ticket-0001"),
        _ticket_unique_id("ticket-0002"),
    }
    assert unique_ids <= _registered_unique_ids(hass, mock_config_entry)

    first_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _ticket_unique_id("ticket-0001")
    )
    second_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _ticket_unique_id("ticket-0002")
    )

    # No usable identity: the item cannot be reconciled or deleted safely.
    pik_cloud.account_data["tickets"] = [{"_type": "ticket"}]
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert unique_ids <= _registered_unique_ids(hass, mock_config_entry)

    for entity_id in (first_id, second_id):
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == "unavailable"
        assert TICKET_READING_ATTRIBUTES.isdisjoint(state.attributes)

    for entity in mock_config_entry.runtime_data.entities[
        PikComfortTicketSensor
    ]:
        assert entity.native_value is None
        assert entity.extra_state_attributes == {}

    issues = list(_owned_issues(hass, mock_config_entry).values())
    assert len(issues) == 3
    assert all(issue.translation_key == "malformed_ticket" for issue in issues)
    assert {
        issue.translation_placeholders["ticket"] for issue in issues
    } == {"item-0", "ticket-0001", "ticket-0002"}
    assert any(
        "incomplete response" in issue.translation_placeholders["error"]
        for issue in issues
    )

    # A later complete valid section confirms the survivors and clears repairs.
    pik_cloud.account_data["tickets"] = valid_tickets
    pik_cloud.account_data["tickets"][1]["status"] = 202
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert _owned_issues(hass, mock_config_entry) == {}
    assert hass.states.get(first_id).state == "received"
    assert hass.states.get(second_id).state == "completed"


async def test_unload_removes_malformed_ticket_issue(
    hass, pik_cloud, mock_config_entry
) -> None:
    """Unloading the entry cleans up ticket repairs as well."""
    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    pik_cloud.account_data["tickets"][0].pop("number")
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue_id = next(iter(issues))

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    registry = ir.async_get(hass)
    assert (DOMAIN, issue_id) not in registry.issues


async def test_malformed_payment_is_isolated_and_recovers(
    hass, pik_cloud, mock_config_entry
) -> None:
    """A malformed latest payment never falls back to an older valid one."""
    _add_payment(
        pik_cloud,
        "payment-0002",
        "2026-01-09T10:00:00.000000",
        status=3,
    )

    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    payment_id = _entity_id_for_unique_id(
        hass, mock_config_entry, LAST_PAYMENT_UNIQUE_ID
    )
    ticket_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _ticket_unique_id("ticket-0001")
    )
    assert hass.states.get(payment_id).state == "accepted"

    # The newest payment is broken while another section keeps updating.
    pik_cloud.account_data["payments"][0].pop("amount")
    pik_cloud.account_data["tickets"][0]["status"] = 202
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert hass.states.get(ticket_id).state == "completed"

    payment_state = hass.states.get(payment_id)
    assert payment_state is not None
    assert payment_state.state == "unavailable"
    assert PAYMENT_READING_ATTRIBUTES.isdisjoint(payment_state.attributes)

    payment_entity = next(
        entity
        for entity in mock_config_entry.runtime_data.entities[
            PikComfortLastPaymentSensor
        ]
        if entity.account_id == "account-0001"
    )
    assert payment_entity.available is False
    assert payment_entity.native_value is None
    assert payment_entity.extra_state_attributes == {}

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue = next(iter(issues.values()))
    assert issue.translation_key == "malformed_payment"
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False
    assert issue.translation_placeholders["payment"] == "payment-0001"
    assert "amount" in issue.translation_placeholders["error"]
    issue_id = issue.issue_id

    english = await translation.async_get_translations(
        hass, "en", "issues", {"pik_comfort"}
    )
    russian = await translation.async_get_translations(
        hass, "ru", "issues", {"pik_comfort"}
    )
    title_key = "component.pik_comfort.issues.malformed_payment.title"
    description_key = (
        "component.pik_comfort.issues.malformed_payment.description"
    )
    assert english[title_key]
    assert "{payment}" in english[description_key]
    assert russian[title_key]
    assert "{payment}" in russian[description_key]

    # Repeating the same failure must not duplicate the repair.
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert set(_owned_issues(hass, mock_config_entry)) == {issue_id}

    # Recovery clears the repair and restores the newest payment.
    pik_cloud.account_data["payments"][0]["amount"] = 500.0
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert _owned_issues(hass, mock_config_entry) == {}
    payment_state = hass.states.get(payment_id)
    assert payment_state.state == "accepted"
    assert payment_state.attributes["amount"] == 500.0


async def test_naive_payment_date_is_moscow_local_time(
    hass, pik_cloud, mock_config_entry
) -> None:
    """The cloud sends payment_date without an offset in Moscow local time."""
    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    payment_id = _entity_id_for_unique_id(
        hass, mock_config_entry, LAST_PAYMENT_UNIQUE_ID
    )
    payment_state = hass.states.get(payment_id)
    assert payment_state.attributes["timestamp"] == (
        "2026-01-10T10:00:00+03:00"
    )

    pik_cloud.account_data["payments"][0]["payment_date"] = (
        "2026-01-11T11:30:00.123456"
    )
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    payment_state = hass.states.get(payment_id)
    assert payment_state.attributes["timestamp"] == (
        "2026-01-11T11:30:00.123456+03:00"
    )


async def test_payment_without_receipt_url_is_valid(
    hass, pik_cloud, mock_config_entry
) -> None:
    """Older cloud payments may have no receipt URL and an empty bank id."""
    await _setup_entry(hass, mock_config_entry)

    account = mock_config_entry.runtime_data.coordinator.api_object.info.accounts[0]
    payment = next(item for item in account.payments if item.id == "payment-0000")
    assert payment.check_url is None
    assert payment.bank_id == ""

    payment_id = _entity_id_for_unique_id(
        hass, mock_config_entry, LAST_PAYMENT_UNIQUE_ID
    )
    assert hass.states.get(payment_id).state == "accepted"


@pytest.mark.parametrize(
    ("field", "value", "fragment"),
    [
        ("amount", "bad", "amount"),
        ("status", True, "status"),
        ("payment_date", "not-a-date", "payment_date"),
        ("check_url", [], "check_url"),
        ("bank_id", None, "bank_id"),
        ("payment_type", True, "payment_type"),
        ("payment_point", None, "payment_point"),
        ("payment_point_details", {}, "icon_name"),
    ],
)
async def test_invalid_payment_values_are_isolated(
    hass, pik_cloud, mock_config_entry, field, value, fragment
) -> None:
    """Invalid payment values fail only that payment before entities use them."""
    _add_payment(
        pik_cloud,
        "payment-0002",
        "2026-01-09T10:00:00.000000",
        status=3,
    )

    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    payment_id = _entity_id_for_unique_id(
        hass, mock_config_entry, LAST_PAYMENT_UNIQUE_ID
    )
    ticket_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _ticket_unique_id("ticket-0001")
    )

    pik_cloud.account_data["payments"][0][field] = value
    pik_cloud.account_data["tickets"][0]["status"] = 202
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert hass.states.get(ticket_id).state == "completed"

    payment_state = hass.states.get(payment_id)
    assert payment_state is not None
    assert payment_state.state == "unavailable"
    assert PAYMENT_READING_ATTRIBUTES.isdisjoint(payment_state.attributes)

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue = next(iter(issues.values()))
    assert issue.translation_key == "malformed_payment"
    assert issue.translation_placeholders["payment"] == "payment-0001"
    assert fragment in issue.translation_placeholders["error"]


async def test_malformed_new_payment_does_not_block_other_updates(
    hass, pik_cloud, mock_config_entry
) -> None:
    """A bad new payment is reported without blocking other sections."""
    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    malformed = copy.deepcopy(pik_cloud.account_data["payments"][0])
    malformed.update(
        {
            "_uid": "payment-0002",
            "payment_date": "2026-01-11T10:00:00.000000",
        }
    )
    malformed.pop("payment_date")
    pik_cloud.account_data["payments"].append(malformed)

    pik_cloud.account_data["tickets"][0]["status"] = 202
    _set_tariff(pik_cloud, value=9.0)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    ticket_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _ticket_unique_id("ticket-0001")
    )
    assert hass.states.get(ticket_id).state == "completed"
    assert hass.states.get(_entity_id(hass, mock_config_entry)).state == "9.0"

    payment_id = _entity_id_for_unique_id(
        hass, mock_config_entry, LAST_PAYMENT_UNIQUE_ID
    )
    assert hass.states.get(payment_id).state == "unavailable"

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue = next(iter(issues.values()))
    assert issue.translation_key == "malformed_payment"
    assert issue.translation_placeholders["payment"] == "payment-0002"
    assert "payment_date" in issue.translation_placeholders["error"]


async def test_incomplete_payments_section_keeps_old_data_and_unavailable(
    hass, pik_cloud, mock_config_entry
) -> None:
    """An unidentified payment keeps old data but hides the last payment."""
    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator
    account = coordinator.api_object.info.accounts[0]
    old_payments = list(account.payments)
    valid_payments = copy.deepcopy(pik_cloud.account_data["payments"])

    payment_id = _entity_id_for_unique_id(
        hass, mock_config_entry, LAST_PAYMENT_UNIQUE_ID
    )
    ticket_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _ticket_unique_id("ticket-0001")
    )

    # No usable identity: the item cannot be reconciled or deleted safely.
    pik_cloud.account_data["payments"] = [{"_type": "payment"}]
    pik_cloud.account_data["tickets"][0]["status"] = 202
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert hass.states.get(ticket_id).state == "completed"

    # Old payment objects are retained because the section is not authoritative.
    assert account.payments == old_payments
    assert account.payments[0] is old_payments[0]

    payment_state = hass.states.get(payment_id)
    assert payment_state is not None
    assert payment_state.state == "unavailable"
    assert PAYMENT_READING_ATTRIBUTES.isdisjoint(payment_state.attributes)

    payment_entity = next(
        entity
        for entity in mock_config_entry.runtime_data.entities[
            PikComfortLastPaymentSensor
        ]
        if entity.account_id == "account-0001"
    )
    assert payment_entity.native_value is None
    assert payment_entity.extra_state_attributes == {}

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue = next(iter(issues.values()))
    assert issue.translation_key == "malformed_payment"
    assert issue.translation_placeholders["payment"] == "item-0"
    assert "identity" in issue.translation_placeholders["error"]

    # Repeating the incomplete section keeps the repair and old data.
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(_owned_issues(hass, mock_config_entry)) == 1
    assert account.payments[0] is old_payments[0]

    # A complete valid response replaces the old data and restores the entity.
    pik_cloud.account_data["payments"] = valid_payments
    pik_cloud.account_data["payments"][0]["status"] = 3
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert _owned_issues(hass, mock_config_entry) == {}
    assert account.payments[0] is not old_payments[0]
    assert hass.states.get(payment_id).state == "declined"


async def test_unload_removes_malformed_payment_issue(
    hass, pik_cloud, mock_config_entry
) -> None:
    """Unloading the entry cleans up payment repairs as well."""
    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    pik_cloud.account_data["payments"][0].pop("amount")
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue_id = next(iter(issues))

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    registry = ir.async_get(hass)
    assert (DOMAIN, issue_id) not in registry.issues


async def test_malformed_receipt_is_isolated_and_recovers(
    hass, pik_cloud, mock_config_entry
) -> None:
    """A malformed latest receipt never falls back to an older valid one."""
    _add_receipt(
        pik_cloud,
        "2025-12-01",
        total=900.0,
        paid=100.0,
    )

    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    receipt_id = _entity_id_for_unique_id(
        hass, mock_config_entry, LAST_RECEIPT_UNIQUE_ID
    )
    ticket_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _ticket_unique_id("ticket-0001")
    )
    assert hass.states.get(receipt_id).state == "600.0"

    # The newest receipt is broken while other sections keep updating.
    pik_cloud.account_data["receipts"][0].pop("total")
    pik_cloud.account_data["tickets"][0]["status"] = 202
    _set_tariff(pik_cloud, value=9.0)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert hass.states.get(ticket_id).state == "completed"
    assert hass.states.get(_entity_id(hass, mock_config_entry)).state == "9.0"

    receipt_state = hass.states.get(receipt_id)
    assert receipt_state is not None
    assert receipt_state.state == "unavailable"
    assert RECEIPT_READING_ATTRIBUTES.isdisjoint(receipt_state.attributes)

    receipt_entity = next(
        entity
        for entity in mock_config_entry.runtime_data.entities[
            PikComfortLastReceiptSensor
        ]
        if entity.account_id == "account-0001"
    )
    assert receipt_entity.available is False
    assert receipt_entity.native_value is None
    assert receipt_entity.extra_state_attributes == {}

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue = next(iter(issues.values()))
    assert issue.translation_key == "malformed_receipt"
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False
    assert issue.translation_placeholders["receipt"] == "2026-01-01"
    assert "total" in issue.translation_placeholders["error"]
    issue_id = issue.issue_id

    english = await translation.async_get_translations(
        hass, "en", "issues", {"pik_comfort"}
    )
    russian = await translation.async_get_translations(
        hass, "ru", "issues", {"pik_comfort"}
    )
    title_key = "component.pik_comfort.issues.malformed_receipt.title"
    description_key = (
        "component.pik_comfort.issues.malformed_receipt.description"
    )
    assert english[title_key]
    assert "{receipt}" in english[description_key]
    assert russian[title_key]
    assert "{receipt}" in russian[description_key]

    # Repeating the same failure must not duplicate the repair.
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert set(_owned_issues(hass, mock_config_entry)) == {issue_id}

    # Recovery clears the repair and restores the newest receipt.
    pik_cloud.account_data["receipts"][0]["total"] = 1100.0
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert _owned_issues(hass, mock_config_entry) == {}
    assert hass.states.get(receipt_id).state == "600.0"


@pytest.mark.parametrize(
    ("location", "field", "value", "fragment"),
    [
        ("receipt", "charge", "bad", "charge"),
        ("receipt", "period", "not-a-date", "period"),
        ("receipt", "paid", True, "paid"),
        ("receipt", "debt", [], "debt"),
        ("receipt", "turnover_groups", "not-a-list", "turnover_groups"),
        ("turnover", "charge", "bad", "charge"),
        (
            "turnover",
            "turnover_balance_records",
            "not-a-list",
            "turnover_balance_records",
        ),
        ("record", "charge", "bad", "charge"),
        ("record", "service_name", None, "service_name"),
    ],
)
async def test_invalid_receipt_values_are_isolated(
    hass, pik_cloud, mock_config_entry, location, field, value, fragment
) -> None:
    """Invalid receipt values fail only that receipt before entities use them."""
    _add_receipt(
        pik_cloud,
        "2025-12-01",
        total=900.0,
        paid=100.0,
    )

    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    receipt_id = _entity_id_for_unique_id(
        hass, mock_config_entry, LAST_RECEIPT_UNIQUE_ID
    )
    ticket_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _ticket_unique_id("ticket-0001")
    )

    receipt = pik_cloud.account_data["receipts"][0]
    if location == "receipt":
        receipt[field] = value
    elif location == "turnover":
        receipt["turnover_groups"][0][field] = value
    else:
        receipt["turnover_groups"][0]["turnover_balance_records"][0][
            field
        ] = value
    pik_cloud.account_data["tickets"][0]["status"] = 202
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert hass.states.get(ticket_id).state == "completed"

    receipt_state = hass.states.get(receipt_id)
    assert receipt_state is not None
    assert receipt_state.state == "unavailable"
    assert RECEIPT_READING_ATTRIBUTES.isdisjoint(receipt_state.attributes)

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue = next(iter(issues.values()))
    assert issue.translation_key == "malformed_receipt"
    assert fragment in issue.translation_placeholders["error"]


async def test_malformed_new_receipt_does_not_block_other_updates(
    hass, pik_cloud, mock_config_entry
) -> None:
    """A bad new receipt is reported without blocking other sections."""
    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    malformed = copy.deepcopy(pik_cloud.account_data["receipts"][0])
    malformed.update(
        {
            "_uid": "receipt-0002",
            "period": "2026-02-01",
        }
    )
    malformed.pop("total")
    pik_cloud.account_data["receipts"].append(malformed)

    pik_cloud.account_data["tickets"][0]["status"] = 202
    _set_tariff(pik_cloud, value=9.0)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    ticket_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _ticket_unique_id("ticket-0001")
    )
    assert hass.states.get(ticket_id).state == "completed"
    assert hass.states.get(_entity_id(hass, mock_config_entry)).state == "9.0"

    receipt_id = _entity_id_for_unique_id(
        hass, mock_config_entry, LAST_RECEIPT_UNIQUE_ID
    )
    assert hass.states.get(receipt_id).state == "unavailable"

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue = next(iter(issues.values()))
    assert issue.translation_key == "malformed_receipt"
    assert issue.translation_placeholders["receipt"] == "2026-02-01"
    assert "total" in issue.translation_placeholders["error"]


@pytest.mark.parametrize(
    ("incomplete_value", "placeholder", "fragment"),
    [
        ([{"_type": "receipt"}], "item-0", "identity"),
        ("not-a-list", "receipts", "section"),
    ],
)
async def test_incomplete_receipts_section_keeps_old_data_and_unavailable(
    hass,
    pik_cloud,
    mock_config_entry,
    incomplete_value,
    placeholder,
    fragment,
) -> None:
    """An incomplete receipt section keeps old data but hides the last receipt."""
    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator
    account = coordinator.api_object.info.accounts[0]
    old_receipts = list(account.receipts)
    valid_receipts = copy.deepcopy(pik_cloud.account_data["receipts"])

    receipt_id = _entity_id_for_unique_id(
        hass, mock_config_entry, LAST_RECEIPT_UNIQUE_ID
    )
    ticket_id = _entity_id_for_unique_id(
        hass, mock_config_entry, _ticket_unique_id("ticket-0001")
    )

    pik_cloud.account_data["receipts"] = incomplete_value
    pik_cloud.account_data["tickets"][0]["status"] = 202
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert hass.states.get(ticket_id).state == "completed"

    # Old receipt objects are retained because the section is not authoritative.
    assert account.receipts == old_receipts
    assert account.receipts[0] is old_receipts[0]

    receipt_state = hass.states.get(receipt_id)
    assert receipt_state is not None
    assert receipt_state.state == "unavailable"
    assert RECEIPT_READING_ATTRIBUTES.isdisjoint(receipt_state.attributes)

    receipt_entity = next(
        entity
        for entity in mock_config_entry.runtime_data.entities[
            PikComfortLastReceiptSensor
        ]
        if entity.account_id == "account-0001"
    )
    assert receipt_entity.native_value is None
    assert receipt_entity.extra_state_attributes == {}

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue = next(iter(issues.values()))
    assert issue.translation_key == "malformed_receipt"
    assert issue.translation_placeholders["receipt"] == placeholder
    assert fragment in issue.translation_placeholders["error"]

    # Repeating the incomplete section keeps the repair and old data.
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(_owned_issues(hass, mock_config_entry)) == 1
    assert account.receipts[0] is old_receipts[0]

    # A complete valid response replaces the old data and restores the entity.
    pik_cloud.account_data["receipts"] = valid_receipts
    pik_cloud.account_data["receipts"][0]["paid"] = 400.0
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert _owned_issues(hass, mock_config_entry) == {}
    assert account.receipts[0] is not old_receipts[0]
    assert hass.states.get(receipt_id).state == "700.0"


async def test_unload_removes_malformed_receipt_issue(
    hass, pik_cloud, mock_config_entry
) -> None:
    """Unloading the entry cleans up receipt repairs as well."""
    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    pik_cloud.account_data["receipts"][0].pop("total")
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    issues = _owned_issues(hass, mock_config_entry)
    assert len(issues) == 1
    issue_id = next(iter(issues))

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    registry = ir.async_get(hass)
    assert (DOMAIN, issue_id) not in registry.issues


async def test_attributes_expose_user_value(
    hass, pik_cloud, mock_config_entry
) -> None:
    """The attribute shows the value submitted by the user, not the current one."""
    state = await _tariff_state(hass, pik_cloud, mock_config_entry)

    assert state.attributes["value"] == 123.45
    assert state.attributes["user_value"] == 123.0
    assert state.attributes["state_class"] == "total_increasing"


async def test_entities_survive_missing_source_data(
    hass, pik_cloud, mock_config_entry, monkeypatch
) -> None:
    """A vanished account or meter yields an empty state instead of a crash."""
    await _setup_entry(hass, mock_config_entry)
    entities = mock_config_entry.runtime_data.entities

    payment = entities[PikComfortLastPaymentSensor][0]
    monkeypatch.setattr(
        PikComfortLastPaymentSensor,
        "account_object",
        property(lambda self: None),
    )
    assert payment.native_value is None
    assert payment.extra_state_attributes == {}

    receipt = entities[PikComfortLastReceiptSensor][0]
    monkeypatch.setattr(
        PikComfortLastReceiptSensor,
        "account_object",
        property(lambda self: None),
    )
    assert receipt.native_value is None
    assert receipt.extra_state_attributes == {}

    ticket = entities[PikComfortTicketSensor][0]
    monkeypatch.setattr(
        PikComfortTicketSensor,
        "_ticket_object",
        property(lambda self: None),
    )
    assert ticket.native_value is None
    assert ticket.extra_state_attributes == {}

    meter = entities[PikComfortMeterSensor][0]
    monkeypatch.setattr(
        PikComfortMeterSensor,
        "meter_object",
        property(lambda self: None),
    )
    assert meter.is_on is None
    assert meter.extra_state_attributes == {}


async def test_entity_states_are_translated(
    hass, pik_cloud, mock_config_entry
) -> None:
    """States resolve through translation_key instead of a fake device_class."""
    await _setup_entry(hass, mock_config_entry)

    registry = er.async_get(hass)
    entries = {
        item.unique_id: item
        for item in er.async_entries_for_config_entry(
            registry, mock_config_entry.entry_id
        )
    }

    expected = {
        f"{FakePikCloud.PHONE}__last_payment__account__account-0001": (
            "last_payment",
            None,
        ),
        f"{FakePikCloud.PHONE}__last_receipt__account__account-0001": (
            "last_receipt",
            "monetary",
        ),
        f"{FakePikCloud.PHONE}__ticket__ticket__ticket-0001": ("ticket", None),
        f"{FakePikCloud.PHONE}__meter__meter__meter-0001": ("meter", None),
    }

    for unique_id, (translation_key, device_class) in expected.items():
        entry = entries[unique_id]
        assert entry.translation_key == translation_key
        assert entry.original_device_class == device_class

    # A fake device class must not leak into the state attributes either.
    payment_state = hass.states.get(
        entries[
            f"{FakePikCloud.PHONE}__last_payment__account__account-0001"
        ].entity_id
    )
    meter_state = hass.states.get(
        entries[f"{FakePikCloud.PHONE}__meter__meter__meter-0001"].entity_id
    )
    assert "device_class" not in payment_state.attributes
    assert "device_class" not in meter_state.attributes

    english = await translation.async_get_translations(
        hass, "en", "entity", {"pik_comfort"}
    )
    russian = await translation.async_get_translations(
        hass, "ru", "entity", {"pik_comfort"}
    )

    assert (
        english["component.pik_comfort.entity.sensor.last_payment.state.accepted"]
        == "Accepted"
    )
    assert (
        english["component.pik_comfort.entity.binary_sensor.meter.state.on"]
        == "Readings submitted"
    )
    assert (
        russian["component.pik_comfort.entity.sensor.last_payment.state.accepted"]
        == "Принят"
    )
    assert (
        russian["component.pik_comfort.entity.binary_sensor.meter.state.off"]
        == "Показания не переданы"
    )

    # The lookup order in Home Assistant reaches the translation_key block.
    assert (
        translation.async_translate_state(
            hass, "accepted", "sensor", "pik_comfort", "last_payment", None
        )
        == "Accepted"
    )
