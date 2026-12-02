"""Meter tariff sensor behaviour against the fake cloud."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import translation

from .fake_cloud import FakePikCloud

from custom_components.pik_comfort.binary_sensor import PikComfortMeterSensor
from custom_components.pik_comfort.sensor import (
    PikComfortLastPaymentSensor,
    PikComfortLastReceiptSensor,
    PikComfortTicketSensor,
)

pytestmark = pytest.mark.fake_cloud

TARIFF_UNIQUE_ID = f"{FakePikCloud.PHONE}__meter_tariff__meter-0001__1"


async def _setup_entry(hass: HomeAssistant, entry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _entity_id(hass: HomeAssistant, entry) -> str:
    registry = er.async_get(hass)
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.unique_id == TARIFF_UNIQUE_ID:
            return item.entity_id
    raise AssertionError(f"{TARIFF_UNIQUE_ID} is not registered")


def _set_tariff(pik_cloud: FakePikCloud, **changes) -> None:
    pik_cloud.account_data["meters"][0]["tariffs"][0].update(changes)


async def _tariff_state(hass, pik_cloud, entry):
    await _setup_entry(hass, entry)
    return hass.states.get(_entity_id(hass, entry))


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


async def test_unknown_unit_is_passed_through(
    hass, pik_cloud, mock_config_entry
) -> None:
    """An unfamiliar unit does not break the state update."""
    pik_cloud.account_data["meters"][0]["unit_name"] = "ГДж"
    _set_tariff(pik_cloud, value=5.0)

    state = await _tariff_state(hass, pik_cloud, mock_config_entry)

    assert state.state == "5.0"
    assert state.attributes["unit_of_measurement"] == "ГДж"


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
