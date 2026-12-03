import asyncio
import logging
from abc import ABC, abstractmethod
from functools import partial
from typing import Any, Awaitable, Callable, Dict, Iterable, Optional

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_platform
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.update_coordinator import CoordinatorEntity, UpdateFailed

from custom_components.pik_comfort.const import (
    CONF_PHONE_NUMBER,
    DOMAIN,
    SUPPORTED_PLATFORMS,
)
from custom_components.pik_comfort.runtime import PikComfortConfigEntry
from custom_components.pik_comfort.api import (
    MeterFailure,
    PikComfortAPI,
    PikComfortAccount,
    TicketFailure,
)
from custom_components.pik_comfort.coordinator import PikComfortCoordinator

_LOGGER = logging.getLogger(__name__)


class BasePikComfortEntity(CoordinatorEntity[PikComfortCoordinator], ABC):
    def __init__(
        self, config_entry: PikComfortConfigEntry, account_type: str, account_id: str
    ) -> None:
        self._config_entry = config_entry

        self.account_type: str = account_type
        self.account_id: str = account_id

        # CoordinatorEntity owns the update subscription, availability and
        # state writes. The coordinator is shared by every entity of the entry.
        super().__init__(config_entry.runtime_data.coordinator)

    @property
    def account_object(self) -> Optional[PikComfortAccount]:
        info = self.api_object.info

        if info is None:
            return None

        key = (self.account_id, self.account_type)
        for account in info.accounts:
            if (account.id, account.type) == key:
                return account

        return None

    def meter_failure_for(
        self, meter_type: str, meter_id: str
    ) -> Optional[MeterFailure]:
        """Return the latest parse failure for a meter, if it has one."""
        account_object = self.account_object
        if account_object is None:
            return None
        return account_object.meter_failure(meter_type, meter_id)

    def ticket_failure_for(
        self, ticket_type: str, ticket_id: str
    ) -> Optional[TicketFailure]:
        """Return the latest parse failure for a ticket, if it has one."""
        account_object = self.account_object
        if account_object is None:
            return None
        return account_object.ticket_failure(ticket_type, ticket_id)

    @property
    def device_info(self) -> Dict[str, Any]:
        phone_number = self._config_entry.data[CONF_PHONE_NUMBER]
        device_info = {
            "manufacturer": "PIK Comfort",
            "identifiers": {(DOMAIN, f"{phone_number}|{self.account_id}")},
            "model": "Account",
        }

        account_object = self.account_object

        if account_object is not None:
            device_info["suggested_area"] = account_object.address

            if account_object.has_account_number:
                account_number = account_object.number
                if account_number is not None:
                    device_info["name"] = "№ " + account_number

        return device_info

    @property
    def unique_id_prefix(self) -> str:
        """Return the per-entry prefix for entity unique ids.

        The same account can be served by several phone numbers, so the phone
        number scopes every registry key of this entry.
        """
        phone_number = self._config_entry.data[CONF_PHONE_NUMBER]
        return f"{phone_number}__"

    @property
    @abstractmethod
    def unique_id(self) -> str:
        raise NotImplementedError

    @property
    def api_object(self) -> PikComfortAPI:
        return self._config_entry.runtime_data.api_object

    async def async_added_to_hass(self) -> None:
        # Subscribe to the coordinator first, then expose the entity to the
        # reconciliation bookkeeping. async_on_remove runs the same cleanup on
        # a normal removal and when adding the entity is aborted afterwards.
        await super().async_added_to_hass()
        self._config_entry.runtime_data.entities.setdefault(
            self.__class__, []
        ).append(self)
        self.async_on_remove(self._async_unregister_from_runtime)

    @callback
    def _async_unregister_from_runtime(self) -> None:
        """Drop this entity from the reconciliation bookkeeping."""
        runtime = getattr(self._config_entry, "runtime_data", None)
        entities = getattr(runtime, "entities", None)
        if entities is None:
            return

        registered = entities.get(self.__class__)
        if registered is not None and self in registered:
            registered.remove(self)


async def async_apply_entity_changes(
    hass: HomeAssistant,
    platform: entity_platform.EntityPlatform,
    new_entities: Iterable[Entity],
    removed_entities: Iterable[Entity],
) -> None:
    """Add discovered entities and remove stale ones for one platform.

    Removals are scheduled before additions, additions are awaited so
    reconciliation cannot finish before a new entity exists, and every removal
    result is retrieved so a failure is not left unobserved. Cancellation
    cancels and drains the removal tasks before propagating.
    """
    new_entities = list(new_entities)

    remove_tasks = []
    for entity in removed_entities:
        _LOGGER.debug(f"Scheduling entity {entity} for removal")
        remove_tasks.append(hass.async_create_task(entity.async_remove()))

    if new_entities:
        # Await the real platform coroutine so reconciliation cannot finish
        # while newly discovered entities are still being added. Home
        # Assistant handles per-entity addition failures internally; its
        # public API does not return a per-entity result.
        await platform.async_add_entities(new_entities, False)

    if not remove_tasks:
        return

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


async def async_handle_data_update(
    hass: HomeAssistant,
    config_entry: PikComfortConfigEntry,
) -> None:
    runtime = config_entry.runtime_data
    platform_entity_registrars = runtime.platform_entity_registrars

    phone_number = config_entry.data[CONF_PHONE_NUMBER]
    log_prefix = f"[{phone_number}] "

    tasks: Dict[str, asyncio.Task] = {}

    for key, value in platform_entity_registrars.items():
        _LOGGER.debug(log_prefix + f"Планирование загрузки платформы {key}")
        tasks[key] = hass.async_create_task(value())

    if tasks:
        try:
            await asyncio.wait(tasks.values(), return_when=asyncio.ALL_COMPLETED)
        except asyncio.CancelledError:
            # The config entry is unloading: stop the platform updates as well,
            # otherwise they can add or remove entities after teardown started.
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
            raise

        failed_platforms = []
        for domain, task in tasks.items():
            if task.cancelled():
                continue

            exc = task.exception()
            if exc:
                failed_platforms.append(domain)
                _LOGGER.error(
                    log_prefix
                    + f"Ошибка загрузки платформы {domain}: "
                    + f"{type(exc).__name__}: {exc}"
                )

        if failed_platforms:
            # The data itself may be fine, but the entities were not rebuilt.
            # Surface the failure so the coordinator stops reporting success.
            raise UpdateFailed(
                "Entity update failed for platforms: "
                + ", ".join(sorted(failed_platforms))
            )
    else:
        _LOGGER.warning(
            log_prefix + "Загрузка платформ не запланирована. "
            "Компонент запущен корректно?"
        )


async def async_setup_entry_for_platforms(
    hass: HomeAssistant,
    config_entry: PikComfortConfigEntry,
    async_process_update: Callable[
        [HomeAssistant, PikComfortConfigEntry, entity_platform.EntityPlatform],
        Awaitable[None],
    ],
) -> None:
    platform = entity_platform.async_get_current_platform()

    log_prefix = f"[{config_entry.data[CONF_PHONE_NUMBER]}] "

    if platform is None:
        log_message = "Текущая платформа не получена"
        _LOGGER.error(log_prefix + log_message)
        raise ConfigEntryNotReady(log_message)

    if platform.domain not in SUPPORTED_PLATFORMS:
        log_message = f"Платформа {platform.domain} не входит в список поддерживаемых"
        _LOGGER.error(log_prefix + log_message)
        raise ConfigEntryNotReady(log_message)

    runtime = config_entry.runtime_data
    platform_entity_registrars = runtime.platform_entity_registrars
    # Bind the validated platform once. Registrars stay zero-argument callables
    # so the reconciliation fan-out does not need to know platform details.
    platform_entity_registrars[platform.domain] = partial(
        async_process_update, hass, config_entry, platform
    )

    if len(platform_entity_registrars) != len(SUPPORTED_PLATFORMS):
        _LOGGER.debug(log_prefix + "Ожидание загрузки других платформ")
        return None

    _LOGGER.debug(log_prefix + "Планирование распределения загрузки платформ")

    coordinator = runtime.coordinator
    coordinator.async_set_reconcile_callback(
        lambda: async_handle_data_update(hass, config_entry)
    )

    @callback
    def _async_keep_coordinator_scheduling() -> None:
        """Keep the coordinator interval alive when there are no entities.

        Entities subscribe to the coordinator themselves, so their listeners
        keep polling alive. This listener covers the remaining case: an account
        with no meters or tickets, or only disabled entities, would otherwise
        leave the coordinator with no listeners and stop its schedule.
        """

    config_entry.async_on_unload(
        coordinator.async_add_listener(_async_keep_coordinator_scheduling)
    )

    # Perform initial update with retrieved data
    # (assuming data is available when platforms are set up)
    try:
        await async_handle_data_update(hass, config_entry)

    except asyncio.CancelledError:
        raise

    except Exception as error:
        _LOGGER.error(log_prefix + f"Первичное обновление не выполнено: {error}")
        # The entry stays loaded so a scheduled refresh can retry, but the
        # coordinator must not report a partial rebuild as a success.
        runtime.coordinator.async_handle_update_failure(error)

    _LOGGER.debug(log_prefix + "Распределение загрузки платформ успешно")
