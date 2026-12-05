"""Device registry identities and descriptions for PIK Comfort."""

from typing import Any, Dict, Iterable, Optional

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from custom_components.pik_comfort.api import (
    PikComfortAccount,
    PikComfortBuilding,
    PikComfortPremise,
)
from custom_components.pik_comfort.const import CONF_PHONE_NUMBER, DOMAIN

# Meter type 2 is a common building meter (КПУ). Types 1, 3 and 4 belong to
# the premise: individual, apartment-wide and room meters respectively.
BUILDING_METER_TYPE = 2

PREMISE_TYPE_TITLES = {
    2: "Квартира",
    3: "Коммунальное помещение",
    4: "Нежилое помещение",
    5: "Общежитие",
    7: "Апартаменты",
    9: "Машиноместо",
    10: "Кладовая",
    11: "Служебное помещение",
}
DEFAULT_PREMISE_TITLE = "Помещение"

BUILDING_TYPE_TITLES = {
    1: "Дом",
    2: "Гараж",
    3: "Нежилое здание",
    4: "Паркинг",
    5: "Дом",
}
DEFAULT_BUILDING_TITLE = "Здание"


def account_device_identifier(
    config_entry: ConfigEntry, account_id: str
) -> tuple[str, str]:
    """Return the registry identifier of an account's main device."""
    phone_number = config_entry.data[CONF_PHONE_NUMBER]
    return (DOMAIN, f"{phone_number}|{account_id}")


def _child_device_identifier(
    config_entry: ConfigEntry, account_id: str, role: str
) -> tuple[str, str]:
    phone_number = config_entry.data[CONF_PHONE_NUMBER]
    return (DOMAIN, f"{phone_number}|{account_id}|{role}")


def premise_device_identifier(
    config_entry: ConfigEntry, account_id: str
) -> tuple[str, str]:
    """Return the registry identifier of an account's premise device."""
    return _child_device_identifier(config_entry, account_id, "premise")


def building_device_identifier(
    config_entry: ConfigEntry, account_id: str
) -> tuple[str, str]:
    """Return the registry identifier of an account's building device."""
    return _child_device_identifier(config_entry, account_id, "building")


def account_device_info(
    config_entry: ConfigEntry,
    account_id: str,
    account_object: Optional[PikComfortAccount] = None,
) -> Dict[str, Any]:
    """Describe the main device that owns account-level entities."""
    device_info: Dict[str, Any] = {
        "manufacturer": "PIK Comfort",
        "identifiers": {account_device_identifier(config_entry, account_id)},
        "model": "Account",
        "model_id": "account",
        "name": "Лицевой счёт",
    }

    if account_object is None:
        return device_info

    device_info["suggested_area"] = account_object.address

    if account_object.has_account_number and account_object.number is not None:
        device_info["name"] = f"Лицевой счёт {account_object.number}"

    return device_info


def premise_device_name(premise: PikComfortPremise) -> str:
    """Return the device name of a premise, honouring a user-defined name."""
    if premise.user_premise_name:
        return premise.user_premise_name

    title = PREMISE_TYPE_TITLES.get(premise.type_id, DEFAULT_PREMISE_TITLE)
    return f"{title} {premise.number}" if premise.number else title


def building_device_name(building: PikComfortBuilding) -> str:
    """Return the device name of a building by its cloud type."""
    return BUILDING_TYPE_TITLES.get(building.type_id, DEFAULT_BUILDING_TITLE)


def meter_device_info(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    account_id: str,
    meter_type: int,
    account_object: Optional[PikComfortAccount] = None,
) -> Dict[str, Any]:
    """Describe the premise or building device that owns a meter."""
    is_building = meter_type == BUILDING_METER_TYPE

    if is_building:
        identifier = building_device_identifier(config_entry, account_id)
        model = "Building"
        model_id = "building"
        name = DEFAULT_BUILDING_TITLE
        if account_object is not None:
            name = building_device_name(account_object.building)
    else:
        identifier = premise_device_identifier(config_entry, account_id)
        model = "Premise"
        model_id = "premise"
        name = DEFAULT_PREMISE_TITLE
        if account_object is not None:
            name = premise_device_name(account_object.premise)

    device_info: Dict[str, Any] = {
        "manufacturer": "PIK Comfort",
        "identifiers": {identifier},
        "model": model,
        "model_id": model_id,
        "name": name,
    }

    if account_object is not None:
        if is_building:
            device_info["suggested_area"] = account_object.building.address
        else:
            device_info["suggested_area"] = account_object.premise.address

    parent = dr.async_get(hass).async_get_device_by_identifier(
        account_device_identifier(config_entry, account_id),
        config_entry.entry_id,
    )
    if parent is not None:
        device_info["via_device_id"] = parent.id

    return device_info


@callback
def async_register_account_devices(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    accounts: Iterable[PikComfortAccount],
) -> None:
    """Create account devices before any child device needs their ids."""
    registry = dr.async_get(hass)
    for account in accounts:
        registry.async_get_or_create(
            config_entry_id=config_entry.entry_id,
            **account_device_info(config_entry, account.id, account),
        )


def active_device_identifiers(
    config_entry: ConfigEntry, accounts: Iterable[PikComfortAccount]
) -> set[str]:
    """Return identifiers whose devices are still present in the cloud.

    Account devices are always active. Premise and building devices are active
    only while their meter category remains. The account model retains meters
    from incomplete responses, so a malformed item does not make them stale.
    The unscoped account id protects legacy registry entries.
    """
    identifiers: set[str] = set()
    for account in accounts:
        identifiers.add(account.id)
        identifiers.add(account_device_identifier(config_entry, account.id)[1])

        for meter in account.meters:
            if meter.meter_type == BUILDING_METER_TYPE:
                identifier = building_device_identifier(config_entry, account.id)
            else:
                identifier = premise_device_identifier(config_entry, account.id)
            identifiers.add(identifier[1])

    return identifiers
