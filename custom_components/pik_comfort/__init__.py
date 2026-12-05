"""PIK Comfort integration."""
__all__ = (
    "async_unload_entry",
    "async_setup_entry",
    "DOMAIN",
    "mask_username",
)

import asyncio
import logging
import re
from functools import partial
from typing import Final, List, Optional

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components import persistent_notification
from homeassistant.const import CONF_SCAN_INTERVAL, CONF_TOKEN, CONF_USERNAME
from homeassistant.core import ServiceCall, HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceEntry

from custom_components.pik_comfort.api import (
    PikComfortAPI,
    PikComfortAccount,
    PikComfortException,
    TicketClassifier,
    get_random_device_name,
)
from custom_components.pik_comfort._base import async_register_account_devices
from custom_components.pik_comfort.const import (
    ATTR_ACCOUNT_ID,
    ATTR_CLASSIFIER_ID,
    ATTR_CONFIG_ENTRY_ID,
    ATTR_COUNT,
    ATTR_FORCE_UPDATE,
    ATTR_IGNORE_CLASSIFIER_CHECK,
    ATTR_MAX_RESULTS,
    ATTR_MESSAGE,
    ATTR_NOTIFICATION,
    ATTR_PHONE_NUMBER,
    ATTR_QUERY,
    ATTR_RESULTS,
    ATTR_SUCCESS,
    ATTR_TICKET_ID,
    CONF_BASE_URL,
    CONF_DEVICE_NAME,
    CONF_PHONE_NUMBER,
    DEFAULT_MAX_RESULTS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    SUPPORTED_PLATFORMS,
)
from custom_components.pik_comfort.coordinator import PikComfortCoordinator
from custom_components.pik_comfort.runtime import (
    PikComfortConfigEntry,
    PikComfortRuntimeData,
)
from custom_components.pik_comfort.util import mask_username

_LOGGER = logging.getLogger(__name__)


_RE_MARKDOWN_PARSE = re.compile(r"([_*\[\]()~`>#+\-=|.!])")
_RE_MARKDOWN_REPARSE = re.compile(r"\\\\([_*\[\]()~`>#+\-=|.!])")


def escape_markdown(text: str):
    """Escape markdown.
    Adapted from: https://www.programcreek.com/python/?CodeExample=escape+markdown
    :param text: Markdown text
    :return: Escaped markdown text
    """
    parse = _RE_MARKDOWN_PARSE.sub(r"\\\1", text)
    reparse = _RE_MARKDOWN_REPARSE.sub(r"\1", parse)
    return reparse


def _migrate_registry_ids(
    hass: HomeAssistant,
    config_entry: config_entries.ConfigEntry,
    phone_number: str,
) -> None:
    """Scope registry identifiers to the phone number of the entry.

    Device and entity identifiers used to be global (``account-uid`` and
    ``last_payment__account__account-uid``). The same account can now belong
    to different phones, so the phone number is prepended. Entity ids and
    history are preserved; only the registry keys change.
    """
    from homeassistant.helpers import device_registry as dr, entity_registry as er

    scope = phone_number
    entity_prefix = f"{scope}__"
    device_prefix = f"{scope}|"

    entity_registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(
        entity_registry, config_entry.entry_id
    ):
        if entity.unique_id.startswith(entity_prefix):
            continue
        entity_registry.async_update_entity(
            entity.entity_id,
            new_unique_id=entity_prefix + entity.unique_id,
        )

    device_registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(
        device_registry, config_entry.entry_id
    ):
        if device.config_entries != {config_entry.entry_id}:
            # The device is shared with another entry; rewriting its
            # identifiers would break that entry.
            _LOGGER.debug(
                "Пропуск миграции устройства %s: оно принадлежит нескольким записям",
                device.id,
            )
            continue

        identifiers = set()
        changed = False
        for domain, identifier in device.identifiers:
            if domain == DOMAIN and not identifier.startswith(device_prefix):
                identifier = device_prefix + identifier
                changed = True
            identifiers.add((domain, identifier))

        if changed:
            device_registry.async_update_device(
                device.id, new_identifiers=identifiers
            )


async def async_migrate_entry(
    hass: HomeAssistant, config_entry: config_entries.ConfigEntry
) -> bool:
    from custom_components.pik_comfort.config_flow import PikComfortConfigFlow

    if config_entry.version >= PikComfortConfigFlow.VERSION:
        return True

    if config_entry.version > 1:
        phone_number = config_entry.data[CONF_PHONE_NUMBER]
    else:
        phone_number = config_entry.data[CONF_USERNAME]

    log_prefix = f"[{mask_username(phone_number)}] "
    _LOGGER.info(
        log_prefix + f"Обновление конфигурационной записи с версии "
        f"{config_entry.version} до {PikComfortConfigFlow.VERSION}"
    )

    data = dict(config_entry.data)
    options = dict(config_entry.options)
    if config_entry.version < 2:
        data[CONF_PHONE_NUMBER] = data.pop(CONF_USERNAME)

    if config_entry.version < 3:
        data[CONF_DEVICE_NAME] = get_random_device_name()

    if config_entry.version < 5:
        # Older options flows stored the token and device name in options.
        # Setup merged options over data, so keep that precedence.
        for key in (CONF_PHONE_NUMBER, CONF_TOKEN, CONF_DEVICE_NAME):
            if key in options:
                data[key] = options[key]

        scan_interval = options.get(
            CONF_SCAN_INTERVAL,
            data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )

        data = {
            CONF_PHONE_NUMBER: data[CONF_PHONE_NUMBER],
            CONF_TOKEN: data[CONF_TOKEN],
            CONF_DEVICE_NAME: data[CONF_DEVICE_NAME],
        }
        options = (
            {}
            if scan_interval == DEFAULT_SCAN_INTERVAL
            else {CONF_SCAN_INTERVAL: scan_interval}
        )

    if config_entry.version < 7:
        # Pin the effective backend address only when it is not the default
        # the integration would use without a pinned address. Compare
        # normalized values because the API drops a trailing slash too.
        default_base_url = PikComfortAPI.BASE_PIK_URL.rstrip("/")
        effective_base_url = (
            data.get(CONF_BASE_URL) or default_base_url
        ).rstrip("/")
        if effective_base_url == default_base_url:
            data.pop(CONF_BASE_URL, None)
        else:
            data[CONF_BASE_URL] = effective_base_url

        _migrate_registry_ids(hass, config_entry, data[CONF_PHONE_NUMBER])

    if config_entry.version < 8:
        # The device name is a user-facing setting, not connection data.
        device_name = (
            data.pop(CONF_DEVICE_NAME, None)
            or options.get(CONF_DEVICE_NAME)
            or get_random_device_name()
        )
        options[CONF_DEVICE_NAME] = device_name

    unique_id = config_entry.unique_id or data[CONF_PHONE_NUMBER]
    hass.config_entries.async_update_entry(
        config_entry,
        version=PikComfortConfigFlow.VERSION,
        data=data,
        options=options,
        unique_id=unique_id,
    )

    return True


_RE_UUID_MATCH = re.compile(
    r"^[a-f0-9]{8}-([a-f0-9]{4}-){3}[a-f0-9]{12}\Z"
)

UUID_VALIDATOR: Final = vol.All(cv.string, str.lower, vol.Match(_RE_UUID_MATCH))

SERVICE_CREATE_TICKET: Final = "create_ticket"
SERVICE_CREATE_TICKET_SCHEMA: Final = vol.Schema(
    {
        vol.Required(ATTR_CLASSIFIER_ID): UUID_VALIDATOR,
        vol.Required(ATTR_ACCOUNT_ID): UUID_VALIDATOR,
        vol.Required(ATTR_MESSAGE): cv.string_with_no_html,
        vol.Optional(ATTR_IGNORE_CLASSIFIER_CHECK, default=False): cv.boolean,
    }
)

SERVICE_SEARCH_TICKET_CLASSIFIERS: Final = "search_ticket_classifiers"
SERVICE_SEARCH_TICKET_CLASSIFIERS_SCHEMA: Final = vol.Schema(
    {
        vol.Required(ATTR_QUERY): cv.string_with_no_html,
        vol.Optional(ATTR_NOTIFICATION, default=False): cv.boolean,
        vol.Optional(ATTR_MAX_RESULTS, default=DEFAULT_MAX_RESULTS): vol.All(
            vol.Coerce(int), vol.Range(min=1, min_included=True)
        ),
        vol.Optional(ATTR_FORCE_UPDATE, default=False): cv.boolean,
    }
)


async def async_service_create_ticket(
    hass: HomeAssistant, service_call: ServiceCall
):
    _LOGGER.debug(f"Creating ticket: {service_call} {hass}")

    account: Optional[PikComfortAccount] = None
    account_id: str = service_call.data[ATTR_ACCOUNT_ID]
    config_entry: Optional[PikComfortConfigEntry] = None

    for existing_entry in hass.config_entries.async_loaded_entries(DOMAIN):
        existing_info = existing_entry.runtime_data.api_object.info
        if existing_info:
            existing_accounts = existing_info.accounts
            if existing_accounts:
                for existing_account in existing_accounts:
                    if existing_account.id == account_id:
                        config_entry = existing_entry
                        account = existing_account
                        break

    if account is None:
        error_message = f'Лицевой счёт с идентификатором "{account_id}" не найден'
        _LOGGER.error(error_message)
        raise Exception(error_message)

    phone_number = config_entry.data[CONF_PHONE_NUMBER]
    log_prefix = f"[{mask_username(phone_number)}] "

    classifier_id: str = service_call.data[ATTR_CLASSIFIER_ID]
    message: str = service_call.data[ATTR_MESSAGE]
    ignore_classifier_check: Optional[bool] = service_call.data.get(
        ATTR_IGNORE_CLASSIFIER_CHECK
    )

    event_data = {
        ATTR_ACCOUNT_ID: account_id,
        ATTR_CLASSIFIER_ID: classifier_id,
        ATTR_MESSAGE: message,
        ATTR_IGNORE_CLASSIFIER_CHECK: bool(ignore_classifier_check),
        ATTR_TICKET_ID: None,
        ATTR_SUCCESS: False,
    }

    _LOGGER.info(log_prefix + "Выполнение запроса на создание нового обращения")
    try:
        ticket = await account.async_create_ticket(
            classifier_id,
            message,
            check_classifier=not ignore_classifier_check,
        )
    except PikComfortException as error:
        _LOGGER.error(f"Ошибка API: {error}")
        raise Exception("Ошибка API (данные записаны в лог)")
    else:
        event_data[ATTR_TICKET_ID] = ticket.id
        event_data[ATTR_SUCCESS] = True
        _LOGGER.info(log_prefix + "Создание нового обращения успешно выполнено")
    finally:
        hass.bus.async_fire(DOMAIN + "_" + SERVICE_CREATE_TICKET, event_data)


async def async_service_search_ticket_classifiers(
    hass: HomeAssistant, service_call: ServiceCall
):
    _LOGGER.debug(f"Searching ticket classifiers: {service_call} {hass}")

    config_entry: Optional[PikComfortConfigEntry] = None
    api_object: Optional[PikComfortAPI] = None
    force_update: bool = bool(service_call.data.get(ATTR_FORCE_UPDATE))

    loaded_entries = hass.config_entries.async_loaded_entries(DOMAIN)
    for existing_entry in loaded_entries:
        existing_api_object = existing_entry.runtime_data.api_object
        if existing_api_object.classifiers:
            api_object = existing_api_object
            config_entry = existing_entry
            break

    if api_object is None:
        try:
            config_entry = next(iter(loaded_entries))
        except StopIteration:
            error_message = "Нет доступных конфигурационных записей / объектов API"
            _LOGGER.error(error_message)
            raise Exception(error_message)
        else:
            api_object = config_entry.runtime_data.api_object
            force_update = True

    phone_number = config_entry.data[CONF_PHONE_NUMBER]
    log_prefix = f"[{mask_username(phone_number)}] "

    if force_update:
        try:
            await api_object.async_update_classifiers()
        except PikComfortException as error:
            error_message = f"Ошибка при получении классификаторов: {error}"
            _LOGGER.error(log_prefix + error_message)
            raise Exception(error_message)

    search_query = service_call.data[ATTR_QUERY].lower().strip()

    _LOGGER.debug(
        log_prefix + f'Выполняется поиск классификаторов по запросу "{search_query}"'
    )

    max_results = max(service_call.data[ATTR_MAX_RESULTS], 1)
    results_list: List[TicketClassifier] = []

    for classifier in api_object.classifiers:
        if search_query in classifier.name.lower() and not classifier.has_children:
            results_list.append(classifier)

            if len(results_list) == max_results:
                break

    if results_list:
        results_text = "\n".join(
            (
                f"- `{classifier.id}`\n  _"
                + "_ > _".join(
                    escape_markdown(path_classifier.name)
                    for path_classifier in classifier.path_to
                )
                + "_"
            )
            for classifier in results_list
        )
    else:
        results_text = "_Нет результатов_"

    message = (
        f"Найденные классификаторы по запросу "
        f'_"{escape_markdown(search_query)}"_:'
        f"\n{results_text}"
    )

    _LOGGER.info(log_prefix + message)

    event_data = {
        ATTR_CONFIG_ENTRY_ID: config_entry.entry_id,
        ATTR_PHONE_NUMBER: api_object.username,
        ATTR_RESULTS: {classifier.id: classifier.name for classifier in results_list},
        ATTR_COUNT: len(results_list),
        ATTR_MESSAGE: message,
    }

    event_id = DOMAIN + "_" + SERVICE_SEARCH_TICKET_CLASSIFIERS

    hass.bus.async_fire(event_id, event_data)

    notification_content = service_call.data.get(ATTR_NOTIFICATION)
    if notification_content:
        persistent_notification.async_create(
            hass,
            message,
            f"Результаты поиска классификаторов",
            event_id,
        )


async def async_setup_entry(
    hass: HomeAssistant, config_entry: PikComfortConfigEntry
):
    data = config_entry.data
    username = data[CONF_PHONE_NUMBER]
    log_prefix = f"[{mask_username(username)}] "
    phone_number, auth_token = data[CONF_PHONE_NUMBER], data[CONF_TOKEN]
    device_name = (
        config_entry.options.get(CONF_DEVICE_NAME) or get_random_device_name()
    )
    base_url = data.get(CONF_BASE_URL) or PikComfortAPI.BASE_PIK_URL

    _LOGGER.info(log_prefix + f"Применение конфигурационной записи")

    api_object = PikComfortAPI(
        username=phone_number,
        token=auth_token,
        session=async_get_clientsession(hass),
        device_name=device_name,
        base_url=base_url,
    )

    coordinator = PikComfortCoordinator(hass, config_entry, api_object)
    await coordinator.async_config_entry_first_refresh()

    config_entry.runtime_data = PikComfortRuntimeData(
        api_object=api_object,
        coordinator=coordinator,
    )

    # Register account devices before platform entities are added: meter group
    # devices use their account device as the via device.
    if api_object.info is not None:
        async_register_account_devices(
            hass, config_entry, api_object.info.accounts
        )

    # Forward entry setup to sensor platform
    await hass.config_entries.async_forward_entry_setups(config_entry, SUPPORTED_PLATFORMS)

    # Register relevant services
    hass_services = hass.services
    if not hass_services.has_service(DOMAIN, SERVICE_CREATE_TICKET):
        hass_services.async_register(
            DOMAIN,
            SERVICE_CREATE_TICKET,
            partial(async_service_create_ticket, hass),
            SERVICE_CREATE_TICKET_SCHEMA,
        )

    if not hass_services.has_service(DOMAIN, SERVICE_SEARCH_TICKET_CLASSIFIERS):
        hass_services.async_register(
            DOMAIN,
            SERVICE_SEARCH_TICKET_CLASSIFIERS,
            partial(async_service_search_ticket_classifiers, hass),
            SERVICE_SEARCH_TICKET_CLASSIFIERS_SCHEMA,
        )

    _LOGGER.debug(log_prefix + "Применение конфигурации успешно")
    return True


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    config_entry: config_entries.ConfigEntry,
    device_entry: DeviceEntry,
) -> bool:
    """Allow deleting devices the cloud no longer returns.

    Home Assistant keeps devices and entities in its registry after they
    disappear from the API (for example, after switching the backend or when an
    account is detached). Such devices can be removed by the user; devices that
    still belong to the account are protected.
    """
    phone_number = config_entry.data.get(CONF_PHONE_NUMBER)
    prefix = f"{phone_number}|"
    account_ids = set()
    for domain, identifier in device_entry.identifiers:
        if domain != DOMAIN:
            continue
        if not identifier.startswith(prefix):
            account_ids.add(identifier)
            continue
        # Account devices are "{phone}|{account_id}"; premise and building
        # devices add "|premise" or "|building", so the account id is the
        # second segment.
        account_ids.add(identifier[len(prefix):].split("|", 1)[0])
    if not account_ids:
        return False

    runtime = getattr(config_entry, "runtime_data", None)
    api_object = runtime.api_object if runtime is not None else None
    info = getattr(api_object, "info", None)
    if info is None:
        return True

    return not account_ids & {account.id for account in info.accounts}


async def async_unload_entry(
    hass: HomeAssistant,
    config_entry: PikComfortConfigEntry,
) -> bool:
    """Unload Pik Comfort entry"""
    log_prefix = f"[{mask_username(config_entry.data[CONF_PHONE_NUMBER])}] "

    # Stop scheduled and in-flight updates before platforms are unloaded so a
    # reconciliation cannot run against half-removed entities or runtime data.
    runtime = getattr(config_entry, "runtime_data", None)
    if runtime is not None:
        await runtime.coordinator.async_shutdown()
        await runtime.coordinator.async_cancel_update()

    tasks = [
        hass.config_entries.async_forward_entry_unload(config_entry, domain)
        for domain in SUPPORTED_PLATFORMS
    ]

    unload_ok = all(await asyncio.gather(*tasks))

    if unload_ok:
        from custom_components.pik_comfort.issues import (
            async_delete_pik_comfort_issues,
        )

        async_delete_pik_comfort_issues(hass, config_entry)
        _LOGGER.info(log_prefix + "Интеграция выгружена")

    else:
        _LOGGER.warning(log_prefix + "При выгрузке конфигурации произошла ошибка")

    return unload_ok
