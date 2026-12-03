import asyncio
import logging
from typing import Any, Dict, Final, Mapping, Optional, Union, final

import voluptuous as vol
from homeassistant.components import persistent_notification
from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_platform

from custom_components.pik_comfort._base import (
    BasePikComfortEntity,
    async_setup_entry_for_platforms,
)
from custom_components.pik_comfort.api import (
    MeterResourceType,
    PikComfortAPI,
    PikComfortException,
    PikComfortMeter,
)
from custom_components.pik_comfort.const import (
    ATTR_COMMENT,
    ATTR_IGNORE_READINGS,
    ATTR_INCREMENTAL,
    ATTR_NOTIFICATION,
    ATTR_READINGS,
    ATTR_SUCCESS,
    DOMAIN,
)
from custom_components.pik_comfort.runtime import PikComfortConfigEntry
from custom_components.pik_comfort.units import unit_details

_LOGGER = logging.getLogger(__name__)


INDICATIONS_MAPPING_SCHEMA = vol.Schema(
    {
        vol.Required(vol.Match(r"t\d+")): cv.positive_float,
    }
)

INDICATIONS_SEQUENCE_SCHEMA = vol.All(
    vol.Any(vol.All(cv.positive_float, cv.ensure_list), [cv.positive_float]),
    lambda x: dict(map(lambda y: ("t" + str(y[0]), y[1]), enumerate(x, start=1))),
)

SERVICE_PUSH_READINGS: Final = "push_readings"
SERVICE_PUSH_READINGS_SCHEMA = cv.make_entity_service_schema({
    vol.Required(ATTR_READINGS): vol.Any(
        vol.All(
            cv.string,
            lambda x: list(map(str.strip, x.split(","))),
            INDICATIONS_SEQUENCE_SCHEMA,
        ),
        INDICATIONS_MAPPING_SCHEMA,
        INDICATIONS_SEQUENCE_SCHEMA,
    ),
    vol.Optional(ATTR_IGNORE_READINGS, default=False): cv.boolean,
    vol.Optional(ATTR_INCREMENTAL, default=False): cv.boolean,
    vol.Optional(ATTR_NOTIFICATION, default=False): cv.boolean,
})


async def async_process_update(
    hass: HomeAssistant,
    config_entry: PikComfortConfigEntry,
    platform: entity_platform.EntityPlatform,
) -> None:
    api_object: PikComfortAPI = config_entry.runtime_data.api_object
    entities = config_entry.runtime_data.entities

    new_entities = []
    remove_tasks = []

    meter_entities = entities.get(PikComfortMeterSensor, [])
    old_meter_entities = list(meter_entities)

    info = api_object.info
    if info is None:
        # Keep the existing entities instead of removing all of them: a
        # missing snapshot is not evidence that accounts disappeared.
        _LOGGER.warning("Account data is not available, skipping entity sync")
        return

    # Process accounts
    for account in info.accounts:
        account_key = (account.type, account.id)

        # Process meters per account
        for meter in account.meters:
            meter_key = (meter.type, meter.id)
            existing_entity = None

            for entity in meter_entities:
                if (entity.meter_type, entity.meter_id) == meter_key:
                    existing_entity = entity
                    old_meter_entities.remove(existing_entity)
                    break

            if existing_entity is None:
                new_entities.append(
                    PikComfortMeterSensor(config_entry, *account_key, *meter_key)
                )
            else:
                existing_entity.async_schedule_update_ha_state(force_refresh=False)

    for entity in old_meter_entities:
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


class PikComfortMeterSensor(BasePikComfortEntity, BinarySensorEntity):
    _attr_translation_key = "meter"

    def __init__(
        self,
        config_entry: PikComfortConfigEntry,
        account_type: str,
        account_id: str,
        meter_type: str,
        meter_id: str,
    ) -> None:
        BasePikComfortEntity.__init__(self, config_entry, account_type, account_id)
        BinarySensorEntity.__init__(self)

        self.meter_type: str = meter_type
        self.meter_id: str = meter_id

    @property
    @final
    def meter_object(self) -> Optional[PikComfortMeter]:
        info = self.api_object.info

        if info is None:
            return None

        key = (self.meter_type, self.meter_id)
        for account in info.accounts:
            for meter in account.meters:
                if (meter.type, meter.id) == key:
                    return meter

        return None

    @property
    def available(self) -> bool:
        meter_object = self.meter_object
        return (
            self.coordinator.last_update_success
            and meter_object is not None
            and self.meter_failure_for(meter_object.type, meter_object.id)
            is None
        )

    @property
    @final
    def name(self) -> str:
        meter_object = self.meter_object

        if meter_object is None:
            return f"Meter {self.meter_id}"

        if meter_object.meter_type == MeterResourceType.UNKNOWN:
            type_suffix = "Unknown Type"
        else:
            type_suffix = meter_object.resource_type.name.replace("_", " ").title()

        meter_name = meter_object.user_meter_name
        if not meter_name:
            meter_name = f"№ {meter_object.factory_number}"

        return f"{meter_name} ({type_suffix})"

    @property
    @final
    def icon(self) -> str:
        return "mdi:counter"

    @property
    @final
    def unique_id(self) -> str:
        return self.unique_id_prefix + "meter__" + self.meter_type + "__" + self.meter_id

    # @property
    # def unit_of_measurement(self) -> str:
    #     return self._meter_object.unit_name

    @property
    @final
    def is_on(self) -> bool | None:
        meter_object = self.meter_object
        if meter_object is None:
            return None
        if self.meter_failure_for(meter_object.type, meter_object.id) is not None:
            return None
        return meter_object.is_auto or meter_object.has_user_readings

    @property
    @final
    def extra_state_attributes(self) -> Mapping[str, Any]:
        meter_object = self.meter_object
        if meter_object is None:
            return {}

        failure = self.meter_failure_for(meter_object.type, meter_object.id)
        attributes = {
            "has_user_readings": meter_object.has_user_readings,
            "factory_number": meter_object.factory_number,
            "resource_type_id": meter_object.resource_type_id,
            "resource_type": meter_object.resource_type.name.lower(),
        }

        if failure is None and unit_details(meter_object.unit_name) is not None:
            for tariff in sorted(meter_object.tariffs, key=lambda x: x.type):
                for key, value in {
                    "value": tariff.value,
                    "monthly_average": tariff.average_in_month,
                    "submitted_value": tariff.user_value,
                    "submitted_at": (
                        tariff.user_value_updated.isoformat()
                        if tariff.user_value_updated
                        else None
                    ),
                }.items():
                    attributes[f"tariff_{tariff.type}_{key}"] = value

        attributes.update(
            {
                "is_auto": meter_object.is_auto,
                "is_individual": meter_object.is_individual,
                "unit_name": meter_object.unit_name,
                "last_period": meter_object.last_period,
                "checkup_status": meter_object.recalibration_status,
                "checkup_date": (
                    meter_object.date_next_recalibration.isoformat()
                    if meter_object.date_next_recalibration
                    else None
                ),
            }
        )

        return attributes

    @staticmethod
    def get_submit_call_args(
        meter_object: PikComfortMeter, call_data: Mapping
    ) -> Dict[int, float]:
        indications: Mapping[str, Union[int, float]] = call_data[ATTR_READINGS]
        meter_tariffs = meter_object.tariffs
        is_incremental = call_data[ATTR_INCREMENTAL]

        submit_call_args = {}

        for zone_id, new_value in indications.items():
            tariff_type = int(zone_id[1:])
            existing_tariff = None
            for tariff in meter_tariffs:
                if tariff.type == tariff_type:
                    existing_tariff = tariff
                    break

            if existing_tariff is None:
                raise ValueError(f"meter zone {zone_id} does not exist")

            if is_incremental:
                new_value += max(
                    existing_tariff.value or 0.0, existing_tariff.user_value or 0.0
                )

            submit_call_args[tariff_type] = float(new_value)

        return submit_call_args

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        meter_object = self.meter_object

        if meter_object is not None and not meter_object.is_auto:
            self.platform.async_register_entity_service(
                SERVICE_PUSH_READINGS,
                SERVICE_PUSH_READINGS_SCHEMA,
                "async_service_push_readings",
            )

    def _fire_callback_event(
        self,
        call_data: Mapping[str, Any],
        event_data: Mapping[str, Any],
        event_id: str,
        title: str,
    ):
        meter = self.meter_object
        hass = self.hass

        comment = event_data.get(ATTR_COMMENT)
        message = "Response comment not provided" if comment is None else str(comment)
        meter_number = "<unavailable>" if meter is None else meter.factory_number

        event_data = {
            ATTR_ENTITY_ID: self.entity_id,
            "meter_id": self.meter_id,
            "meter_type": self.meter_type,
            "meter_number": None if meter is None else meter.factory_number,
            "call_params": dict(call_data),
            ATTR_SUCCESS: False,
            ATTR_COMMENT: None,
            **event_data,
        }

        _LOGGER.debug("Firing event '%s' with post_fields: %s" % (event_id, event_data))

        hass.bus.async_fire(event_type=event_id, event_data=event_data)

        notification_content: bool = call_data.get(ATTR_NOTIFICATION, False)

        if notification_content:
            persistent_notification.async_create(
                hass,
                message,
                title + " - №" + meter_number,
                event_id + "_" + meter_number,
            )

    async def async_service_push_readings(self, **call_data):
        """
        Push indications entity service.
        :param call_data: Parameters for service call
        :return:
        """
        log_prefix = f"[{self.entity_id}]"
        _LOGGER.debug(log_prefix + " Начало обработки передачи показаний")

        meter_object = self.meter_object
        event_data = {ATTR_READINGS: None}

        try:
            if meter_object is None:
                raise Exception("Meter is unavailable")

            submit_call_args = self.get_submit_call_args(meter_object, call_data)

            event_data[ATTR_READINGS] = submit_call_args

            await meter_object.async_submit_readings(submit_call_args)

        except PikComfortException as e:
            event_data[ATTR_COMMENT] = "API error: %s" % e
            raise

        except BaseException as e:
            event_data[ATTR_COMMENT] = "Unknown error: %r" % e
            _LOGGER.error(event_data[ATTR_COMMENT])
            raise

        else:
            event_data[ATTR_COMMENT] = "Indications submitted successfully"
            event_data[ATTR_SUCCESS] = True
            # The server data changed, so a running update is not enough: wait
            # for it and request one more pass before reporting success.
            await self.coordinator.async_update(force=True)

        finally:
            self._fire_callback_event(
                call_data,
                event_data,
                DOMAIN + "_" + SERVICE_PUSH_READINGS,
                "Передача показаний",
            )

            _LOGGER.info(log_prefix + "End handling readings submission")
