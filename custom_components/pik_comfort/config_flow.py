import logging
import re
from abc import ABC, abstractmethod
from typing import Any, ClassVar, Dict, Final, Mapping, Optional, Tuple
from urllib.parse import urlsplit

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowContext,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_BASE, CONF_SCAN_INTERVAL, CONF_TOKEN, CONF_PASSWORD
from homeassistant.data_entry_flow import FlowHandler
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from custom_components.pik_comfort.api import (
    PikComfortAPI,
    PikComfortException,
    RequestError,
    ServerError,
    get_random_device_name,
    is_auth_error,
)
from custom_components.pik_comfort.const import (
    CONF_BASE_URL,
    CONF_DEVICE_NAME,
    CONF_PHONE_NUMBER,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MIN_SCAN_INTERVAL,
)
from custom_components.pik_comfort.util import mask_username

_LOGGER = logging.getLogger(__name__)

CONF_REQUEST_NEW_TOKEN: Final = "request_new_token"
# The frontend masks every form field whose name contains "password", "secret"
# or "token" (ha-form-string.ts), so the lifetime field must not use those
# words in its name. See test_ttl_form_field_is_not_masked_by_frontend.
CONF_TOKEN_TTL: Final = "ttl"


def _parse_token_ttl(value: Any) -> Optional[int]:
    """Parse an optional token lifetime in seconds.

    Empty input keeps the default lifetime used by the integration. The
    validation happens in the flow step, not in the schema, because Home
    Assistant must be able to serialize the form schema to JSON.
    """
    if value is None or value == "":
        return None

    try:
        ttl = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError("token_ttl_invalid") from error

    if ttl < 1:
        raise ValueError("token_ttl_invalid")
    return ttl


def _normalize_base_url(value: Any) -> Optional[str]:
    """Validate an optional backend address and drop a trailing slash.

    Only the shape of the URL is checked, to catch typos: the person who
    enters a custom backend is responsible for what it points at. An empty
    value means "use the default backend".
    """
    base_url = (value or "").strip()
    if not base_url:
        return None

    try:
        parts = urlsplit(base_url)
        host = parts.hostname
    except ValueError as error:
        raise ValueError("base_url_invalid") from error

    if (
        parts.scheme not in ("http", "https")
        or not parts.netloc
        or not host
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError("base_url_invalid")

    return base_url.rstrip("/")


def _is_custom_base_url(base_url: Optional[str]) -> bool:
    """Return True when an address differs from the effective default.

    The default is ``PikComfortAPI.BASE_PIK_URL`` rather than the built-in
    production constant: a development environment can point the default at
    another backend, and the production URL then becomes a custom address that
    must be stored.
    """
    return bool(base_url) and base_url != PikComfortAPI.BASE_PIK_URL.rstrip("/")


def _suggested_base_url(
    user_input: Optional[Mapping[str, Any]], stored_base_url: Optional[str]
) -> str:
    """Return the address to prefill in a form.

    Empty means the default backend, so the default address is never
    prefilled: otherwise reopening the form looks like the address is pinned.
    Only a custom address from the entry or a value the user just typed is
    shown. After a redisplay the submitted value wins: the frontend drops an
    emptied optional field, and falling back to the stored address would undo
    the clearing.
    """
    if user_input is not None:
        return user_input.get(CONF_BASE_URL) or ""
    return stored_base_url or ""


def _format_phone_number(phone_number: str) -> str:
    return (
        f"+{phone_number[0]} ({phone_number[1:4]}) "
        f"{phone_number[4:7]}-{phone_number[7:9]}-"
        f"{phone_number[9:11]}"
    )


def _handle_exception(
    phone_number: str, error: Exception
) -> Tuple[str, str, Optional[str]]:
    """Handle exception

    :param error:
    :return: (Intl error code, error message, error code)
    """
    log_prefix = f"[{mask_username(phone_number)}] "

    if isinstance(error, ServerError):
        error_code = error.error_code
        error_message = error.error_message
        log_message = (
            f"Ошибка сервера (status={error.status}, code={error_code})"
        )
        intl_error_code = "server_error"
    else:
        error_code = None
        error_message = str(error)
        if isinstance(error, RequestError):
            log_message = f"Ошибка запроса: {error_message}"
            intl_error_code = "request_error"
        elif isinstance(error, PikComfortException):
            log_message = f"Ошибка API: {error_message}"
            intl_error_code = "api_error"
        else:
            log_message = f"Неизвестная ошибка: {error_message}"
            intl_error_code = "unknown_error"

    _LOGGER.exception(log_prefix + log_message, exc_info=error)
    return intl_error_code, error_message, error_code


class _WithPasswordInput(
    FlowHandler[ConfigFlowContext, ConfigFlowResult], ABC
):
    def __init__(self) -> None:
        self._device_name: str = get_random_device_name()
        self._phone_number: Optional[str] = None
        self._auth_token: Optional[str] = None
        self._base_url: Optional[str] = None

    @abstractmethod
    def _create_entry(self) -> ConfigFlowResult:
        raise NotImplementedError

    async def async_step_password_input(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> ConfigFlowResult:
        errors = {}
        error_code = None
        error_message = None
        phone_number = self._phone_number

        if user_input:
            try:
                ttl = _parse_token_ttl(user_input.get(CONF_TOKEN_TTL))
            except ValueError:
                errors[CONF_TOKEN_TTL] = "token_ttl_invalid"
            else:
                try:
                    api_object = PikComfortAPI(
                        username=phone_number,
                        device_name=self._device_name,
                        base_url=self._base_url,
                        session=async_get_clientsession(self.hass),
                    )
                    await api_object.async_authenticate(
                        user_input[CONF_PASSWORD],
                        ttl=ttl,
                    )
                    self._auth_token = api_object.token
                    return self._create_entry()
                except Exception as error:
                    intl_error_string, error_message, error_code = _handle_exception(
                        phone_number, error
                    )
                    if intl_error_string == "server_error" and error_code == "invalid":
                        errors[CONF_PASSWORD] = "password_invalid"
                    else:
                        errors[CONF_BASE] = intl_error_string

        return self.async_show_form(
            step_id="password_input",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PASSWORD): cv.string,
                    vol.Optional(
                        CONF_TOKEN_TTL,
                        default=(user_input or {}).get(CONF_TOKEN_TTL, ""),
                    ): cv.string,
                }
            ),
            description_placeholders={
                "phone_number": _format_phone_number(phone_number),
                "error_code": error_code or "<?>",
                "error_message": error_message or "<?>",
            },
            errors=errors,
        )

    async def _async_test_authentication(self) -> ConfigFlowResult:
        phone_number, auth_token = self._phone_number, self._auth_token
        log_prefix = f"[{mask_username(phone_number)}] "

        api_object = PikComfortAPI(
            username=phone_number,
            token=auth_token,
            base_url=self._base_url,
            session=async_get_clientsession(self.hass),
        )
        if not api_object.is_authenticated:
            _LOGGER.debug(f"[{mask_username(phone_number)}] " f"Запрос ввода пароля")

            return await self.async_step_password_input()

        _LOGGER.debug(
            log_prefix + "Попытка авторизации с помощью "
            "введённого токена авторизации"
        )
        await api_object.async_update_info()

        _LOGGER.debug(log_prefix + "Авторизация успешна, сохранение данных")

        return self._create_entry()


class PikComfortConfigFlow(ConfigFlow, _WithPasswordInput, domain=DOMAIN):
    """Configuration flow for the `pik_comfort` integration"""

    VERSION: ClassVar[int] = 8

    def __init__(self) -> None:
        super().__init__()

        self._api_object: Optional[PikComfortAPI] = None

    def _create_entry(self) -> ConfigFlowResult:
        phone_number, auth_token = self._phone_number, self._auth_token
        if auth_token is None:
            raise RuntimeError("Auth token is not set")
        if phone_number is None:
            raise RuntimeError("Phone number is not set")

        data = {
            CONF_PHONE_NUMBER: phone_number,
            CONF_TOKEN: auth_token,
        }
        # The default backend is implicit, just like the default scan
        # interval. Only a custom address is pinned to the entry.
        if _is_custom_base_url(self._base_url):
            data[CONF_BASE_URL] = self._base_url

        return self.async_create_entry(
            title=_format_phone_number(phone_number),
            data=data,
            options={CONF_DEVICE_NAME: self._device_name},
        )

    async def async_step_user(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> ConfigFlowResult:
        errors = {}
        error_code = None
        error_message = None

        if user_input:
            self._base_url = None
            try:
                self._base_url = _normalize_base_url(user_input.get(CONF_BASE_URL))
            except ValueError:
                errors[CONF_BASE_URL] = "base_url_invalid"

            phone_number = re.sub(r"\D", "", user_input[CONF_PHONE_NUMBER])

            if len(phone_number) == 13 and phone_number[:2] == "00":
                phone_number = phone_number[2:]

            if len(phone_number) == 10:
                phone_number = "7" + phone_number
            elif len(phone_number) == 11 and phone_number[0] == "8":
                phone_number = "7" + phone_number[1:]

            if len(phone_number) != 11 or phone_number[0] != "7":
                _LOGGER.error(f"Неправильный номер телефона: {phone_number}")
                errors[CONF_PHONE_NUMBER] = "phone_number_invalid"
            elif not errors:
                self._device_name = user_input[CONF_DEVICE_NAME]
                self._auth_token = (user_input.get(CONF_TOKEN) or "").strip() or None
                self._phone_number = phone_number

                await self.async_set_unique_id(phone_number)
                self._abort_if_unique_id_configured()

                try:
                    return await self._async_test_authentication()
                except Exception as error:
                    errors[CONF_BASE], error_message, error_code = _handle_exception(
                        phone_number, error
                    )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_PHONE_NUMBER,
                    default=(user_input or {}).get(CONF_PHONE_NUMBER),
                ): cv.string,
                vol.Optional(CONF_BASE_URL): cv.string,
                vol.Optional(CONF_TOKEN): str,
                vol.Required(
                    CONF_DEVICE_NAME,
                    default=self._device_name,
                ): vol.All(cv.string, vol.Length(min=3)),
            }
        )
        schema = self.add_suggested_values_to_schema(
            schema,
            {CONF_BASE_URL: _suggested_base_url(user_input, None)},
        )

        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "error_code": error_code,
                "error_message": error_message,
                "default_base_url": PikComfortAPI.BASE_PIK_URL,
            },
        )

    async def async_step_reconfigure(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> ConfigFlowResult:
        """Replace connection data: the token and/or the backend address."""
        entry = self._get_reconfigure_entry()
        self._phone_number = entry.data[CONF_PHONE_NUMBER]
        self._device_name = entry.options.get(
            CONF_DEVICE_NAME
        ) or get_random_device_name()
        self._base_url = entry.data.get(CONF_BASE_URL)
        errors = {}
        error_code = None
        error_message = None

        if user_input is not None:
            try:
                base_url = _normalize_base_url(user_input.get(CONF_BASE_URL))
            except ValueError:
                errors[CONF_BASE_URL] = "base_url_invalid"
            else:
                # None means the default backend, which is not pinned to data.
                self._base_url = base_url

                if user_input.get(CONF_REQUEST_NEW_TOKEN):
                    return await self.async_step_reconfigure_password()

                auth_token = (user_input.get(CONF_TOKEN) or "").strip()
                if not auth_token:
                    auth_token = entry.data[CONF_TOKEN]

                try:
                    new_token = await self._async_reauth_token(
                        password=None,
                        auth_token=auth_token,
                    )
                except Exception as error:
                    intl_error_string, error_message, error_code = _handle_exception(
                        self._phone_number, error
                    )
                    if is_auth_error(error):
                        errors[CONF_TOKEN] = "auth_token_invalid"
                    else:
                        errors[CONF_BASE] = intl_error_string
                else:
                    return self._async_reconfigure_finish(entry, new_token)

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(
                            CONF_TOKEN,
                            default=(user_input or {}).get(CONF_TOKEN)
                            or entry.data[CONF_TOKEN],
                        ): cv.string,
                        vol.Optional(CONF_BASE_URL): cv.string,
                        vol.Optional(
                            CONF_REQUEST_NEW_TOKEN, default=False
                        ): cv.boolean,
                    }
                ),
                {
                    CONF_BASE_URL: _suggested_base_url(
                        user_input, entry.data.get(CONF_BASE_URL)
                    )
                },
            ),
            errors=errors,
            description_placeholders={
                "error_code": error_code or "<?>",
                "error_message": error_message or "<?>",
                "default_base_url": PikComfortAPI.BASE_PIK_URL,
            },
        )

    async def async_step_reconfigure_password(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> ConfigFlowResult:
        """Get a fresh token from a password without storing the password."""
        entry = self._get_reconfigure_entry()
        errors = {}
        error_code = None
        error_message = None

        if user_input is not None:
            try:
                ttl = _parse_token_ttl(user_input.get(CONF_TOKEN_TTL))
            except ValueError:
                errors[CONF_TOKEN_TTL] = "token_ttl_invalid"
            else:
                try:
                    new_token = await self._async_reauth_token(
                        password=user_input[CONF_PASSWORD],
                        auth_token=None,
                        ttl=ttl,
                    )
                except Exception as error:
                    intl_error_string, error_message, error_code = _handle_exception(
                        self._phone_number, error
                    )
                    if intl_error_string == "server_error" and error_code == "invalid":
                        errors[CONF_PASSWORD] = "password_invalid"
                    else:
                        errors[CONF_BASE] = intl_error_string
                else:
                    return self._async_reconfigure_finish(entry, new_token)

        return self.async_show_form(
            step_id="reconfigure_password",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PASSWORD): cv.string,
                    vol.Optional(
                        CONF_TOKEN_TTL,
                        default=(user_input or {}).get(CONF_TOKEN_TTL, ""),
                    ): cv.string,
                }
            ),
            errors=errors,
            description_placeholders={
                "phone_number": _format_phone_number(self._phone_number),
                "error_code": error_code or "<?>",
                "error_message": error_message or "<?>",
            },
        )

    def _async_reconfigure_finish(
        self, entry: ConfigEntry, token: str
    ) -> ConfigFlowResult:
        """Store the connection data and reload only when something changed."""
        data = dict(entry.data)
        data[CONF_TOKEN] = token
        if _is_custom_base_url(self._base_url):
            data[CONF_BASE_URL] = self._base_url
        else:
            data.pop(CONF_BASE_URL, None)

        if data == dict(entry.data):
            return self.async_abort(reason="reconfigure_successful")

        return self.async_update_reload_and_abort(entry, data=data)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start re-authorization after the cloud rejected the stored token."""
        entry = self._get_reauth_entry()
        self._phone_number = entry_data[CONF_PHONE_NUMBER]
        self._device_name = entry.options.get(
            CONF_DEVICE_NAME
        ) or get_random_device_name()
        self._base_url = entry_data.get(CONF_BASE_URL)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> ConfigFlowResult:
        """Ask for a password or a replacement token, but never store the password."""
        errors = {}
        error_code = None
        error_message = None

        if user_input is not None:
            password = (user_input.get(CONF_PASSWORD) or "").strip() or None
            auth_token = (user_input.get(CONF_TOKEN) or "").strip() or None

            ttl = None
            try:
                ttl = _parse_token_ttl(user_input.get(CONF_TOKEN_TTL))
            except ValueError:
                errors[CONF_TOKEN_TTL] = "token_ttl_invalid"

            if (password is None) == (auth_token is None):
                errors[CONF_BASE] = "password_or_token_required"
            elif CONF_TOKEN_TTL not in errors:
                try:
                    new_token = await self._async_reauth_token(
                        password=password,
                        auth_token=auth_token,
                        ttl=ttl,
                    )
                except Exception as error:
                    intl_error_string, error_message, error_code = _handle_exception(
                        self._phone_number, error
                    )
                    if (
                        password is not None
                        and intl_error_string == "server_error"
                        and error_code == "invalid"
                    ):
                        errors[CONF_PASSWORD] = "password_invalid"
                    elif auth_token is not None and is_auth_error(error):
                        errors[CONF_TOKEN] = "auth_token_invalid"
                    else:
                        errors[CONF_BASE] = intl_error_string
                else:
                    return self.async_update_reload_and_abort(
                        self._get_reauth_entry(),
                        data_updates={CONF_TOKEN: new_token},
                    )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_PASSWORD): cv.string,
                    vol.Optional(CONF_TOKEN): cv.string,
                    vol.Optional(
                        CONF_TOKEN_TTL,
                        default=(user_input or {}).get(CONF_TOKEN_TTL, ""),
                    ): cv.string,
                }
            ),
            errors=errors,
            description_placeholders={
                "phone_number": _format_phone_number(self._phone_number),
                "error_code": error_code or "<?>",
                "error_message": error_message or "<?>",
            },
        )

    async def _async_reauth_token(
        self,
        *,
        password: Optional[str],
        auth_token: Optional[str],
        ttl: Optional[int] = None,
    ) -> str:
        """Exchange a password for a fresh token, or verify a provided token."""
        api_object = PikComfortAPI(
            username=self._phone_number,
            token=auth_token,
            device_name=self._device_name,
            base_url=self._base_url,
            session=async_get_clientsession(self.hass),
        )
        if password is not None:
            await api_object.async_authenticate(password, ttl=ttl)
            token = api_object.token
            if token is None:
                raise RuntimeError("Authentication did not return a token")
            return token

        if auth_token is None:
            raise RuntimeError("Auth token is required when no password is provided")
        await api_object.async_update_info()
        return auth_token

    @staticmethod
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> "PikComfortOptionsFlow":
        return PikComfortOptionsFlow(config_entry)


class PikComfortOptionsFlow(OptionsFlowWithReload):
    """User-facing settings that do not affect the connection."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        self._device_name: str = config_entry.options.get(
            CONF_DEVICE_NAME
        ) or get_random_device_name()
        self._scan_interval: int = config_entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
        )

    async def async_step_init(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> ConfigFlowResult:
        errors = {}
        description_placeholders = {}

        if user_input:
            scan_interval = int(
                user_input[CONF_SCAN_INTERVAL].total_seconds()
            )
            device_name = (user_input.get(CONF_DEVICE_NAME) or "").strip()

            if scan_interval < MIN_SCAN_INTERVAL:
                errors[CONF_SCAN_INTERVAL] = "scan_interval_too_low"
                description_placeholders["min_scan_interval"] = MIN_SCAN_INTERVAL
            elif len(device_name) < 3:
                errors[CONF_DEVICE_NAME] = "device_name_invalid"
            else:
                options = {CONF_DEVICE_NAME: device_name}
                # The default interval is implicit and must not be stored.
                if scan_interval != DEFAULT_SCAN_INTERVAL:
                    options[CONF_SCAN_INTERVAL] = scan_interval
                return self.async_create_entry(title="", data=options)

            self._scan_interval = scan_interval
            if device_name:
                self._device_name = device_name

        scan_interval = self._scan_interval
        hours = scan_interval // 3600
        minutes = (scan_interval % 3600) // 60
        seconds = scan_interval % 60

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_DEVICE_NAME, default=self._device_name
                    ): cv.string,
                    vol.Optional(
                        CONF_SCAN_INTERVAL,
                        default={
                            "hours": hours,
                            "minutes": minutes,
                            "seconds": seconds,
                        },
                    ): cv.positive_time_period_dict,
                }
            ),
            errors=errors,
            description_placeholders=description_placeholders,
        )
