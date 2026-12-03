import asyncio
import logging
from itertools import chain
from typing import Any, Dict, List, Mapping, Optional, Type, TypeVar, final

from homeassistant.components.sensor import SensorStateClass, SensorEntity, SensorDeviceClass
from homeassistant.const import ATTR_ATTRIBUTION
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_platform

from custom_components.pik_comfort._base import (
    BasePikComfortEntity,
    async_setup_entry_for_platforms,
)
from custom_components.pik_comfort.api import (
    PaymentStatus,
    PikComfortAPI,
    PikComfortTicket,
    TicketStatus,
    PikComfortMeter,
    Tariff,
    MeterResourceType,

)
from custom_components.pik_comfort.const import ATTRIBUTION
from custom_components.pik_comfort.issues import (
    async_reconcile_malformed_meter_issues,
    async_reconcile_unknown_unit_issues,
)
from custom_components.pik_comfort.runtime import PikComfortConfigEntry
from custom_components.pik_comfort.units import unit_details

_TBasePikComfortEntity = TypeVar("_TBasePikComfortEntity", bound=BasePikComfortEntity)


async def async_process_update(
        hass: HomeAssistant,
        config_entry: PikComfortConfigEntry,
        platform: entity_platform.EntityPlatform,
) -> None:
    api_object: PikComfortAPI = config_entry.runtime_data.api_object

    new_entities = []
    remove_tasks = []
    unknown_unit_meters = []
    meter_failures = []

    # Retrieve entities with their types
    entities: Dict[
        Type[_TBasePikComfortEntity], List[_TBasePikComfortEntity]
    ] = config_entry.runtime_data.entities

    last_payment_entities = entities.get(PikComfortLastPaymentSensor, [])
    old_last_payment_entities = list(last_payment_entities)

    last_receipt_entities = entities.get(PikComfortLastReceiptSensor, [])
    old_last_receipt_entities = list(last_receipt_entities)

    ticket_entities = entities.get(PikComfortTicketSensor, [])
    old_ticket_entities = list(ticket_entities)

    tariff_entities = entities.get(PikComfortMeterTariffSensor, [])
    old_tariff_entities = list(tariff_entities)

    info = api_object.info
    if info is None:
        # Keep the existing entities instead of removing all of them: a
        # missing snapshot is not evidence that accounts disappeared.
        _LOGGER.warning("Account data is not available, skipping entity sync")
        return

    # Process accounts
    for account in info.accounts:
        meter_failures.extend(account.meter_failures.values())

        # Process last payment per account
        account_key = (account.type, account.id)
        existing_entity = None

        for entity in last_payment_entities:
            if (entity.account_type, entity.account_id) == account_key:
                existing_entity = entity
                old_last_payment_entities.remove(entity)
                break

        if existing_entity is None:
            new_entities.append(
                PikComfortLastPaymentSensor(config_entry, *account_key)
            )
        else:
            existing_entity.async_schedule_update_ha_state(force_refresh=False)

        # Process last receipt per account
        # key is the same
        existing_entity = None
        for entity in last_receipt_entities:
            if (entity.account_type, entity.account_id) == account_key:
                existing_entity = entity
                old_last_receipt_entities.remove(entity)
                break

        if existing_entity is None:
            new_entities.append(
                PikComfortLastReceiptSensor(config_entry, *account_key)
            )
        else:
            existing_entity.async_schedule_update_ha_state(force_refresh=False)

        # Process tickets per account
        for ticket in account.tickets:
            ticket_key = (ticket.type, ticket.id)
            existing_entity = None

            for entity in ticket_entities:
                if (entity.ticket_type, entity.ticket_id) == ticket_key:
                    existing_entity = entity
                    old_ticket_entities.remove(existing_entity)
                    break

            if existing_entity is None:
                new_entities.append(
                    PikComfortTicketSensor(config_entry, *account_key, *ticket_key)
                )
            else:
                existing_entity.async_schedule_update_ha_state(force_refresh=False)

        # Process meters
        for meter in account.meters:
            if (
                account.meter_failure(meter.type, meter.id) is None
                and unit_details(meter.unit_name) is None
            ):
                unknown_unit_meters.append(meter)

            for tariff in meter.tariffs:
                tariff_key = (meter.id, tariff.type)
                existing_entity = None
                for entity in tariff_entities:
                    if (entity.meter_id, entity.tariff_type) == tariff_key:
                        existing_entity = entity
                        old_tariff_entities.remove(existing_entity)
                        break
                if existing_entity is None:
                    new_entities.append(
                        PikComfortMeterTariffSensor(config_entry,
                                                    account.type, account.id, *tariff_key)
                    )
                else:
                    existing_entity.async_schedule_update_ha_state(
                        force_refresh=False)

    async_reconcile_malformed_meter_issues(
        hass, config_entry, meter_failures
    )
    async_reconcile_unknown_unit_issues(
        hass, config_entry, unknown_unit_meters
    )

    for entity in chain(
            old_ticket_entities,
            old_last_payment_entities,
            old_last_receipt_entities,
            old_tariff_entities,
    ):
        _LOGGER.debug(f"Scheduling entity {entity} for removal")
        remove_tasks.append(hass.async_create_task(entity.async_remove()))

    if new_entities:
        # Await the real platform coroutine so reconciliation cannot finish
        # while newly discovered entities are still being added. Home
        # Assistant handles per-entity addition failures internally; its
        # public API does not return a per-entity result.
        await platform.async_add_entities(new_entities, False)

    if remove_tasks:
        try:
            await asyncio.wait(remove_tasks, return_when=asyncio.ALL_COMPLETED)
        except asyncio.CancelledError:
            # Reconcile was cancelled during config entry teardown; do not let
            # entity removal continue in the background.
            for task in remove_tasks:
                task.cancel()
            await asyncio.gather(*remove_tasks, return_exceptions=True)
            raise

        # ``asyncio.wait`` only waits for the removals; it does not surface
        # their failures. Retrieve every result before raising so no task
        # exception is left unobserved and a failed removal fails the update.
        removal_errors = [
            task.exception() for task in remove_tasks if not task.cancelled()
        ]
        for error in removal_errors:
            if error is not None:
                raise error


async def async_setup_entry(
        hass: HomeAssistant, config_entry: PikComfortConfigEntry, async_add_entities
) -> bool:
    # Capture the platform while Home Assistant's setup context provides it;
    # later reconciliation runs outside that context.
    platform = entity_platform.async_get_current_platform()

    async def _async_process_update() -> None:
        return await async_process_update(hass, config_entry, platform)

    await async_setup_entry_for_platforms(hass, config_entry, _async_process_update)

    return True


_LOGGER = logging.getLogger(__name__)


class PikComfortLastPaymentSensor(SensorEntity, BasePikComfortEntity):
    _attr_translation_key = "last_payment"

    @property
    def icon(self) -> str:
        account_object = self.account_object

        if account_object is not None:
            last_payment = account_object.last_payment

            if last_payment is not None:
                if last_payment.status == PaymentStatus.ACCEPTED:
                    return "mdi:cash-check"
                elif last_payment.status == PaymentStatus.DECLINED:
                    return "mdi:cash-remove"

        return "mdi:cash"

    @property
    def name(self) -> str:
        account_object = self.account_object
        if account_object is None:
            account_id = self.account_id

        else:
            account_id = (
                    account_object.number
                    or account_object.premise_number
                    or account_object.id
            )

        return f"Last Payment {account_id}"

    @property
    def unique_id(self) -> str:
        return f"{self.unique_id_prefix}last_payment__{self.account_type}__{self.account_id}"

    @property
    def available(self) -> bool:
        account_object = self.account_object
        return bool(
            self.coordinator.last_update_success
            and account_object
            and account_object.last_payment
        )

    @property
    def native_value(self) -> Optional[str]:
        account_object = self.account_object
        last_payment = (
            account_object.last_payment if account_object is not None else None
        )
        if last_payment is None:
            return None

        return last_payment.status.name.lower()

    @property
    def extra_state_attributes(self) -> Mapping[str, Any]:
        account_object = self.account_object
        last_payment = (
            account_object.last_payment if account_object is not None else None
        )

        if account_object is None or last_payment is None:
            return {}

        return {
            "amount": last_payment.amount,
            "status_id": last_payment.status_id,
            "check_url": last_payment.check_url,
            "bank_id": last_payment.bank_id,
            "timestamp": last_payment.timestamp.isoformat(),
            "payment_type": last_payment.payment_type,
            "source_name": last_payment.source_name,
            "id": last_payment.id,
            "type": last_payment.type,
            "account_id": account_object.id,
            "account_type": account_object.type,
            "account_number": account_object.number,
            ATTR_ATTRIBUTION: ATTRIBUTION,
        }


class PikComfortTicketSensor(SensorEntity, BasePikComfortEntity):
    _attr_translation_key = "ticket"

    def __init__(
            self,
            config_entry: PikComfortConfigEntry,
            account_type: str,
            account_id: str,
            ticket_type: str,
            ticket_id: str,
    ) -> None:
        SensorEntity.__init__(self)
        BasePikComfortEntity.__init__(self, config_entry, account_type, account_id)

        self.ticket_type: str = ticket_type
        self.ticket_id: str = ticket_id

    @property
    def _ticket_object(self) -> Optional[PikComfortTicket]:
        info = self.api_object.info
        if not info:
            return None

        key = (self.ticket_type, self.ticket_id)
        for account in info.accounts:
            for ticket in account.tickets:
                if (ticket.type, ticket.id) == key:
                    return ticket

        return None

    @property
    def unique_id(self) -> str:
        return f"{self.unique_id_prefix}ticket__{self.ticket_type}__{self.ticket_id}"

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success and bool(self._ticket_object)

    @property
    def icon(self) -> str:
        ticket_object = self._ticket_object

        suffix = ""
        if ticket_object is not None:
            if ticket_object.is_viewed:
                suffix = "-outline"

            status = ticket_object.status
            if status == TicketStatus.RECEIVED:
                return "mdi:comment-processing" + suffix
            elif status == TicketStatus.DENIED:
                return "mdi:comment-remove" + suffix
            elif status == TicketStatus.PROCESSING:
                return "mdi:comment-arrow-right" + suffix
            elif status == TicketStatus.COMPLETED:
                return "mdi:comment-check" + suffix
            elif status == TicketStatus.UNKNOWN:
                return "mdi:comment-question" + suffix

        return "mdi:chat" + suffix

    @property
    def name(self) -> str:
        ticket_object = self._ticket_object
        ticket_id = self.ticket_id if ticket_object is None else ticket_object.number
        return f"Ticket №{ticket_id}"

    @property
    def native_value(self) -> Optional[str]:
        ticket_object = self._ticket_object

        if ticket_object is None:
            return None

        return ticket_object.status.name.lower()

    @property
    def extra_state_attributes(self) -> Mapping[str, Any]:
        ticket_object = self._ticket_object

        if ticket_object is None:
            return {}

        account_object = self.account_object
        if account_object is None:
            return {}

        return {
            "number": ticket_object.number,
            "description": ticket_object.description,
            "created": ticket_object.created.isoformat(),
            "updated": ticket_object.updated.isoformat(),
            "last_status_changed": ticket_object.last_status_changed.isoformat(),
            "is_viewed": ticket_object.is_viewed,
            "is_commentable": ticket_object.is_commentable,
            "is_liked": ticket_object.is_liked,
            "comments_count": len(ticket_object.comments),
            "attachments_count": len(ticket_object.attachments),
            "id": ticket_object.id,
            "type": ticket_object.type,
            "account_id": account_object.id,
            "account_type": account_object.type,
            "account_number": account_object.number,
            ATTR_ATTRIBUTION: ATTRIBUTION,
        }


class PikComfortLastReceiptSensor(SensorEntity, BasePikComfortEntity):
    _attr_translation_key = "last_receipt"

    @property
    def icon(self) -> str:
        account_object = self.account_object

        if account_object is not None:
            last_receipt = account_object.last_receipt

            if last_receipt is not None:
                if (last_receipt.paid or 0.0) >= last_receipt.total:
                    return "mdi:text-box-check"

        return "mdi:text-box"


    @property
    def name(self) -> str:
        account_object = self.account_object
        if account_object is None:
            return f"Last Receipt {self.account_id}"

        account_id = (
                account_object.number or account_object.premise_number or account_object.id
        )
        return f"Last Receipt {account_id}"

    @property
    def unique_id(self) -> str:
        return f"{self.unique_id_prefix}last_receipt__{self.account_type}__{self.account_id}"

    @property
    def available(self) -> bool:
        account_object = self.account_object
        return bool(
            self.coordinator.last_update_success
            and account_object
            and account_object.last_receipt
        )

    @property
    def native_value(self) -> float | None:
        account_object = self.account_object
        last_receipt = (
            account_object.last_receipt if account_object is not None else None
        )

        if last_receipt is None:
            return None

        return last_receipt.total - (last_receipt.paid or 0.0)

    @property
    def device_class(self) -> str:
        return SensorDeviceClass.MONETARY

    @property
    def extra_state_attributes(self) -> Mapping[str, Any]:
        account_object = self.account_object
        last_receipt = (
            account_object.last_receipt if account_object is not None else None
        )

        if account_object is None or last_receipt is None:
            return {}

        return {
            "type": last_receipt.type,
            "period": last_receipt.period.isoformat(),
            "charge": last_receipt.charge,
            "corrections": last_receipt.corrections,
            "payment": last_receipt.payment,
            "initial": last_receipt.initial,
            "subsidy": last_receipt.subsidy,
            "total": last_receipt.total,
            "penalty": last_receipt.penalty,
            # "contents": last_receipt.contents,
            "paid": last_receipt.paid or 0.0,
            "debt": last_receipt.debt or 0.0,
            "account_id": account_object.id,
            "account_type": account_object.type,
            "account_number": account_object.number,
            ATTR_ATTRIBUTION: ATTRIBUTION,
        }


class PikComfortMeterTariffSensor(SensorEntity, BasePikComfortEntity):
    def __init__(
            self,
            config_entry: PikComfortConfigEntry,
            account_type: str,
            account_id: str,
            meter_id: str,
            tariff_type: int,
    ) -> None:
        SensorEntity.__init__(self)
        BasePikComfortEntity.__init__(self, config_entry, account_type, account_id)
        self.meter_id: str = meter_id
        self.tariff_type: int = tariff_type

    @property
    def meter_object(self) -> Optional[PikComfortMeter]:
        info = self.api_object.info

        if info is None:
            return None

        key = self.meter_id
        for account in info.accounts:
            for meter in account.meters:
                if meter.id == key:
                    return meter

        return None

    @property
    def tariff_object(self) -> Optional[Tariff]:
        meter = self.meter_object
        if meter is None:
            return None

        for tariff in meter.tariffs:
            if tariff.type == self.tariff_type:
                return tariff
        return None

    @property
    @final
    def icon(self) -> str:
        meter = self.meter_object
        if meter is None:
            return "mdi:counter"

        rt = meter.resource_type
        if rt == MeterResourceType.COLD_WATER:
            return "mdi:water-outline"
        elif rt == MeterResourceType.HOT_WATER:
            return "mdi:water"
        elif rt == MeterResourceType.ELECTRICITY:
            return "mdi:meter-electric"
        elif rt == MeterResourceType.HEATING:
            return "mdi:heating-coil"
        return "mdi:counter"

    @property
    @final
    def native_unit_of_measurement(self) -> Optional[str]:
        meter = self.meter_object
        if meter is None:
            return None

        details = unit_details(meter.unit_name)
        return details["unit"] if details is not None else None

    @property
    @final
    def name(self) -> str:
        meter = self.meter_object
        if meter is None:
            return f"Meter {self.meter_id}"

        rt = meter.resource_type
        base_name = f"{rt.name.lower()} #{meter.factory_number}" if meter.factory_number is not None else rt.name.lower()
        if rt == MeterResourceType.ELECTRICITY:
            tariff = self.tariff_object
            if tariff is not None:
                tt = tariff.tariff_type
                return f'{base_name} ({tt.name.lower().replace(" ", "")})'
        return base_name

    @property
    @final
    def unique_id(self) -> str:
        return f"{self.unique_id_prefix}meter_tariff__{self.meter_id}__{self.tariff_type}"

    @property
    @final
    def available(self) -> bool:
        meter = self.meter_object
        return (
            self.coordinator.last_update_success
            and meter is not None
            and self.tariff_object is not None
            and self.meter_failure_for(meter.type, meter.id) is None
            and unit_details(meter.unit_name) is not None
        )

    @property
    @final
    def native_value(self) -> Optional[float]:
        meter = self.meter_object
        tariff = self.tariff_object
        if meter is None or tariff is None or tariff.value is None:
            return None
        if self.meter_failure_for(meter.type, meter.id) is not None:
            return None

        details = unit_details(meter.unit_name)
        if details is None:
            return None

        return tariff.value * details["scale"]

    @property
    @final
    def device_class(self) -> Optional[SensorDeviceClass]:
        meter = self.meter_object
        if meter is None:
            return None

        types = {
            MeterResourceType.COLD_WATER: SensorDeviceClass.WATER,
            MeterResourceType.HOT_WATER: SensorDeviceClass.WATER,
            MeterResourceType.ELECTRICITY: SensorDeviceClass.ENERGY,
            MeterResourceType.HEATING: SensorDeviceClass.ENERGY,
        }
        return types.get(meter.resource_type)

    @property
    @final
    def state_class(self):
        return SensorStateClass.TOTAL_INCREASING

    @property
    @final
    def extra_state_attributes(self) -> Mapping[str, Any]:
        meter = self.meter_object
        tariff = self.tariff_object

        if (
            meter is None
            or tariff is None
            or self.meter_failure_for(meter.type, meter.id) is not None
            or unit_details(meter.unit_name) is None
        ):
            return {}

        return {
            "type": tariff.type,
            "value": tariff.value,
            "user_value": tariff.user_value,
            "user_value_created": tariff.user_value_created,
            "user_value_updated": tariff.user_value_updated
        }
