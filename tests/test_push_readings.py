"""Entity service that submits meter readings to the PIK Comfort cloud."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.pik_comfort.api import PikComfortAuthError
from custom_components.pik_comfort.const import DOMAIN

from .fake_cloud import FakePikCloud

pytestmark = pytest.mark.fake_cloud

EVENT = f"{DOMAIN}_push_readings"

METER_UNIQUE_ID = f"{FakePikCloud.PHONE}__meter__meter__meter-0001"
TARIFF_UNIQUE_ID = f"{FakePikCloud.PHONE}__meter_tariff__meter-0001__1"
LAST_PAYMENT_UNIQUE_ID = (
    f"{FakePikCloud.PHONE}__last_payment__account__account-0001"
)


async def _setup_entry(hass: HomeAssistant, entry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _entity_id(hass: HomeAssistant, entry, unique_id: str) -> str:
    """Return the entity id registered for a unique id."""
    registry = er.async_get(hass)
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.unique_id == unique_id:
            return item.entity_id
    raise AssertionError(f"entity {unique_id} is not registered")


async def _call_push_readings(
    hass: HomeAssistant, entity_id: str, **service_data: Any
) -> None:
    await hass.services.async_call(
        DOMAIN,
        "push_readings",
        {"entity_id": entity_id, **service_data},
        blocking=True,
    )


def _listen_for_events(hass: HomeAssistant) -> list[Any]:
    events: list[Any] = []
    hass.bus.async_listen(EVENT, events.append)
    return events


def _notifications(hass: HomeAssistant) -> dict[str, Any]:
    return hass.data.get("persistent_notification", {})


def _dashboard_requests(pik_cloud: FakePikCloud) -> int:
    return sum(
        request["path"] == "/api/v20/aggregate/dashboard/"
        for request in pik_cloud.requests
    )


@pytest.mark.parametrize(
    ("readings", "submitted", "event_readings"),
    [
        ({"t1": 130.0}, 130.0, {1: 130.0}),
        ("130", 130.0, {1: 130.0}),
        ([130.0], 130.0, {1: 130.0}),
    ],
    ids=["mapping", "comma-separated-string", "sequence"],
)
async def test_push_readings_submits_supported_formats(
    hass,
    pik_cloud: FakePikCloud,
    mock_config_entry,
    readings: Any,
    submitted: float,
    event_readings: dict[int, float],
) -> None:
    """The three accepted input formats reach the cloud unchanged."""
    await _setup_entry(hass, mock_config_entry)
    entity_id = _entity_id(hass, mock_config_entry, METER_UNIQUE_ID)
    events = _listen_for_events(hass)
    updates_before = _dashboard_requests(pik_cloud)

    await _call_push_readings(hass, entity_id, readings=readings)

    assert pik_cloud.readings_requests == [
        [
            {
                "value": submitted,
                "tariff_type": 1,
                "meter": "meter-0001",
                "meter_reading_uid": "meter-00011",
            }
        ]
    ]

    assert len(events) == 1
    event_data = events[0].data
    assert event_data["entity_id"] == entity_id
    assert event_data["meter_id"] == "meter-0001"
    assert event_data["meter_type"] == "meter"
    assert event_data["meter_number"] == "00000001"
    assert event_data["readings"] == event_readings
    assert event_data["success"] is True
    assert event_data["comment"] == "Indications submitted successfully"

    # The service requests a fresh pass after the server data changed.
    assert _dashboard_requests(pik_cloud) > updates_before


async def test_push_readings_incremental_adds_the_previous_value(
    hass, pik_cloud: FakePikCloud, mock_config_entry
) -> None:
    """Incremental readings are added to the known value or user value."""
    await _setup_entry(hass, mock_config_entry)
    entity_id = _entity_id(hass, mock_config_entry, METER_UNIQUE_ID)
    events = _listen_for_events(hass)

    await _call_push_readings(
        hass, entity_id, readings={"t1": 10.0}, incremental=True
    )

    # The fixture has value=123.45 and user_value=123.0, so the larger one wins.
    [submitted] = pik_cloud.readings_requests[0]
    assert submitted["value"] == pytest.approx(133.45)
    assert events[0].data["readings"] == {1: pytest.approx(133.45)}
    assert events[0].data["success"] is True


async def test_push_readings_unknown_tariff_reports_failure(
    hass, pik_cloud: FakePikCloud, mock_config_entry
) -> None:
    """A reading for a zone the meter does not have fails before any request."""
    await _setup_entry(hass, mock_config_entry)
    entity_id = _entity_id(hass, mock_config_entry, METER_UNIQUE_ID)
    events = _listen_for_events(hass)

    with pytest.raises(ValueError, match="does not exist"):
        await _call_push_readings(hass, entity_id, readings={"t2": 10.0})

    await hass.async_block_till_done()

    assert pik_cloud.readings_requests == []
    assert len(events) == 1
    event_data = events[0].data
    assert event_data["success"] is False
    assert event_data["comment"].startswith("Unknown error: ValueError")


async def test_push_readings_auth_error_is_reported(
    hass, pik_cloud: FakePikCloud, mock_config_entry
) -> None:
    """An expired token is reported as an API error in the event."""
    await _setup_entry(hass, mock_config_entry)
    entity_id = _entity_id(hass, mock_config_entry, METER_UNIQUE_ID)
    events = _listen_for_events(hass)
    pik_cloud.token_invalidated = True

    with pytest.raises(PikComfortAuthError):
        await _call_push_readings(hass, entity_id, readings={"t1": 130.0})

    await hass.async_block_till_done()

    assert len(events) == 1
    event_data = events[0].data
    assert event_data["success"] is False
    assert event_data["comment"].startswith("API error: ")


async def test_push_readings_creates_notification_when_requested(
    hass, pik_cloud: FakePikCloud, mock_config_entry
) -> None:
    """The notification flag creates a persistent notification."""
    await _setup_entry(hass, mock_config_entry)
    entity_id = _entity_id(hass, mock_config_entry, METER_UNIQUE_ID)

    await _call_push_readings(
        hass, entity_id, readings={"t1": 130.0}, notification=True
    )
    await hass.async_block_till_done()

    notifications = _notifications(hass)
    assert "pik_comfort_push_readings_00000001" in notifications
    notification = notifications["pik_comfort_push_readings_00000001"]
    assert notification["title"] == "Передача показаний - №00000001"
    assert notification["message"] == "Indications submitted successfully"


async def test_push_readings_is_silent_by_default(
    hass, pik_cloud: FakePikCloud, mock_config_entry
) -> None:
    """Without the notification flag no persistent notification is created."""
    await _setup_entry(hass, mock_config_entry)
    entity_id = _entity_id(hass, mock_config_entry, METER_UNIQUE_ID)

    await _call_push_readings(hass, entity_id, readings={"t1": 130.0})
    await hass.async_block_till_done()

    assert _notifications(hass) == {}


async def test_push_readings_refreshes_the_meter_state(
    hass, pik_cloud: FakePikCloud, mock_config_entry
) -> None:
    """A submitted reading is visible after the forced refresh."""
    await _setup_entry(hass, mock_config_entry)
    meter_entity_id = _entity_id(hass, mock_config_entry, METER_UNIQUE_ID)
    tariff_entity_id = _entity_id(hass, mock_config_entry, TARIFF_UNIQUE_ID)

    assert hass.states.get(tariff_entity_id).state == "123.45"

    await _call_push_readings(hass, meter_entity_id, readings={"t1": 130.0})
    await hass.async_block_till_done()

    assert pik_cloud.account_data["meters"][0]["tariffs"][0]["value"] == 130.0
    assert hass.states.get(tariff_entity_id).state == "130.0"


async def test_coordinator_refresh_updates_notifications_and_insurance(
    hass, pik_cloud: FakePikCloud, mock_config_entry
) -> None:
    """Optional account sections follow the server across refreshes."""
    await _setup_entry(hass, mock_config_entry)
    account = mock_config_entry.runtime_data.api_object.info.accounts[0]

    assert account.notifications == pik_cloud.account_data["notifications"]
    assert account.insurance == pik_cloud.account_data["insurance"]

    pik_cloud.account_data["notifications"][0]["title"] = "Updated notification"
    pik_cloud.account_data["insurance"]["is_paid"] = False
    await mock_config_entry.runtime_data.coordinator.async_update(force=True)
    await hass.async_block_till_done()

    assert account.notifications[0]["title"] == "Updated notification"
    assert account.insurance["is_paid"] is False

    pik_cloud.account_data["notifications"] = []
    pik_cloud.account_data["insurance"] = None
    await mock_config_entry.runtime_data.coordinator.async_update(force=True)
    await hass.async_block_till_done()

    assert account.notifications == []
    assert account.insurance is None


async def test_coordinator_refresh_updates_the_last_payment(
    hass, pik_cloud: FakePikCloud, mock_config_entry
) -> None:
    """Payments changed on the server are visible after a refresh."""
    await _setup_entry(hass, mock_config_entry)
    payment_entity_id = _entity_id(
        hass, mock_config_entry, LAST_PAYMENT_UNIQUE_ID
    )

    assert hass.states.get(payment_entity_id).state == "accepted"

    pik_cloud.account_data["payments"][0]["status"] = 3
    await mock_config_entry.runtime_data.coordinator.async_update(force=True)
    await hass.async_block_till_done()

    assert hass.states.get(payment_entity_id).state == "declined"


async def test_last_payment_exposes_details_as_attributes(
    hass, pik_cloud: FakePikCloud, mock_config_entry
) -> None:
    """The last payment entity publishes the payment details as attributes."""
    await _setup_entry(hass, mock_config_entry)
    payment_entity_id = _entity_id(
        hass, mock_config_entry, LAST_PAYMENT_UNIQUE_ID
    )

    attributes = hass.states.get(payment_entity_id).attributes

    assert attributes["amount"] == 500.0
    assert attributes["status_id"] == 2
    assert attributes["check_url"] == "https://example.invalid/check/0001"
    assert attributes["account_number"] == "000000001"
    assert attributes["account_type"] == "account"
