import asyncio
import logging
import math
import os
import random
import string
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from datetime import date, datetime
from enum import IntEnum
from typing import (
    Any,
    ClassVar,
    Final,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    Type,
    TypeVar,
    Union,
)

import aiohttp
import attr
from multidict import CIMultiDict
from pytz import timezone

from custom_components.pik_comfort.const import DEFAULT_BASE_URL

_LOGGER = logging.getLogger(__name__)

DEFAULT_SDK_VERSION: Final = 30
DEFAULT_VERSION_NAME: Final = "1.10.0"
DEFAULT_VERSION_CODE: Final = 81

MOSCOW_TIMEZONE: Final = timezone("Europe/Moscow")

# A meter is parsed as one atomic unit. These are the data-shape errors the
# cloud payload can cause; programming errors are intentionally not swallowed.
METER_PARSE_ERRORS: Final = (
    KeyError,
    TypeError,
    ValueError,
    AssertionError,
    IndexError,
)

MAX_METER_ERROR_LENGTH: Final = 200
UNCONFIRMED_METER_ERROR: Final = (
    "meter could not be confirmed in an incomplete response"
)

# A ticket is parsed as one atomic unit, including its nested comments and
# attachments. Programming errors are intentionally not swallowed here either.
TICKET_PARSE_ERRORS: Final = (
    KeyError,
    TypeError,
    ValueError,
    AssertionError,
    IndexError,
)

MAX_TICKET_ERROR_LENGTH: Final = 200
UNCONFIRMED_TICKET_ERROR: Final = (
    "ticket could not be confirmed in an incomplete response"
)

# A payment is parsed as one atomic unit, including its nested payment point
# details. Programming errors are intentionally not swallowed here either.
PAYMENT_PARSE_ERRORS: Final = (
    KeyError,
    TypeError,
    ValueError,
    AssertionError,
    IndexError,
)

MAX_PAYMENT_ERROR_LENGTH: Final = 200

# A receipt is parsed as one atomic unit, including nested turnover groups and
# balance records. Programming errors are intentionally not swallowed here.
RECEIPT_PARSE_ERRORS: Final = (
    KeyError,
    TypeError,
    ValueError,
    AssertionError,
    IndexError,
)

MAX_RECEIPT_ERROR_LENGTH: Final = 200

# Per-request timeout for the shared Home Assistant aiohttp session. The
# session itself keeps its own defaults; only individual requests are bounded.
API_REQUEST_TIMEOUT: Final = 30

# Maximum number of active HTTP attempts per API instance. The dashboard and
# account reads can otherwise start one request per account at once.
MAX_CONCURRENT_REQUESTS: Final = 4

# Transient retry policy for idempotent reads. The overall coordinator polling
# deadline is intentionally separate from this per-request retry budget.
API_MAX_ATTEMPTS: Final = 3
RETRYABLE_STATUSES: Final = frozenset({429, 500, 502, 503, 504})
AUTH_ERROR_CODES: Final = frozenset({"auth_invalid", "authentication_failed"})
API_RETRY_BASE_DELAY: Final = 1.0
API_RETRY_MAX_DELAY: Final = 10.0
API_RETRY_JITTER_RATIO: Final = 0.25

# Raw response bodies are logged only at DEBUG. Users enable DEBUG for this
# integration with Home Assistant's standard "Enable debug logging" action,
# which may expose tokens or personal data in the log.
MAX_LOGGED_RESPONSE_LENGTH: Final = 2000


def _log_response_body(action_title: str, response_data: Any) -> None:
    """Log a bounded raw response body at DEBUG."""
    if not _LOGGER.isEnabledFor(logging.DEBUG):
        return

    contents = str(response_data)
    if len(contents) > MAX_LOGGED_RESPONSE_LENGTH:
        contents = contents[: MAX_LOGGED_RESPONSE_LENGTH - 3] + "..."

    _LOGGER.debug(
        f"Raw response body while performing {action_title}: {contents}"
    )


def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    """Return a sane numeric Retry-After value in seconds, if present."""
    if value is None:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _retry_delay(attempt: int, retry_after: Optional[float] = None) -> float:
    """Return bounded exponential backoff with optional Retry-After."""
    base = min(
        API_RETRY_MAX_DELAY,
        API_RETRY_BASE_DELAY * (2 ** (attempt - 1)),
    )
    delay = base + random.uniform(0, base * API_RETRY_JITTER_RATIO)
    if retry_after is not None:
        delay = max(delay, retry_after)
    return min(delay, API_RETRY_MAX_DELAY)


async def _sleep_before_retry(delay: float) -> None:
    """Sleep between attempts; cancellation propagates normally."""
    await asyncio.sleep(delay)


class MeterFailure(NamedTuple):
    """Structured failure metadata for one meter in a dashboard snapshot."""

    key: str
    meter_id: Optional[str]
    meter_type: Optional[str]
    error: str
    label: Optional[str] = None


def meter_failure_key(meter_type: str, meter_id: str) -> str:
    """Return the stable key that identifies one meter across refreshes."""
    return f"{meter_type}:{meter_id}"


def _meter_identity(item_data: Any) -> Optional[Tuple[str, str]]:
    """Return ``(meter_id, meter_type)`` when an item can be reconciled."""
    if not isinstance(item_data, Mapping):
        return None

    meter_id = item_data.get("_uid")
    meter_type = item_data.get("_type")
    if not isinstance(meter_id, str) or not meter_id:
        return None
    if not isinstance(meter_type, str) or not meter_type:
        return None

    return meter_id, meter_type


def _format_meter_error(error: BaseException) -> str:
    """Describe a parse error without embedding unbounded payload content."""
    if isinstance(error, KeyError) and error.args:
        message = f"missing required field {error.args[0]!r}"
    elif isinstance(error, AssertionError):
        message = f"invalid meter data: {error}"
    else:
        message = f"{type(error).__name__}: {error}"
    return message[:MAX_METER_ERROR_LENGTH]


def _identity_failure(
    index: int, item_data: Any, account_type: str, account_id: str
) -> MeterFailure:
    """Build a bounded failure record for an item without usable identity."""
    key = f"unidentified:{account_type}:{account_id}:{index}"
    label = f"item-{index}"
    if not isinstance(item_data, Mapping):
        error = f"meter item {index} is not an object"
    else:
        missing = [
            field
            for field in ("_uid", "_type")
            if not isinstance(item_data.get(field), str)
            or not item_data.get(field)
        ]
        error = "missing required identity: " + ", ".join(missing)

    return MeterFailure(
        key=key,
        meter_id=None,
        meter_type=None,
        error=error,
        label=label,
    )


class TicketFailure(NamedTuple):
    """Structured failure metadata for one ticket in a dashboard snapshot."""

    key: str
    ticket_id: Optional[str]
    ticket_type: Optional[str]
    error: str
    label: Optional[str] = None


def ticket_failure_key(ticket_type: str, ticket_id: str) -> str:
    """Return the stable key that identifies one ticket across refreshes."""
    return f"{ticket_type}:{ticket_id}"


def _ticket_identity(item_data: Any) -> Optional[Tuple[str, str]]:
    """Return ``(ticket_id, ticket_type)`` when an item can be reconciled."""
    if not isinstance(item_data, Mapping):
        return None

    ticket_id = item_data.get("_uid")
    ticket_type = item_data.get("_type")
    if not isinstance(ticket_id, str) or not ticket_id:
        return None
    if not isinstance(ticket_type, str) or not ticket_type:
        return None

    return ticket_id, ticket_type


def _format_ticket_error(error: BaseException) -> str:
    """Describe a parse error without embedding unbounded payload content."""
    if isinstance(error, KeyError) and error.args:
        message = f"missing required field {error.args[0]!r}"
    elif isinstance(error, AssertionError):
        message = f"invalid ticket data: {error}"
    else:
        message = f"{type(error).__name__}: {error}"
    return message[:MAX_TICKET_ERROR_LENGTH]


def _ticket_identity_failure(
    index: int, item_data: Any, account_type: str, account_id: str
) -> TicketFailure:
    """Build a bounded failure record for a ticket without usable identity."""
    key = f"unidentified:{account_type}:{account_id}:{index}"
    label = f"item-{index}"
    if not isinstance(item_data, Mapping):
        error = f"ticket item {index} is not an object"
    else:
        missing = [
            field
            for field in ("_uid", "_type")
            if not isinstance(item_data.get(field), str)
            or not item_data.get(field)
        ]
        error = "missing required identity: " + ", ".join(missing)

    return TicketFailure(
        key=key,
        ticket_id=None,
        ticket_type=None,
        error=error,
        label=label,
    )


class PaymentFailure(NamedTuple):
    """Structured failure metadata for one payment in a dashboard snapshot."""

    key: str
    payment_id: Optional[str]
    payment_type: Optional[str]
    error: str
    label: Optional[str] = None


def _unidentified_payment_key(
    account_type: str, account_id: str, index: int
) -> str:
    """Return a bounded account-scoped key for an unidentifiable payment."""
    return f"unidentified:{account_type}:{account_id}:{index}"


def payment_failure_key(payment_type: str, payment_id: str) -> str:
    """Return the stable key that identifies one payment across refreshes."""
    return f"{payment_type}:{payment_id}"


def _payment_identity(item_data: Any) -> Optional[Tuple[str, str]]:
    """Return ``(payment_id, payment_type)`` when an item can be reconciled."""
    if not isinstance(item_data, Mapping):
        return None

    payment_id = item_data.get("_uid")
    payment_type = item_data.get("_type")
    if not isinstance(payment_id, str) or not payment_id:
        return None
    if not isinstance(payment_type, str) or not payment_type:
        return None

    return payment_id, payment_type


def _format_payment_error(error: BaseException) -> str:
    """Describe a parse error without embedding unbounded payload content."""
    if isinstance(error, KeyError) and error.args:
        message = f"missing required field {error.args[0]!r}"
    elif isinstance(error, AssertionError):
        message = f"invalid payment data: {error}"
    else:
        message = f"{type(error).__name__}: {error}"
    return message[:MAX_PAYMENT_ERROR_LENGTH]


def _payment_identity_failure(
    index: int, item_data: Any, account_type: str, account_id: str
) -> PaymentFailure:
    """Build a bounded failure record for a payment without usable identity."""
    key = _unidentified_payment_key(account_type, account_id, index)
    label = f"item-{index}"
    if not isinstance(item_data, Mapping):
        error = f"payment item {index} is not an object"
    else:
        missing = [
            field
            for field in ("_uid", "_type")
            if not isinstance(item_data.get(field), str)
            or not item_data.get(field)
        ]
        error = "missing required identity: " + ", ".join(missing)

    return PaymentFailure(
        key=key,
        payment_id=None,
        payment_type=None,
        error=error,
        label=label,
    )


def _payment_section_failure(
    account_type: str, account_id: str
) -> PaymentFailure:
    """Build a bounded failure record for a non-list payments section."""
    return PaymentFailure(
        key=f"section:{account_type}:{account_id}",
        payment_id=None,
        payment_type=None,
        error="payments section is not a list",
        label="payments",
    )


class ReceiptFailure(NamedTuple):
    """Structured failure metadata for one receipt in a dashboard snapshot."""

    key: str
    receipt_type: Optional[str]
    period: Optional[date]
    error: str
    label: Optional[str] = None


def _unidentified_receipt_key(
    account_type: str, account_id: str, index: int
) -> str:
    """Return a bounded account-scoped key for an unidentifiable receipt."""
    return f"unidentified:{account_type}:{account_id}:{index}"


def receipt_failure_key(receipt_type: str, period: date) -> str:
    """Return the stable key that identifies one receipt across refreshes."""
    return f"{receipt_type}:{period.isoformat()}"


def _parse_cloud_datetime(value: str) -> datetime:
    """Parse a cloud timestamp, treating an offset-less value as Moscow time."""
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        return MOSCOW_TIMEZONE.localize(timestamp)
    return timestamp


def _prepare_receipt_period(period_value: Any) -> date:
    """Parse a receipt period or raise a field-specific error."""
    if not isinstance(period_value, str) or not period_value:
        raise ValueError("period must be a non-empty ISO date")
    try:
        return datetime.fromisoformat(period_value).date()
    except (TypeError, ValueError) as error:
        raise ValueError("period must be an ISO date") from error


def _receipt_identity(item_data: Any) -> Optional[Tuple[str, date]]:
    """Return ``(receipt_type, period)`` when an item can be reconciled."""
    if not isinstance(item_data, Mapping):
        return None

    receipt_type = item_data.get("_type")
    if not isinstance(receipt_type, str) or not receipt_type:
        return None
    try:
        period = _prepare_receipt_period(item_data.get("period"))
    except (TypeError, ValueError):
        return None

    return receipt_type, period


def _format_receipt_error(error: BaseException) -> str:
    """Describe a parse error without embedding unbounded payload content."""
    if isinstance(error, KeyError) and error.args:
        message = f"missing required field {error.args[0]!r}"
    elif isinstance(error, AssertionError):
        message = f"invalid receipt data: {error}"
    else:
        message = f"{type(error).__name__}: {error}"
    return message[:MAX_RECEIPT_ERROR_LENGTH]


def _receipt_identity_failure(
    index: int, item_data: Any, account_type: str, account_id: str
) -> ReceiptFailure:
    """Build a bounded failure record for a receipt without usable identity."""
    key = _unidentified_receipt_key(account_type, account_id, index)
    label = f"item-{index}"
    if not isinstance(item_data, Mapping):
        error = f"receipt item {index} is not an object"
    else:
        problems: List[str] = []
        receipt_type = item_data.get("_type")
        if not isinstance(receipt_type, str) or not receipt_type:
            problems.append("_type")

        period_value = item_data.get("period")
        if not isinstance(period_value, str) or not period_value:
            problems.append("period")
        else:
            try:
                _prepare_receipt_period(period_value)
            except (TypeError, ValueError):
                problems.append("period")

        error = "missing or invalid identity: " + ", ".join(problems)

    return ReceiptFailure(
        key=key,
        receipt_type=None,
        period=None,
        error=error,
        label=label,
    )


def _receipt_section_failure(
    account_type: str, account_id: str
) -> ReceiptFailure:
    """Build a bounded failure record for a non-list receipts section."""
    return ReceiptFailure(
        key=f"section:{account_type}:{account_id}",
        receipt_type=None,
        period=None,
        error="receipts section is not a list",
        label="receipts",
    )


def _validate_receipt_number(value: Any, field_name: str) -> None:
    """Reject non-numeric receipt values with a field-specific error."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be numeric")


def get_random_device_name() -> str:
    return "".join(
        random.choices(string.ascii_uppercase + string.digits, k=random.randint(4, 8))
    )


class PikComfortException(Exception):
    pass


class RequestError(PikComfortException):
    def __str__(self) -> str:
        return self.args[0]

    @property
    def status(self) -> Optional[int]:
        """Return the HTTP status the server responded with, if known."""
        return self.args[1] if len(self.args) > 1 else None


class PikComfortAuthError(RequestError):
    """Raised when the server rejects the authentication token."""


class ServerError(RequestError):
    @property
    def error_code(self) -> str:
        return self.args[3]

    @property
    def error_message(self) -> Optional[str]:
        return self.args[4]


def is_auth_error(error: BaseException) -> bool:
    """Return True when the stored credentials must be replaced.

    Covers both answers the API uses for an unusable token: HTTP 401/403 and
    an error body with an authentication-related code. The real cloud answers
    with 401 ``{"code": "authentication_failed"}``; the fake one also uses the
    ``auth_invalid`` code for non-401 responses.
    """
    if isinstance(error, PikComfortAuthError):
        return True
    if isinstance(error, RequestError) and error.status in (401, 403):
        return True
    if isinstance(error, ServerError) and error.error_code in AUTH_ERROR_CODES:
        return True
    return False


class PikComfortAPI:
    ORIGIN_PIK_URL: ClassVar[str] = "https://new.pik-comfort.ru/"
    # The override is meant for local development and tests: point the
    # integration at a fake cloud instead of the real one.
    BASE_PIK_URL: ClassVar[str] = os.environ.get(
        "PIK_COMFORT_BASE_URL", DEFAULT_BASE_URL
    )
    # The cloud expects requests from the official Android app. These headers
    # are sent with every request because the aiohttp session is shared with
    # Home Assistant and must keep its own defaults.
    APP_HEADERS: ClassVar[Mapping[str, str]] = {
        "X-Source": "Android",
        aiohttp.hdrs.USER_AGENT: "okhttp/4.4.1",
        "Origin": ORIGIN_PIK_URL,
    }

    def __init__(
            self,
            username: Optional[str] = None,
            token: Optional[str] = None,
            authentication_ttl: int = 31536000,
            *,
            session: aiohttp.ClientSession,
            device_name: Optional[str] = None,
            base_url: Optional[str] = None,
            version_name: str = DEFAULT_VERSION_NAME,
            version_code: int = DEFAULT_VERSION_CODE,
            sdk_version: int = DEFAULT_SDK_VERSION,
    ) -> None:
        self.username = username
        self.token = token
        self._authentication_ttl = authentication_ttl
        # An explicit URL makes the entry independent of the environment and
        # lets several entries talk to different backends.
        self.base_url = (base_url or self.BASE_PIK_URL).rstrip("/")

        self.sdk_version = sdk_version
        self.device_name = device_name or get_random_device_name()
        self.version_name = version_name
        self.version_code = version_code

        self._info: Optional[InfoResult] = None

        self._user_id: Optional[str] = None
        self._classifiers: Optional[List[TicketClassifier]] = None

        # The session is owned by Home Assistant (or by the caller in tests
        # and scripts) and must not be closed by this object.
        self._session = session

        # Bound the N+1 dashboard/account burst for this API instance. The
        # semaphore is acquired per HTTP attempt and released before any retry
        # backoff, so sleeping attempts do not consume a slot.
        self._request_semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

    def __repr__(self) -> str:
        return (
            f"<{self.__class__.__name__}("
            f"username={repr(self.username)}, "
            f"is_authenticated={self.is_authenticated}"
            f">"
        )

    def __str__(self) -> str:
        return f"{self.__class__.__name__}({self.username}, {self.is_authenticated})"

    @property
    def classifiers(self) -> Optional[List["TicketClassifier"]]:
        return self._classifiers

    @property
    def is_authenticated(self) -> bool:
        return self.token is not None

    @property
    def info(self) -> Optional["InfoResult"]:
        return self._info

    @staticmethod
    async def _read_body(response: aiohttp.ClientResponse) -> Any:
        """Read a response body that may or may not be JSON."""
        try:
            return await response.json()
        except (aiohttp.ClientError, ValueError):
            pass

        try:
            return await response.text()
        except (aiohttp.ClientError, UnicodeDecodeError):
            return None

    @asynccontextmanager
    async def _limited_request(self, method: str, url: str, **kwargs):
        """Run one HTTP attempt while holding a per-instance concurrency slot.

        The slot is held for the request and its body read, then released
        before retry backoff. Error and cancellation exits release it too.
        """
        async with self._request_semaphore:
            # noinspection PyArgumentList
            async with self._session.request(
                method, url, **kwargs
            ) as response:
                yield response

    async def async_request(
            self,
            sub_url: str,
            *,
            authenticated: Optional[bool] = None,
            action_title: Optional[str] = None,
            expected_status: Optional[int] = 200,
            method: Optional[str] = None,
            **kwargs,
    ):
        full_url = self.base_url + sub_url

        if action_title is None:
            action_title = f"request to {full_url}"

        if authenticated is True and not self.is_authenticated:
            _LOGGER.error(
                f"[{self}] Account is not authenticated during {action_title}"
            )
            raise PikComfortException("Account is not authenticated")

        headers = CIMultiDict(self.APP_HEADERS)
        if authenticated is not False and self.is_authenticated:
            headers[aiohttp.hdrs.AUTHORIZATION] = "Token " + self.token
        if "headers" in kwargs:
            headers.update(kwargs["headers"])
        kwargs["headers"] = headers

        if method is None:
            if "data" in kwargs or "json" in kwargs:
                method = aiohttp.hdrs.METH_POST
            else:
                method = aiohttp.hdrs.METH_GET

        if kwargs.get("timeout") is None:
            kwargs["timeout"] = aiohttp.ClientTimeout(
                total=API_REQUEST_TIMEOUT
            )
        timeout_total = getattr(kwargs["timeout"], "total", None)

        can_retry = method == aiohttp.hdrs.METH_GET

        for attempt in range(1, API_MAX_ATTEMPTS + 1):
            response_status = None
            response_data = None
            retry_delay = None

            _LOGGER.debug(
                f"[{self}] Performing {action_title} "
                f"({method} request to: {full_url})"
            )
            try:
                async with self._limited_request(
                    method, full_url, **kwargs
                ) as response:
                    response_status = response.status

                    if response_status in (401, 403):
                        response_contents = await self._read_body(response)
                        _LOGGER.error(
                            f"[{self}] Authentication rejected while performing "
                            f"{action_title} (status: {response_status})"
                        )
                        _log_response_body(action_title, response_contents)
                        raise PikComfortAuthError(
                            "Authentication rejected",
                            response_status,
                            response_contents,
                        )

                    if (
                        expected_status is not None
                        and response_status != expected_status
                    ):
                        response_contents = await self._read_body(response)
                        error_code = (
                            response_contents.get("code")
                            if isinstance(response_contents, dict)
                            else None
                        )
                        is_auth_failure = (
                            isinstance(error_code, str)
                            and error_code in AUTH_ERROR_CODES
                        )

                        if (
                            can_retry
                            and attempt < API_MAX_ATTEMPTS
                            and response_status in RETRYABLE_STATUSES
                            and not is_auth_failure
                        ):
                            retry_after = _parse_retry_after(
                                response.headers.get("Retry-After")
                            )
                            retry_delay = _retry_delay(
                                attempt, retry_after
                            )
                        elif error_code is not None:
                            error_message = response_contents.get("message")
                            _LOGGER.error(
                                f"[{self}] Server error while performing "
                                f"{action_title} (status: {response_status}, "
                                f"code: {error_code})"
                            )
                            _log_response_body(action_title, response_contents)
                            raise ServerError(
                                "Server error",
                                response_status,
                                response_contents,
                                error_code,
                                error_message,
                            )
                        else:
                            _LOGGER.error(
                                f"[{self}] Unexpected response while performing "
                                f"{action_title} (status: {response_status})"
                            )
                            _log_response_body(action_title, response_contents)
                            raise RequestError(
                                "Unexpected response",
                                response_status,
                                response_contents,
                            )

                    if retry_delay is None:
                        try:
                            response_data = await response.json()
                        except (aiohttp.ClientError, ValueError) as error:
                            _LOGGER.error(
                                f"[{self}] Invalid response body while performing "
                                f"{action_title} (status: {response_status}): {error}"
                            )
                            raise RequestError(
                                "Invalid response body", response_status, None
                            ) from error

            except asyncio.TimeoutError as error:
                if can_retry and attempt < API_MAX_ATTEMPTS:
                    retry_delay = _retry_delay(attempt)
                else:
                    _LOGGER.error(
                        f"[{self}] Timeout performing {action_title} "
                        f"(total timeout: {timeout_total})"
                    )
                    raise RequestError(
                        "Timeout error", None, None
                    ) from error

            except aiohttp.ClientConnectionError as error:
                if can_retry and attempt < API_MAX_ATTEMPTS:
                    retry_delay = _retry_delay(attempt)
                else:
                    _LOGGER.error(
                        f"[{self}] Error performing {action_title}: {error}"
                    )
                    raise RequestError(
                        "Client error", response_status, response_data
                    ) from error

            except aiohttp.ClientError as error:
                _LOGGER.error(
                    f"[{self}] Error performing {action_title}: {error}"
                )
                raise RequestError(
                    "Client error", response_status, response_data
                ) from error

            if retry_delay is not None:
                _LOGGER.debug(
                    f"[{self}] Retrying {action_title} after attempt "
                    f"{attempt}/{API_MAX_ATTEMPTS} in {retry_delay:.2f}s"
                )
                await _sleep_before_retry(retry_delay)
                continue

            _log_response_body(action_title, response_data)

            return response_data

        raise RequestError(
            "Retry attempts exhausted", response_status, response_data
        )

    async def async_authenticate(self, password: str, ttl: Optional[int] = None) -> None:
        if self.username is None:
            raise PikComfortException("Username is not set")

        authentication_ttl = self._authentication_ttl if ttl is None else ttl
        data = {
            "username": self.username,
            "password": password,
        }
        if authentication_ttl is not None:
            data["ttl"] = authentication_ttl

        resp_data = await self.async_request(
            "/api-token-auth/",
            data=data,
            action_title="authentication with password",
            authenticated=False,
        )

        try:
            user_id = resp_data["user"]
            token = resp_data["token"]
        except (KeyError, TypeError) as error:
            _LOGGER.error(
                f"[{self}] Could not extract user/token information "
                f"({type(error).__name__}: {error})"
            )
            _log_response_body("authentication with password", resp_data)
            raise PikComfortException("Did not retrieve user/token information")
        else:
            self._user_id = user_id
            self.token = token

    async def async_update_info(self) -> "InfoResult":
        response_data = await self.async_request(
            "/api/v20/aggregate/dashboard/",
            params={"notifications_size": "0"},
            action_title="data retrieval",
            authenticated=True,
        )

        info_data = response_data
        info_object = self._info

        if info_object is None:
            info_object = await InfoResult.create_from_json(info_data, self)
            self._info = info_object
        else:
            await info_object.update_from_json(info_data)

        return info_object

    async def async_update_classifiers(self) -> List["TicketClassifier"]:
        response_data = await self.async_request(
            "/api/v3/classifier-list/",
            params={"page_size": 500},
            action_title="classifiers retrieval",
            authenticated=True,
        )

        current_classifiers = self._classifiers
        if current_classifiers is None:
            current_classifiers = await TicketClassifier.create_from_json_list(
                response_data["results"], self
            )
            self._classifiers = current_classifiers
        else:
            await TicketClassifier.update_list_with_models(
                current_classifiers, response_data["results"], self
            )

        return current_classifiers

    async def async_create_ticket(
            self,
            classifier_id: str,
            description: str,
            account_id: Optional[str] = None,
            *,
            check_account: bool = True,
            check_classifier: bool = True,
    ):
        if account_id is None or check_account:
            info = self.info
            if info is None:
                raise PikComfortException("Information must be updated")

            accounts = info.accounts
            if account_id is None and len(accounts) > 1:
                raise PikComfortException("More than one account to guess")
            elif not accounts:
                raise PikComfortException("No account to derive ID from")
            if account_id is None:
                account_id = next(iter(accounts)).id
            else:
                found_account = None
                for account in info.accounts:
                    if account.id == account_id:
                        found_account = account
                        break

                if found_account is None:
                    raise PikComfortException("No matching account within info")

        if check_classifier:
            classifiers = self._classifiers
            if classifiers is None:
                raise PikComfortException("Classifiers must be updated")

            found_classifier = None
            for classifier in classifiers:
                if classifier.id == classifier_id:
                    found_classifier = classifier
                    break

            if found_classifier is None:
                raise PikComfortException("Classifier was not found")

            children = found_classifier.children
            if children:
                _LOGGER.error(
                    f'Classifier with ID "{found_classifier.id}" contains '
                    f"{len(children)} children. Requests are expected "
                    f"to be made using classifiers without children."
                )
                raise PikComfortException("Classifier contains children")

        moscow_time = datetime.now(tz=MOSCOW_TIMEZONE)
        return await PikComfortTicket.create_from_json(
            await self.async_request(
                "/api/v3/ticket-list/",
                data={
                    "classifier_id": classifier_id,
                    "technical_data": (
                        f"MobileApp, "
                        f"Android SDK {self.sdk_version}, "
                        f"{self.device_name}, "
                        f"version name: {self.version_name} "
                        f"version code: {self.version_code}, "
                        f"{moscow_time.strftime('%d.%m.%Y %H:%M:%S')} "
                        f"Москва, стандартное время"
                    ),
                    "account_id": account_id,
                    "description": description,
                },
            ),
            self,
        )


@attr.s(slots=True)
class _BaseModel(ABC):
    api: PikComfortAPI = attr.ib(repr=False)

    @classmethod
    @abstractmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        raise NotImplementedError

    @abstractmethod
    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        raise NotImplementedError

    @classmethod
    async def create_from_json_list(
            cls, json_data_list: Iterable[Mapping[str, Any]], api_object: PikComfortAPI
    ):
        return list(await asyncio.gather(*[
            cls.create_from_json(json_data, api_object) for json_data in json_data_list
        ]))


_T = TypeVar("_T")


@attr.s(slots=True)
class _BaseIdentifiableModel(_BaseModel, ABC):
    id: str = attr.ib()
    type: str = attr.ib()

    @classmethod
    async def update_list_with_models(
            cls: Type[_T],
            target_list: List[_T],
            json_data_list: List[Mapping[str, Any]],
            api_object: PikComfortAPI,
    ) -> None:
        cleanup: Set[Tuple[str, str]] = set()
        for item_data in json_data_list:
            object_id, object_type = item_data["_uid"], item_data["_type"]
            cleanup.add((object_id, object_type))
            current_object = None

            for existing_object in target_list:
                if (
                        existing_object.type == object_type
                        and existing_object.id == object_id
                ):
                    current_object = existing_object
                    break

            if current_object is None:
                target_list.append(await cls.create_from_json(item_data, api_object))

            else:
                await current_object.update_from_json(item_data)

        for current_object in tuple(reversed(target_list)):
            if (current_object.id, current_object.type) not in cleanup:
                target_list.remove(current_object)
            else:
                cleanup.remove((current_object.id, current_object.type))


@attr.s(slots=True)
class InfoResult(_BaseIdentifiableModel):
    # phone: str = attr.ib()
    # gender: str = attr.ib()
    # first_name: str = attr.ib()
    # middle_name: str = attr.ib()
    # last_name: str = attr.ib()
    # snils: Optional[str] = attr.ib()
    # passport_type: Optional[str] = attr.ib()
    # passport_number: Optional[str] = attr.ib()
    # birth_date: str = attr.ib()
    # email: Optional[str] = attr.ib()
    email_verified: bool = attr.ib()
    accounts: List["PikComfortAccount"] = attr.ib()
    completed_tutorials: List[str] = attr.ib()
    hot_categories: List["HotCategory"] = attr.ib()

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        accounts = await PikComfortAccount.create_from_json_list(
            await cls.request_accounts(api_object, json_data["accounts"]), api_object
        )

        return cls(
            api=api_object,
            id=json_data["_uid"],
            type=json_data["_type"],
            # phone=json_data["phone"],
            # gender=json_data["gender"],
            # first_name=json_data["first_name"],
            # middle_name=json_data["middle_name"],
            # last_name=json_data["last_name"],
            # snils=json_data["snils"],
            # passport_type=json_data["passport_type"],
            # passport_number=json_data["passport_number"],
            # birth_date=json_data["birth_date"],
            # email=json_data["email"],
            email_verified=json_data["email_verified"],
            # These attributes will be filled afterwards
            accounts=accounts,
            completed_tutorials=[
                # @TODO
            ],
            hot_categories=[
                # @TODO
            ],
        )

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        await PikComfortAccount.update_list_with_models(
            self.accounts, await self.request_accounts(self.api, json_data["accounts"]), self.api
        )

        self.id = json_data["_uid"]
        self.type = json_data["_type"]
        # self.phone = json_data["phone"]
        # self.gender = json_data["gender"]
        # self.first_name = json_data["first_name"]
        # self.middle_name = json_data["middle_name"]
        # self.last_name = json_data["last_name"]
        # self.snils = json_data["snils"]
        # self.passport_type = json_data["passport_type"]
        # self.passport_number = json_data["passport_number"]
        # self.birth_date = json_data["birth_date"]
        # self.email = json_data["email"]
        self.email_verified = json_data["email_verified"]

    @classmethod
    async def request_accounts(cls, api_object, dashboard_list: List[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
        accounts_json_data = list(await asyncio.gather(*[api_object.async_request(
            f"/api/v20/aggregate/accounts/{dashboard['_uid']}",
            params={"tickets_size": "10"},
            action_title="data retrieval",
            authenticated=True,
        ) for dashboard in dashboard_list]))

        return accounts_json_data


def _prepare_account_sections(
    json_data: Mapping[str, Any],
) -> Tuple[List[Mapping[str, Any]], Optional[Mapping[str, Any]]]:
    """Extract optional account sections without assuming their schema.

    The cloud returns ``notifications`` as a list and ``insurance`` as either
    an object or ``null``. No entity consumes them yet, so they are stored as
    plain JSON objects instead of speculative typed models.
    """
    notifications = [
        dict(item)
        for item in json_data.get("notifications") or []
        if isinstance(item, Mapping)
    ]
    insurance_data = json_data.get("insurance")
    insurance = (
        dict(insurance_data) if isinstance(insurance_data, Mapping) else None
    )
    return notifications, insurance


@attr.s(slots=True)
class PikComfortAccount(_BaseIdentifiableModel):
    banned: bool = attr.ib()
    address: str = attr.ib()
    premise_number: str = attr.ib()
    has_account_number: bool = attr.ib()
    import_id: str = attr.ib()
    number: Optional[str] = attr.ib()
    debt: float = attr.ib()
    userpayment_in_processing: float = attr.ib()
    bill_type: str = attr.ib()
    brand_code: str = attr.ib()
    is_active: bool = attr.ib()
    is_moe: bool = attr.ib()
    is_prepaid: bool = attr.ib()
    next_receipt_date: Optional[str] = attr.ib()
    is_partial_pay_available: bool = attr.ib()
    pay_methods_available: List[str] = attr.ib()
    terminal_key: Optional[str] = attr.ib()
    available_services: List[str] = attr.ib()
    tickets_count: int = attr.ib()
    tickets_are_viewed: bool = attr.ib()
    pik_rent_available: bool = attr.ib()
    # requisites: None = attr.ib()
    final_payment_date: Optional[str] = attr.ib()
    final_reading_date: Optional[str] = attr.ib()
    chat_state: int = attr.ib()
    chat_schedule_description: str = attr.ib()
    emergency_phone_number: Optional[str] = attr.ib()
    last_readings_date: Optional[date] = attr.ib()
    last_turnover_date: Optional[date] = attr.ib()
    linked_at: datetime = attr.ib()
    premise: "PikComfortPremise" = attr.ib()
    building: "PikComfortBuilding" = attr.ib()
    address_formats: "PikComfortAddressFormat" = attr.ib()
    # notifications: List[Any] = attr.ib()
    payments: List["PikComfortPayment"] = attr.ib()
    receipts: List["PikComfortReceipt"] = attr.ib()
    meters: List["PikComfortMeter"] = attr.ib()
    notifications: List[Mapping[str, Any]] = attr.ib()
    tickets: List["PikComfortTicket"] = attr.ib()
    insurance: Optional[Mapping[str, Any]] = attr.ib(default=None)
    meter_failures: Dict[str, MeterFailure] = attr.ib(factory=dict)
    ticket_failures: Dict[str, TicketFailure] = attr.ib(factory=dict)
    payment_failures: Dict[str, PaymentFailure] = attr.ib(factory=dict)
    payment_section_complete: bool = attr.ib(default=True)
    receipt_failures: Dict[str, ReceiptFailure] = attr.ib(factory=dict)
    receipt_section_complete: bool = attr.ib(default=True)

    def meter_failure(
        self, meter_type: str, meter_id: str
    ) -> Optional[MeterFailure]:
        """Return the failure recorded for a meter in the latest snapshot."""
        return self.meter_failures.get(meter_failure_key(meter_type, meter_id))

    def ticket_failure(
        self, ticket_type: str, ticket_id: str
    ) -> Optional[TicketFailure]:
        """Return the failure recorded for a ticket in the latest snapshot."""
        return self.ticket_failures.get(
            ticket_failure_key(ticket_type, ticket_id)
        )

    def payment_failure(
        self, payment_type: str, payment_id: str
    ) -> Optional[PaymentFailure]:
        """Return the failure recorded for a payment in the latest snapshot."""
        return self.payment_failures.get(
            payment_failure_key(payment_type, payment_id)
        )

    @property
    def payments_are_authoritative(self) -> bool:
        """Return whether the current payment data may be treated as latest."""
        return self.payment_section_complete and not self.payment_failures

    def receipt_failure(
        self, receipt_type: str, period: date
    ) -> Optional[ReceiptFailure]:
        """Return the failure recorded for a receipt in the latest snapshot."""
        return self.receipt_failures.get(
            receipt_failure_key(receipt_type, period)
        )

    @property
    def receipts_are_authoritative(self) -> bool:
        """Return whether the current receipt data may be treated as latest."""
        return self.receipt_section_complete and not self.receipt_failures

    @property
    def last_payment(self) -> Optional["PikComfortPayment"]:
        if not self.payments_are_authoritative:
            return None

        try:
            # noinspection PyUnresolvedReferences
            return next(
                iter(
                    sorted(
                        enumerate(self.payments),
                        key=lambda x: (x[1].timestamp, -x[0]),
                        reverse=True,
                    )
                )
            )[1]
        except StopIteration:
            return None

    @property
    def last_receipt(self) -> Optional["PikComfortReceipt"]:
        if not self.receipts_are_authoritative:
            return None

        try:
            # noinspection PyUnresolvedReferences
            return next(
                iter(
                    sorted(
                        enumerate(self.receipts),
                        key=lambda x: (x[1].period, -x[0]),
                        reverse=True,
                    )
                )
            )[1]
        except StopIteration:
            return None

    @classmethod
    def _prepare_dates(
            cls, json_data: Mapping[str, Any]
    ) -> Tuple[Optional[date], Optional[date], datetime]:
        last_readings_date = (
            datetime.fromisoformat(json_data["last_readings_date"]).date()
            if json_data.get("last_readings_date")
            else None
        )
        last_turnover_date = (
            datetime.fromisoformat(json_data["last_turnover_date"]).date()
            if json_data.get("last_turnover_date")
            else None
        )
        linked_at = _parse_cloud_datetime(json_data["linked_at"])

        return last_readings_date, last_turnover_date, linked_at

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        last_readings_date, last_turnover_date, linked_at = cls._prepare_dates(
            json_data
        )

        premise = await PikComfortPremise.create_from_json(json_data["premise"], api_object)
        address_formats = await PikComfortAddressFormat.create_from_json(
            json_data["address_formats"], api_object
        )
        building = await PikComfortBuilding.create_from_json(
            json_data["building"], api_object
        )

        tickets, ticket_failures = (
            await PikComfortTicket.create_from_json_list_resilient(
                json_data["tickets"],
                api_object,
                json_data["_type"],
                json_data["_uid"],
            )
        )
        (
            receipts,
            receipt_failures,
            receipt_section_complete,
        ) = await PikComfortReceipt.create_from_json_list_resilient(
            json_data.get("receipts"),
            api_object,
            json_data["_type"],
            json_data["_uid"],
        )
        meters, meter_failures = (
            await PikComfortMeter.create_from_json_list_resilient(
                json_data["meters"],
                api_object,
                json_data["_type"],
                json_data["_uid"],
            )
        )
        (
            payments,
            payment_failures,
            payment_section_complete,
        ) = await PikComfortPayment.create_from_json_list_resilient(
            json_data.get("payments"),
            api_object,
            json_data["_type"],
            json_data["_uid"],
        )
        notifications, insurance = _prepare_account_sections(json_data)

        return cls(
            api=api_object,
            id=json_data["_uid"],
            type=json_data["_type"],
            banned=json_data["banned"],
            address=json_data["address"],
            premise_number=json_data["premise_number"],
            has_account_number=json_data["has_account_number"],
            import_id=json_data["import_id"],
            number=json_data.get("number") or None,
            debt=json_data["debt"],
            last_readings_date=last_readings_date,
            last_turnover_date=last_turnover_date,
            userpayment_in_processing=json_data["userpayment_in_processing"],
            bill_type=json_data["bill_type"],
            brand_code=json_data["brand_code"],
            is_active=json_data["is_active"],
            is_moe=json_data["is_moe"],
            is_prepaid=json_data["is_prepaid"],
            next_receipt_date=json_data["next_receipt_date"],
            is_partial_pay_available=json_data["is_partial_pay_available"],
            pay_methods_available=json_data["pay_methods_available"],
            terminal_key=json_data["terminal_key"],
            available_services=json_data["available_services"],
            tickets_count=json_data["tickets_count"],
            tickets_are_viewed=json_data["tickets_are_viewed"],
            pik_rent_available=json_data["pik_rent_available"],
            # requisites=account_data["requisites"],
            final_payment_date=json_data["final_payment_date"],
            final_reading_date=json_data["final_reading_date"],
            chat_state=json_data["chat_state"],
            chat_schedule_description=json_data["chat_schedule_description"],
            emergency_phone_number=json_data["emergency_phone_number"],
            linked_at=linked_at,
            premise=premise,
            address_formats=address_formats,
            building=building,
            # Filled later on
            tickets=tickets,
            receipts=receipts,
            meters=meters,
            payments=payments,
            notifications=notifications,
            insurance=insurance,
            meter_failures=meter_failures,
            ticket_failures=ticket_failures,
            payment_failures=payment_failures,
            payment_section_complete=payment_section_complete,
            receipt_failures=receipt_failures,
            receipt_section_complete=receipt_section_complete,
        )

    async def _async_update_meters(
        self, json_data_list: Iterable[Mapping[str, Any]]
    ) -> None:
        """Rebuild meters atomically, isolating a malformed meter."""
        existing_by_key: Dict[Tuple[str, str], PikComfortMeter] = {
            (meter.type, meter.id): meter for meter in self.meters
        }
        candidates: List[PikComfortMeter] = []
        failures: Dict[str, MeterFailure] = {}
        previous_failures = self.meter_failures
        matched: Set[Tuple[str, str]] = set()
        seen_keys: Set[str] = set()
        section_is_complete = True

        for index, item_data in enumerate(json_data_list):
            identity = _meter_identity(item_data)
            if identity is None:
                section_is_complete = False
                failure = _identity_failure(
                    index, item_data, self.type, self.id
                )
                failures[failure.key] = failure
                continue

            meter_id, meter_type = identity
            identity_key = (meter_type, meter_id)
            key = meter_failure_key(meter_type, meter_id)
            seen_keys.add(key)
            existing = existing_by_key.get(identity_key)

            try:
                # Build a fresh candidate instead of mutating the old object,
                # so a partial failure cannot leave mixed old/new readings.
                candidate = await PikComfortMeter.create_from_json(
                    item_data, self.api
                )
            except METER_PARSE_ERRORS as error:
                section_is_complete = False
                failures[key] = MeterFailure(
                    key=key,
                    meter_id=meter_id,
                    meter_type=meter_type,
                    error=_format_meter_error(error),
                )
                if existing is not None:
                    candidates.append(existing)
                    matched.add(identity_key)
            else:
                candidates.append(candidate)
                matched.add(identity_key)

        if not section_is_complete:
            # An incomplete section is not authoritative for deletion: an old
            # meter absent from the parsed subset may belong to a bad item.
            for identity_key, existing in existing_by_key.items():
                if identity_key not in matched:
                    candidates.append(existing)
                    key = meter_failure_key(*identity_key)
                    failures[key] = previous_failures.get(
                        key,
                        MeterFailure(
                            key=key,
                            meter_id=existing.id,
                            meter_type=existing.type,
                            error=UNCONFIRMED_METER_ERROR,
                        ),
                    )

            # A failed identity absent from a non-authoritative section is not
            # proven to have disappeared, so keep its repair until a complete
            # snapshot can clear it.
            for key, previous in previous_failures.items():
                if key not in seen_keys and key not in failures:
                    failures[key] = previous

        self.meters = candidates
        self.meter_failures = failures

    async def _async_update_tickets(
        self, json_data_list: Iterable[Mapping[str, Any]]
    ) -> None:
        """Rebuild tickets atomically, isolating a malformed ticket."""
        existing_by_key: Dict[Tuple[str, str], PikComfortTicket] = {
            (ticket.type, ticket.id): ticket for ticket in self.tickets
        }
        candidates: List[PikComfortTicket] = []
        failures: Dict[str, TicketFailure] = {}
        previous_failures = self.ticket_failures
        matched: Set[Tuple[str, str]] = set()
        seen_keys: Set[str] = set()
        section_is_complete = True

        for index, item_data in enumerate(json_data_list):
            identity = _ticket_identity(item_data)
            if identity is None:
                section_is_complete = False
                failure = _ticket_identity_failure(
                    index, item_data, self.type, self.id
                )
                failures[failure.key] = failure
                continue

            ticket_id, ticket_type = identity
            identity_key = (ticket_type, ticket_id)
            key = ticket_failure_key(ticket_type, ticket_id)
            seen_keys.add(key)
            existing = existing_by_key.get(identity_key)

            try:
                # Build a fresh candidate instead of mutating the old object,
                # so a partial failure cannot leave mixed old/new data.
                candidate = await PikComfortTicket.create_from_json(
                    item_data, self.api
                )
            except TICKET_PARSE_ERRORS as error:
                section_is_complete = False
                failures[key] = TicketFailure(
                    key=key,
                    ticket_id=ticket_id,
                    ticket_type=ticket_type,
                    error=_format_ticket_error(error),
                )
                if existing is not None:
                    candidates.append(existing)
                    matched.add(identity_key)
            else:
                candidates.append(candidate)
                matched.add(identity_key)

        if not section_is_complete:
            # An incomplete section is not authoritative for deletion: an old
            # ticket absent from the parsed subset may belong to a bad item.
            for identity_key, existing in existing_by_key.items():
                if identity_key not in matched:
                    candidates.append(existing)
                    key = ticket_failure_key(*identity_key)
                    failures[key] = previous_failures.get(
                        key,
                        TicketFailure(
                            key=key,
                            ticket_id=existing.id,
                            ticket_type=existing.type,
                            error=UNCONFIRMED_TICKET_ERROR,
                        ),
                    )

            # A failed identity absent from a non-authoritative section is not
            # proven to have disappeared, so keep its repair until a complete
            # snapshot can clear it.
            for key, previous in previous_failures.items():
                if key not in seen_keys and key not in failures:
                    failures[key] = previous

        self.tickets = candidates
        self.ticket_failures = failures

    async def _async_update_payments(
        self, json_data_list: Iterable[Mapping[str, Any]]
    ) -> None:
        """Rebuild payments atomically, isolating a malformed payment item."""
        existing_by_key: Dict[Tuple[str, str], PikComfortPayment] = {
            (payment.type, payment.id): payment
            for payment in self.payments
        }
        candidates: List[PikComfortPayment] = []
        failures: Dict[str, PaymentFailure] = {}
        previous_failures = self.payment_failures
        matched: Set[Tuple[str, str]] = set()
        seen_keys: Set[str] = set()
        section_is_complete = True

        if not isinstance(json_data_list, list):
            section_is_complete = False
            failure = _payment_section_failure(self.type, self.id)
            failures[failure.key] = failure
            json_data_list = []

        for index, item_data in enumerate(json_data_list):
            # Track the item position as well as its identity so a previous
            # unidentified failure is cleared when that item becomes readable.
            seen_keys.add(_unidentified_payment_key(self.type, self.id, index))
            identity = _payment_identity(item_data)
            if identity is None:
                section_is_complete = False
                failure = _payment_identity_failure(
                    index, item_data, self.type, self.id
                )
                failures[failure.key] = failure
                continue

            payment_id, payment_type = identity
            identity_key = (payment_type, payment_id)
            key = payment_failure_key(payment_type, payment_id)
            seen_keys.add(key)
            existing = existing_by_key.get(identity_key)

            try:
                # Build a fresh candidate instead of mutating the old object,
                # so a partial failure cannot leave mixed old/new data.
                candidate = await PikComfortPayment.create_from_json(
                    item_data, self.api
                )
            except PAYMENT_PARSE_ERRORS as error:
                section_is_complete = False
                failures[key] = PaymentFailure(
                    key=key,
                    payment_id=payment_id,
                    payment_type=payment_type,
                    error=_format_payment_error(error),
                )
                if existing is not None:
                    candidates.append(existing)
                    matched.add(identity_key)
            else:
                candidates.append(candidate)
                matched.add(identity_key)

        if not section_is_complete:
            # Retain old payments that cannot be confirmed as disappeared. Do
            # not invent a failure per unmatched payment: the actual section
            # or item failure already keeps the last payment unavailable.
            for identity_key, existing in existing_by_key.items():
                if identity_key not in matched:
                    candidates.append(existing)

            # Carry previous failures across incomplete sections until a
            # complete response proves recovery or disappearance.
            for key, previous in previous_failures.items():
                if key not in seen_keys and key not in failures:
                    failures[key] = previous

        self.payments = candidates
        self.payment_failures = failures
        self.payment_section_complete = section_is_complete

    async def _async_update_receipts(
        self, json_data_list: Any
    ) -> None:
        """Rebuild receipts atomically, isolating a malformed receipt item."""
        existing_by_key: Dict[Tuple[str, date], PikComfortReceipt] = {
            (receipt.type, receipt.period): receipt
            for receipt in self.receipts
        }
        candidates: List[PikComfortReceipt] = []
        failures: Dict[str, ReceiptFailure] = {}
        previous_failures = self.receipt_failures
        matched: Set[Tuple[str, date]] = set()
        seen_keys: Set[str] = set()
        section_is_complete = True

        if not isinstance(json_data_list, list):
            section_is_complete = False
            failure = _receipt_section_failure(self.type, self.id)
            failures[failure.key] = failure
            json_data_list = []

        for index, item_data in enumerate(json_data_list):
            # Track the item position as well as its identity so a previous
            # unidentified failure is cleared when that item becomes readable.
            seen_keys.add(_unidentified_receipt_key(self.type, self.id, index))
            identity = _receipt_identity(item_data)
            if identity is None:
                section_is_complete = False
                failure = _receipt_identity_failure(
                    index, item_data, self.type, self.id
                )
                failures[failure.key] = failure
                continue

            receipt_type, period = identity
            identity_key = (receipt_type, period)
            key = receipt_failure_key(receipt_type, period)
            seen_keys.add(key)
            existing = existing_by_key.get(identity_key)

            try:
                # Build a fresh candidate instead of mutating the old object,
                # so a partial failure cannot leave mixed old/new data.
                candidate = await PikComfortReceipt.create_from_json(
                    item_data, self.api
                )
            except RECEIPT_PARSE_ERRORS as error:
                section_is_complete = False
                failures[key] = ReceiptFailure(
                    key=key,
                    receipt_type=receipt_type,
                    period=period,
                    error=_format_receipt_error(error),
                )
                if existing is not None:
                    candidates.append(existing)
                    matched.add(identity_key)
            else:
                candidates.append(candidate)
                matched.add(identity_key)

        if not section_is_complete:
            # Retain old receipts that cannot be confirmed as disappeared. Do
            # not invent a failure per unmatched receipt: the actual section
            # or item failure already keeps the last receipt unavailable.
            for identity_key, existing in existing_by_key.items():
                if identity_key not in matched:
                    candidates.append(existing)

            # Carry previous failures across incomplete sections until a
            # complete response proves recovery or disappearance.
            for key, previous in previous_failures.items():
                if key not in seen_keys and key not in failures:
                    failures[key] = previous

        self.receipts = candidates
        self.receipt_failures = failures
        self.receipt_section_complete = section_is_complete

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        assert self.id == json_data["_uid"], "UID does not match"
        assert self.type == json_data["_type"], "type does not match"

        await self.address_formats.update_from_json(json_data["address_formats"])
        await self.building.update_from_json(json_data["building"])
        await self.premise.update_from_json(json_data["premise"])

        await self._async_update_meters(json_data["meters"])
        await self._async_update_payments(json_data.get("payments"))
        await self._async_update_tickets(json_data["tickets"])
        await self._async_update_receipts(json_data.get("receipts"))

        last_readings_date, last_turnover_date, linked_at = self._prepare_dates(
            json_data
        )

        self.banned = json_data["banned"]
        self.address = json_data["address"]
        self.premise_number = json_data["premise_number"]
        self.has_account_number = json_data["has_account_number"]
        self.import_id = json_data["import_id"]
        self.number = json_data.get("number") or None
        self.debt = json_data["debt"]
        self.last_readings_date = last_readings_date
        self.last_turnover_date = last_turnover_date
        self.userpayment_in_processing = json_data["userpayment_in_processing"]
        self.bill_type = json_data["bill_type"]
        self.brand_code = json_data["brand_code"]
        self.is_active = json_data["is_active"]
        self.is_moe = json_data["is_moe"]
        self.is_prepaid = json_data["is_prepaid"]
        self.next_receipt_date = json_data["next_receipt_date"]
        self.is_partial_pay_available = json_data["is_partial_pay_available"]
        self.pay_methods_available = json_data["pay_methods_available"]
        self.terminal_key = json_data["terminal_key"]
        self.available_services = json_data["available_services"]
        self.tickets_count = json_data["tickets_count"]
        self.tickets_are_viewed = json_data["tickets_are_viewed"]
        self.pik_rent_available = json_data["pik_rent_available"]
        # requisites=account_data["requisites"]
        self.final_payment_date = json_data["final_payment_date"]
        self.final_reading_date = json_data["final_reading_date"]
        self.chat_state = json_data["chat_state"]
        self.chat_schedule_description = json_data["chat_schedule_description"]
        self.emergency_phone_number = json_data["emergency_phone_number"]
        self.linked_at = linked_at
        self.notifications, self.insurance = _prepare_account_sections(json_data)

    async def async_create_ticket(
            self,
            classifier_id: str,
            description: str,
            *,
            check_classifier: bool = True,
            check_account: bool = True,
    ) -> "PikComfortTicket":
        return await self.api.async_create_ticket(
            classifier_id,
            description,
            self.id,
            check_classifier=check_classifier,
            check_account=check_account,
        )


@attr.s(slots=True)
class PikComfortPremise(_BaseIdentifiableModel):
    number: str = attr.ib()
    address: str = attr.ib()
    building: str = attr.ib()
    type_id: int = attr.ib()
    common_space: float = attr.ib()
    living_space: float = attr.ib()
    nonliving_space: Optional[float] = attr.ib()
    pay_space: Optional[float] = attr.ib()
    user_premise_name: Optional[str] = attr.ib()
    address_formats: "PikComfortAddressFormat" = attr.ib()

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        address_formats = await PikComfortAddressFormat.create_from_json(
            json_data["address_formats"], api_object
        )

        return cls(
            api=api_object,
            id=json_data["_uid"],
            type=json_data["_type"],
            number=json_data["number"],
            address=json_data["address"],
            building=json_data["building"],
            type_id=json_data["type"],
            common_space=json_data["common_space"],
            living_space=json_data["living_space"],
            nonliving_space=json_data["nonliving_space"],
            pay_space=json_data["pay_space"],
            user_premise_name=json_data["user_premise_name"],
            address_formats=address_formats,
        )

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        await self.address_formats.update_from_json(json_data["address_formats"])

        self.id = json_data["_uid"]
        self.type = json_data["_type"]
        self.number = json_data["number"]
        self.address = json_data["address"]
        self.building = json_data["building"]
        self.type_id = json_data["type"]
        self.common_space = json_data["common_space"]
        self.living_space = json_data["living_space"]
        self.nonliving_space = json_data["nonliving_space"]
        self.pay_space = json_data["pay_space"]
        self.user_premise_name = json_data["user_premise_name"]


@attr.s(slots=True)
class PikComfortBuilding(_BaseIdentifiableModel):
    address: str = attr.ib()
    type_id: int = attr.ib()
    geo_location: Tuple[float, float] = attr.ib()
    common_space: Optional[float] = attr.ib()
    nonliving_space: Optional[float] = attr.ib()
    living_space: Optional[float] = attr.ib()
    address_formats: "PikComfortAddressFormat" = attr.ib()

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        address_formats = await PikComfortAddressFormat.create_from_json(
            json_data["address_formats"], api_object
        )
        geo_location = tuple(json_data["geo_location"])

        return cls(
            api=api_object,
            id=json_data["_uid"],
            type=json_data["_type"],
            address=json_data["address"],
            type_id=json_data["type"],
            geo_location=geo_location,
            common_space=json_data["common_space"],
            nonliving_space=json_data["nonliving_space"],
            living_space=json_data["living_space"],
            address_formats=address_formats,
        )

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        await self.address_formats.update_from_json(json_data["address_formats"])

        geo_location = tuple(json_data["geo_location"])

        self.id = json_data["_uid"]
        self.type = json_data["_type"]
        self.address = json_data["address"]
        self.type_id = json_data["type"]
        self.geo_location = geo_location
        self.common_space = json_data["common_space"]
        self.nonliving_space = json_data["nonliving_space"]
        self.living_space = json_data["living_space"]


@attr.s(slots=True)
class PikComfortAddressFormat(_BaseModel):
    all: str = attr.ib()
    street_only: str = attr.ib()
    finishing_with_village: str = attr.ib()
    starting_with_street: str = attr.ib()
    finishing_with_street: str = attr.ib()

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        return cls(
            api=api_object,
            all=json_data["all"],
            street_only=json_data["street_only"],
            finishing_with_village=json_data["finishing_with_village"],
            finishing_with_street=json_data["finishing_with_street"],
            starting_with_street=json_data["starting_with_street"],
        )

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        self.all = json_data["all"]
        self.street_only = json_data["street_only"]
        self.finishing_with_village = json_data["finishing_with_village"]
        self.finishing_with_street = json_data["finishing_with_street"]
        self.starting_with_street = json_data["starting_with_street"]


class TicketStatus(IntEnum):
    UNKNOWN = 0
    RECEIVED = 200
    PROCESSING = 201
    COMPLETED = 202
    DENIED = 203
    CLOSED = 204


@attr.s(slots=True)
class PikComfortTicket(_BaseIdentifiableModel):
    number: str = attr.ib()
    description: str = attr.ib()
    classifier_id: str = attr.ib()
    status_id: int = attr.ib()
    is_viewed: bool = attr.ib()
    last_status_changed: datetime = attr.ib()
    created: datetime = attr.ib()
    updated: datetime = attr.ib()
    is_commentable: bool = attr.ib()
    attachments: List["PikComfortAttachmentImage"] = attr.ib()
    comments: List["PikComfortComment"] = attr.ib()
    is_liked: Optional[bool] = attr.ib(default=None)

    @property
    def status(self) -> TicketStatus:
        return TicketStatus(self.status_id)

    def _validate(self) -> None:
        """Reject values that ticket entity properties would fail on later."""
        if isinstance(self.status_id, bool) or not isinstance(
            self.status_id, int
        ):
            raise ValueError("status must be an integer")
        try:
            TicketStatus(self.status_id)
        except ValueError as error:
            raise ValueError(
                f"status is not a known TicketStatus: {self.status_id}"
            ) from error
        if not isinstance(self.is_viewed, bool):
            raise ValueError("is_viewed must be a boolean")
        if not isinstance(self.is_commentable, bool):
            raise ValueError("is_commentable must be a boolean")
        if self.is_liked is not None and not isinstance(self.is_liked, bool):
            raise ValueError("is_liked must be a boolean or null")
        if not isinstance(self.comments, list):
            raise ValueError("comments must be a list")
        if not isinstance(self.attachments, list):
            raise ValueError("attachments must be a list")

    @staticmethod
    def _prepare_dates(
            json_data: Mapping[str, Any]
    ) -> Tuple[datetime, datetime, datetime]:
        try:
            last_status_changed = _parse_cloud_datetime(
                json_data["last_status_changed"]
            )
        except ValueError as error:
            raise ValueError(
                "last_status_changed must be an ISO datetime"
            ) from error
        try:
            created = _parse_cloud_datetime(json_data["created"])
        except ValueError as error:
            raise ValueError("created must be an ISO datetime") from error
        try:
            updated = _parse_cloud_datetime(json_data["updated"])
        except ValueError as error:
            raise ValueError("updated must be an ISO datetime") from error

        return last_status_changed, created, updated

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        last_status_changed, created, updated = cls._prepare_dates(json_data)
        attachments_data = json_data["attachments"]
        if not isinstance(attachments_data, list):
            raise ValueError("attachments must be a list")
        comments_data = json_data["comments"]
        if not isinstance(comments_data, list):
            raise ValueError("comments must be a list")
        attachments = await PikComfortAttachmentImage.create_from_json_list(
            attachments_data, api_object
        )
        comments = await PikComfortComment.create_from_json_list(
            comments_data, api_object
        )

        ticket = cls(
            api=api_object,
            id=json_data["_uid"],
            type=json_data["_type"],
            number=json_data["number"],
            description=json_data["description"],
            classifier_id=json_data["classifier_id"],
            status_id=json_data["status"],
            is_viewed=json_data["is_viewed"],
            last_status_changed=last_status_changed,
            created=created,
            updated=updated,
            is_commentable=json_data["is_commentable"],
            attachments=attachments,
            comments=comments,
        )
        ticket._validate()
        return ticket

    @classmethod
    async def create_from_json_list_resilient(
        cls,
        json_data_list: Iterable[Mapping[str, Any]],
        api_object: PikComfortAPI,
        account_type: str,
        account_id: str,
    ) -> Tuple[List["PikComfortTicket"], Dict[str, TicketFailure]]:
        """Build tickets one by one, reporting malformed items instead of raising.

        A ticket is a single atomic unit: if any required part, including a
        nested comment or attachment, cannot be parsed, no object is produced
        for it. Items without usable identity are reported under an
        account-scoped, bounded key.
        """
        tickets: List[PikComfortTicket] = []
        failures: Dict[str, TicketFailure] = {}

        for index, item_data in enumerate(json_data_list):
            identity = _ticket_identity(item_data)
            if identity is None:
                failure = _ticket_identity_failure(
                    index, item_data, account_type, account_id
                )
                failures[failure.key] = failure
                continue

            ticket_id, ticket_type = identity
            key = ticket_failure_key(ticket_type, ticket_id)

            try:
                ticket = await cls.create_from_json(item_data, api_object)
            except TICKET_PARSE_ERRORS as error:
                failures[key] = TicketFailure(
                    key=key,
                    ticket_id=ticket_id,
                    ticket_type=ticket_type,
                    error=_format_ticket_error(error),
                )
            else:
                tickets.append(ticket)

        return tickets, failures

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        assert self.id == json_data["_uid"], "UID does not match"
        assert self.type == json_data["_type"], "type does not match"

        await PikComfortComment.update_list_with_models(
            self.comments, json_data["comments"], self.api
        )
        await PikComfortAttachmentImage.update_list_with_models(
            self.attachments, json_data["attachments"], self.api
        )

        last_status_changed, created, updated = self._prepare_dates(json_data)

        self.number = json_data["number"]
        self.description = json_data["description"]
        self.classifier_id = json_data["classifier_id"]
        self.status_id = json_data["status"]
        self.is_viewed = json_data["is_viewed"]
        self.last_status_changed = last_status_changed
        self.created = created
        self.updated = updated
        self.is_commentable = json_data["is_commentable"]


@attr.s(slots=True)
class PikComfortComment(_BaseIdentifiableModel):
    ticket: str = attr.ib()
    text: str = attr.ib()
    source_created: str = attr.ib()
    source_updated: str = attr.ib()
    attachments: List["PikComfortAttachmentImage"] = attr.ib()
    is_system: bool = attr.ib()
    notification_channel: str = attr.ib()
    notification_status: str = attr.ib()
    sender: str = attr.ib()

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        attachments = await PikComfortAttachmentImage.create_from_json_list(
            json_data["attachments"], api_object
        )

        return cls(
            api=api_object,
            id=json_data["_uid"],
            type=json_data["_type"],
            ticket=json_data["ticket"],
            text=json_data["text"],
            source_updated=json_data["source_updated"],
            attachments=attachments,
            is_system=json_data["is_system"],
            notification_channel=json_data["notification_channel"],
            notification_status=json_data["notification_status"],
            sender=json_data["sender"],
            source_created=json_data["source_created"],
        )

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        assert self.id == json_data["_uid"], "UID does not match"
        assert self.type == json_data["_type"], "type does not match"

        self.ticket = json_data["ticket"]
        self.text = json_data["text"]
        self.source_updated = json_data["source_updated"]
        self.is_system = json_data["is_system"]
        self.notification_channel = json_data["notification_channel"]
        self.notification_status = json_data["notification_status"]
        self.sender = json_data["sender"]


@attr.s(slots=True)
class PikComfortAttachmentImage(_BaseModel):
    id: str = attr.ib()
    created: datetime = attr.ib()
    name: str = attr.ib()
    size: int = attr.ib()
    content_type: str = attr.ib()
    tags: Tuple[str, ...] = attr.ib()
    linked_from: Optional[str] = attr.ib()
    file_link: str = attr.ib()

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        created = _parse_cloud_datetime(json_data["created"])
        tags = tuple(json_data["tags"])

        return cls(
            api=api_object,
            id=json_data["uid"],
            created=created,
            name=json_data["name"],
            size=json_data["size"],
            content_type=json_data["content_type"],
            tags=tags,
            linked_from=json_data.get("linked_from"),
            file_link=json_data["file_link"],
        )

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        assert self.id == json_data["uid"], "UID does not match"

        tags = tuple(json_data["tags"])
        created = _parse_cloud_datetime(json_data["created"])

        self.created = created
        self.name = json_data["name"]
        self.size = json_data["size"]
        self.content_type = json_data["content_type"]
        self.tags = tags
        self.linked_from = json_data.get("linked_from")
        self.file_link = json_data["file_link"]

    @classmethod
    async def update_list_with_models(
            cls: Type[_T],
            target_list: List[_T],
            json_data_list: List[Mapping[str, Any]],
            api_object: PikComfortAPI,
    ) -> None:
        cleanup: Set[str] = set()
        for item_data in json_data_list:
            attachment_id = item_data["uid"]
            cleanup.add(attachment_id)
            current_attachment = None

            for existing_attachment in target_list:
                if existing_attachment.id == attachment_id:
                    current_attachment = existing_attachment
                    break

            if current_attachment is None:
                target_list.append(await cls.create_from_json(item_data, api_object))

            else:
                await current_attachment.update_from_json(item_data)

        for current_attachment in tuple(reversed(target_list)):
            if current_attachment.id not in cleanup:
                target_list.remove(current_attachment)
            else:
                cleanup.remove(current_attachment.id)


@attr.s(slots=True)
class PikComfortReceipt(_BaseModel):
    type: str = attr.ib()
    period: date = attr.ib()
    charge: float = attr.ib()
    corrections: float = attr.ib()
    payment: float = attr.ib()
    initial: float = attr.ib()
    subsidy: float = attr.ib()
    total: float = attr.ib()
    penalty: float = attr.ib()
    contents: List["PikComfortReceiptTurnoverGroup"] = attr.ib()
    # additional: List[Any] = attr.ib()
    paid: Optional[float] = attr.ib(default=None)
    debt: Optional[float] = attr.ib(default=None)

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        period = _prepare_receipt_period(json_data["period"])

        turnover_groups_data = json_data["turnover_groups"]
        if not isinstance(turnover_groups_data, list):
            raise ValueError("turnover_groups must be a list")
        contents = await PikComfortReceiptTurnoverGroup.create_from_json_list(
            turnover_groups_data, api_object
        )

        receipt = cls(
            api=api_object,
            type=json_data["_type"],
            period=period,
            charge=json_data["charge"],
            corrections=json_data["charge_correct"],
            payment=json_data["payment"],
            initial=json_data["incoming_balance"],
            subsidy=json_data["subsidy"],
            total=json_data["total"],
            penalty=json_data["penalty"],
            contents=contents,
            # additional=json_data["additional"],
            paid=json_data.get("paid"),
            debt=json_data.get("debt"),
        )
        receipt._validate()
        return receipt

    def _validate(self) -> None:
        """Reject values that last-receipt properties would rely on later."""
        if not isinstance(self.type, str) or not self.type:
            raise ValueError("type must be a non-empty string")
        if not isinstance(self.period, date):
            raise ValueError("period must be an ISO date")
        for field_name in (
            "charge",
            "corrections",
            "payment",
            "initial",
            "subsidy",
            "total",
            "penalty",
        ):
            _validate_receipt_number(
                getattr(self, field_name), field_name
            )
        if not isinstance(self.contents, list):
            raise ValueError("turnover_groups must be a list")
        if self.paid is not None:
            _validate_receipt_number(self.paid, "paid")
        if self.debt is not None:
            _validate_receipt_number(self.debt, "debt")

    @classmethod
    async def create_from_json_list_resilient(
        cls,
        json_data_list: Any,
        api_object: PikComfortAPI,
        account_type: str,
        account_id: str,
    ) -> Tuple[
        List["PikComfortReceipt"], Dict[str, ReceiptFailure], bool
    ]:
        """Build receipts one by one, reporting malformed items instead of raising.

        A receipt is a single atomic unit: if any required part, including its
        nested turnover groups or balance records, cannot be parsed, no object
        is produced for it. Items without a usable type and period are
        reported under an account-scoped, bounded key.
        """
        receipts: List[PikComfortReceipt] = []
        failures: Dict[str, ReceiptFailure] = {}

        if not isinstance(json_data_list, list):
            failure = _receipt_section_failure(account_type, account_id)
            return receipts, {failure.key: failure}, False

        section_is_complete = True
        for index, item_data in enumerate(json_data_list):
            identity = _receipt_identity(item_data)
            if identity is None:
                section_is_complete = False
                failure = _receipt_identity_failure(
                    index, item_data, account_type, account_id
                )
                failures[failure.key] = failure
                continue

            receipt_type, period = identity
            key = receipt_failure_key(receipt_type, period)

            try:
                receipt = await cls.create_from_json(item_data, api_object)
            except RECEIPT_PARSE_ERRORS as error:
                section_is_complete = False
                failures[key] = ReceiptFailure(
                    key=key,
                    receipt_type=receipt_type,
                    period=period,
                    error=_format_receipt_error(error),
                )
            else:
                receipts.append(receipt)

        return receipts, failures, section_is_complete

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        assert self.type == json_data["_type"], "type does not match"

        period = datetime.fromisoformat(json_data["period"]).date()

        assert self.period == period, "period does not match"

        await PikComfortReceiptTurnoverGroup.update_list_with_models(
            self.contents, json_data["turnover_groups"], self.api
        )

        self.charge = json_data["charge"]
        self.corrections = json_data["charge_correct"]
        self.payment = json_data["payment"]
        self.initial = json_data["incoming_balance"]
        self.subsidy = json_data["subsidy"]
        self.total = json_data["total"]
        self.penalty = json_data["penalty"]
        # self.additional = json_data["additional"]
        self.paid = json_data.get("paid")
        self.debt = json_data.get("debt")

    @classmethod
    async def update_list_with_models(
            cls: Type[_T],
            target_list: List[_T],
            json_data_list: List[Mapping[str, Any]],
            api_object: PikComfortAPI,
    ) -> None:
        cleanup: Set[Tuple[str, date]] = set()
        for item_data in json_data_list:
            receipt_type = item_data["_type"]
            receipt_period = datetime.fromisoformat(item_data["period"]).date()
            cleanup.add((receipt_type, receipt_period))
            current_receipt = None

            for existing_receipt in target_list:
                if (
                        existing_receipt.type == receipt_type
                        and existing_receipt.period == receipt_period
                ):
                    current_receipt = existing_receipt
                    break

            if current_receipt is None:
                target_list.append(await cls.create_from_json(item_data, api_object))
            else:
                await current_receipt.update_from_json(item_data)

        for current_receipt in tuple(reversed(target_list)):
            if (current_receipt.type, current_receipt.period) not in cleanup:
                target_list.remove(current_receipt)
            else:
                cleanup.remove((current_receipt.type, current_receipt.period))


@attr.s(slots=True)
class PikComfortReceiptTurnoverGroup(_BaseIdentifiableModel):
    # import_id: str = attr.ib()
    # title: str = attr.ib()
    # display_name: Optional[str] = attr.ib()
    # address: str = attr.ib()
    # request_phone: str = attr.ib()
    # dispatcher_phone: str = attr.ib()
    charge: float = attr.ib()
    corrections: float = attr.ib()
    payment: float = attr.ib()
    # initial: float = attr.ib()
    subsidy: float = attr.ib()
    penalty: float = attr.ib()
    total: float = attr.ib()
    turnover_balance_records: List["TurnoverBalanceRecord"] = attr.ib()

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        if not isinstance(json_data, Mapping):
            raise ValueError("turnover group must be an object")

        records_data = json_data["turnover_balance_records"]
        if not isinstance(records_data, list):
            raise ValueError(
                "turnover_balance_records must be a list"
            )
        turnover_balance_records = (
            await TurnoverBalanceRecord.create_from_json_list(
                records_data, api_object
            )
        )

        group = cls(
            api=api_object,
            id=json_data["_uid"],
            type=json_data["_type"],
            # import_id=json_data["import_id"],
            # title=json_data["title"],
            # display_name=json_data["display_name"],
            # address=json_data["address"],
            # request_phone=json_data["request_phone"],
            # dispatcher_phone=json_data["dispatcher_phone"],
            charge=json_data["charge"],
            corrections=json_data["charge_correct"],
            payment=json_data["payment"],
            # initial=json_data["incoming_balance"],
            subsidy=json_data["subsidy"],
            penalty=json_data["penalty"],
            total=json_data["total"],
            turnover_balance_records=turnover_balance_records,
        )
        group._validate()
        return group

    def _validate(self) -> None:
        """Reject values that would make a receipt candidate unusable."""
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("id must be a non-empty string")
        if not isinstance(self.type, str) or not self.type:
            raise ValueError("type must be a non-empty string")
        for field_name in (
            "charge",
            "corrections",
            "payment",
            "subsidy",
            "penalty",
            "total",
        ):
            _validate_receipt_number(
                getattr(self, field_name), field_name
            )
        if not isinstance(self.turnover_balance_records, list):
            raise ValueError(
                "turnover_balance_records must be a list"
            )

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        assert self.id == json_data["_uid"], "UID does not match"
        assert self.type == json_data["_type"], "type does not match"

        await TurnoverBalanceRecord.update_list_with_models(
            self.turnover_balance_records,
            json_data["turnover_balance_records"],
            self.api,
        )

        # self.import_id = json_data["import_id"]
        # self.title = json_data["title"]
        # self.display_name = json_data["display_name"]
        # self.address = json_data["address"]
        # self.request_phone = json_data["request_phone"]
        # self.dispatcher_phone = json_data["dispatcher_phone"]
        self.charge = json_data["charge"]
        self.corrections = json_data["charge_correct"]
        self.payment = json_data["payment"]
        # self.initial = json_data["incoming_balance"]
        self.subsidy = json_data["subsidy"]
        self.penalty = json_data["penalty"]
        self.total = json_data["total"]


@attr.s(slots=True)
class TurnoverBalanceRecord(_BaseIdentifiableModel):
    service_name: str = attr.ib()
    service_code: str = attr.ib()
    initial: float = attr.ib()
    charge: float = attr.ib()
    boosted_charge: float = attr.ib()
    corrections: float = attr.ib()
    subsidy: float = attr.ib()
    payment: float = attr.ib()
    total: float = attr.ib()

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        if not isinstance(json_data, Mapping):
            raise ValueError("turnover balance record must be an object")

        record = cls(
            api=api_object,
            id=json_data["_uid"],
            type=json_data["_type"],
            service_name=json_data["service_name"],
            service_code=json_data["service_code"],
            initial=json_data["incoming_balance"],
            charge=json_data["charge"],
            boosted_charge=json_data["boosted_charge"],
            corrections=json_data["charge_correct"],
            subsidy=json_data["subsidy"],
            payment=json_data["payment"],
            total=json_data["total"],
        )
        record._validate()
        return record

    def _validate(self) -> None:
        """Reject values that would make a receipt candidate unusable."""
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("id must be a non-empty string")
        if not isinstance(self.type, str) or not self.type:
            raise ValueError("type must be a non-empty string")
        if not isinstance(self.service_name, str):
            raise ValueError("service_name must be a string")
        if not isinstance(self.service_code, str):
            raise ValueError("service_code must be a string")
        for field_name in (
            "initial",
            "charge",
            "boosted_charge",
            "corrections",
            "subsidy",
            "payment",
            "total",
        ):
            _validate_receipt_number(
                getattr(self, field_name), field_name
            )

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        assert self.id == json_data["_uid"], "UID does not match"
        assert self.type == json_data["_type"], "type does not match"

        self.service_name = json_data["service_name"]
        self.service_code = json_data["service_code"]
        self.initial = json_data["incoming_balance"]
        self.charge = json_data["charge"]
        self.boosted_charge = json_data["boosted_charge"]
        self.corrections = json_data["charge_correct"]
        self.subsidy = json_data["subsidy"]
        self.payment = json_data["payment"]
        self.total = json_data["total"]


class TariffType(IntEnum):
    UNKNOWN = 0
    DAY = 1
    NIGHT = 2
    MORNING_EVENING = 3

    @classmethod
    def _missing_(cls, value):
        return cls.UNKNOWN


class MeterResourceType(IntEnum):
    UNKNOWN = 0
    COLD_WATER = 1
    HOT_WATER = 2
    ELECTRICITY = 3
    GAS = 4
    HEATING = 5
    GAS_TANKS = 6
    SOLID_FUEL = 7
    WASTE_WATER = 8

    @classmethod
    def _missing_(cls, value):
        return cls.UNKNOWN


@attr.s(slots=True)
class PikComfortMeter(_BaseIdentifiableModel):
    factory_number: str = attr.ib()
    resource_type_id: int = attr.ib()
    has_user_readings: bool = attr.ib()
    is_auto: bool = attr.ib()
    import_id: str = attr.ib()
    meter_type: int = attr.ib()
    is_individual: bool = attr.ib()
    unit_name: str = attr.ib()
    recalibration_status: str = attr.ib()
    last_period: str = attr.ib()
    tariffs: List["Tariff"] = attr.ib()
    user_meter_name: Optional[str] = attr.ib(default=None)
    date_next_recalibration: Optional[date] = attr.ib(default=None)

    @property
    def resource_type(self) -> MeterResourceType:
        return MeterResourceType(self.resource_type_id)

    def _validate(self) -> None:
        """Reject values that entity properties would fail on later."""
        if not isinstance(self.unit_name, str) or not self.unit_name:
            raise ValueError("unit_name must be a non-empty string")
        if not isinstance(self.is_auto, bool):
            raise ValueError("is_auto must be a boolean")
        if not isinstance(self.has_user_readings, bool):
            raise ValueError("has_user_readings must be a boolean")
        if isinstance(self.resource_type_id, bool) or not isinstance(
            self.resource_type_id, int
        ):
            raise ValueError("resource_type must be an integer")

        for tariff in self.tariffs:
            if isinstance(tariff.type, bool) or not isinstance(
                tariff.type, int
            ):
                raise ValueError("tariff type must be an integer")
            if tariff.value is not None and (
                isinstance(tariff.value, bool)
                or not isinstance(tariff.value, (int, float))
            ):
                raise ValueError("tariff value must be numeric or null")

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        tariffs = await Tariff.create_from_json_list(json_data["tariffs"], api_object)

        date_next_recalibration = (
            datetime.fromisoformat(json_data["date_next_recalibration"]).date()
            if json_data.get("date_next_recalibration")
            else None
        )

        meter = cls(
            api=api_object,
            id=json_data["_uid"],
            type=json_data["_type"],
            factory_number=json_data["factory_number"],
            resource_type_id=json_data["resource_type"],
            has_user_readings=json_data.get("has_user_readings", False),
            is_auto=json_data["is_auto"],
            import_id=json_data["import_id"],
            meter_type=json_data["meter_type"],
            is_individual=json_data["is_individual"],
            unit_name=json_data["unit_name"],
            recalibration_status=json_data["recalibration_status"],
            last_period=json_data["last_period"],
            user_meter_name=json_data.get("user_meter_name"),
            tariffs=tariffs,
            date_next_recalibration=date_next_recalibration,
        )
        meter._validate()
        return meter

    @classmethod
    async def create_from_json_list_resilient(
        cls,
        json_data_list: Iterable[Mapping[str, Any]],
        api_object: PikComfortAPI,
        account_type: str,
        account_id: str,
    ) -> Tuple[List["PikComfortMeter"], Dict[str, MeterFailure]]:
        """Build meters one by one, reporting malformed items instead of raising.

        A meter is a single atomic unit: if any required part, including a
        tariff, cannot be parsed, no object is produced for it. Items without
        usable identity are reported under an account-scoped, bounded key.
        """
        meters: List[PikComfortMeter] = []
        failures: Dict[str, MeterFailure] = {}

        for index, item_data in enumerate(json_data_list):
            identity = _meter_identity(item_data)
            if identity is None:
                failure = _identity_failure(
                    index, item_data, account_type, account_id
                )
                failures[failure.key] = failure
                continue

            meter_id, meter_type = identity
            key = meter_failure_key(meter_type, meter_id)

            try:
                meter = await cls.create_from_json(item_data, api_object)
            except METER_PARSE_ERRORS as error:
                failures[key] = MeterFailure(
                    key=key,
                    meter_id=meter_id,
                    meter_type=meter_type,
                    error=_format_meter_error(error),
                )
            else:
                meters.append(meter)

        return meters, failures

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        assert self.id == json_data["_uid"], "UID does not match"
        assert self.type == json_data["_type"], "type does not match"

        await Tariff.update_list_with_models(
            self.tariffs, json_data["tariffs"], self.api
        )

        date_next_recalibration = (
            datetime.fromisoformat(json_data["date_next_recalibration"]).date()
            if json_data.get("date_next_recalibration")
            else None
        )

        self.factory_number = json_data["factory_number"]
        self.resource_type_id = json_data["resource_type"]
        self.has_user_readings = json_data.get("has_user_readings", False)
        self.is_auto = json_data["is_auto"]
        self.import_id = json_data["import_id"]
        self.meter_type = json_data["meter_type"]
        self.is_individual = json_data["is_individual"]
        self.unit_name = json_data["unit_name"]
        self.recalibration_status = json_data["recalibration_status"]
        self.last_period = json_data["last_period"]
        self.user_meter_name = json_data.get("user_meter_name")
        self.date_next_recalibration = date_next_recalibration

    async def async_submit_readings(
            self, values: Union[Mapping[int, float], Iterable[float], float]
    ) -> List["PikComfortMeterReading"]:
        api = self.api

        if not api.is_authenticated:
            raise PikComfortException("API is not authenticated")

        request = []
        meter_id = self.id

        if isinstance(values, Mapping):
            iterator = values.items()
        elif isinstance(values, float):
            iterator = ((1, values),)
        else:
            iterator = enumerate(values, start=1)

        for tariff_id, value in iterator:
            existing_tariff = None
            for tariff in self.tariffs:
                if tariff_id == tariff.type:
                    existing_tariff = tariff
                    break

            if existing_tariff is None:
                raise ValueError(f"tariff {tariff_id} does not exist")

            request.append(
                {
                    "value": value,
                    "tariff_type": existing_tariff.type,
                    "meter": meter_id,
                    "meter_reading_uid": meter_id + str(existing_tariff.type),
                }
            )

        _LOGGER.debug(f"[{self}] Performing readings submission: {request}")

        resp_data = await api.async_request(
            "/api/v2/mobile/usermeterreading-list/",
            method=aiohttp.hdrs.METH_POST,
            json=request,
            action_title="readings submission",
            expected_status=201,
            authenticated=True,
        )

        if not isinstance(resp_data, list):
            _LOGGER.error(f"[{self}] Response data does not contain submission updates")
            raise PikComfortException("Invalid response data")

        return await PikComfortMeterReading.create_from_json_list(resp_data, self.api)


@attr.s(slots=True)
class Tariff(_BaseModel):
    type: int = attr.ib()
    value: float = attr.ib()
    average_in_month: Optional[float] = attr.ib(default=None)
    user_value: Optional[float] = attr.ib(default=None)
    user_value_updated: Optional[datetime] = attr.ib(default=None)
    user_value_created: Optional[datetime] = attr.ib(default=None)

    @staticmethod
    def _prepare_dates(
            json_data: Mapping[str, Any]
    ) -> Tuple[Optional[datetime], Optional[datetime]]:
        user_value_created = (
            _parse_cloud_datetime(json_data["user_value_created"])
            if json_data.get("user_value_created")
            else None
        )
        user_value_updated = (
            _parse_cloud_datetime(json_data["user_value_updated"])
            if json_data.get("user_value_updated")
            else None
        )

        return user_value_created, user_value_updated

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        user_value_created, user_value_updated = cls._prepare_dates(json_data)

        return cls(
            api=api_object,
            type=json_data["type"],
            value=json_data["value"],
            average_in_month=json_data.get("average_in_month"),
            user_value=json_data.get("user_value"),
            user_value_created=user_value_created,
            user_value_updated=user_value_updated,
        )

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        assert self.type == json_data["type"], "types do not match"

        user_value_created, user_value_updated = self._prepare_dates(json_data)

        self.value = json_data["value"]
        self.average_in_month = json_data.get("average_in_month")
        self.user_value = json_data.get("user_value")
        self.user_value_created = user_value_created
        self.user_value_updated = user_value_updated

    @classmethod
    async def update_list_with_models(
            cls: Type[_T],
            target_list: List[_T],
            json_data_list: List[Mapping[str, Any]],
            api_object: PikComfortAPI,
    ) -> None:
        cleanup: Set[int] = set()
        for item_data in json_data_list:
            tariff_type = item_data["type"]
            cleanup.add(tariff_type)
            current_tariff = None

            for existing_object in target_list:
                if existing_object.type == tariff_type:
                    current_tariff = existing_object
                    break

            if current_tariff is None:
                target_list.append(
                    await cls.create_from_json(item_data, api_object)
                )

            else:
                await current_tariff.update_from_json(item_data)

        for current_tariff in tuple(reversed(target_list)):
            if current_tariff.type not in cleanup:
                target_list.remove(current_tariff)
            else:
                cleanup.remove(current_tariff.type)

    @property
    def tariff_type(self) -> TariffType:
        return TariffType(self.type)


class PaymentStatus(IntEnum):
    UNKNOWN = 0
    PROCESSING = 1
    ACCEPTED = 2
    DECLINED = 3

    @classmethod
    def _missing_(cls, value):
        return cls.UNKNOWN


@attr.s(slots=True)
class PikComfortPayment(_BaseIdentifiableModel):
    amount: float = attr.ib()
    status_id: int = attr.ib()
    check_url: Optional[str] = attr.ib()
    bank_id: str = attr.ib()
    timestamp: datetime = attr.ib()
    payment_type: int = attr.ib()
    source_name: str = attr.ib()
    source_details: "PaymentPointDetails" = attr.ib()

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        payment_point_details = await PaymentPointDetails.create_from_json(
            json_data["payment_point_details"], api_object
        )

        try:
            timestamp = _parse_cloud_datetime(json_data["payment_date"])
        except ValueError as error:
            raise ValueError(
                "payment_date must be an ISO datetime"
            ) from error

        payment = cls(
            api=api_object,
            id=json_data["_uid"],
            type=json_data["_type"],
            amount=json_data["amount"],
            status_id=json_data["status"],
            check_url=json_data["check_url"],
            bank_id=json_data["bank_id"],
            timestamp=timestamp,
            payment_type=json_data["payment_type"],
            source_name=json_data["payment_point"],
            source_details=payment_point_details,
        )
        payment._validate()
        return payment

    def _validate(self) -> None:
        """Reject values that last-payment properties would rely on later."""
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("id must be a non-empty string")
        if not isinstance(self.type, str) or not self.type:
            raise ValueError("type must be a non-empty string")
        if isinstance(self.amount, bool) or not isinstance(
            self.amount, (int, float)
        ):
            raise ValueError("amount must be numeric")
        if isinstance(self.status_id, bool) or not isinstance(
            self.status_id, int
        ):
            raise ValueError("status must be an integer")
        if self.check_url is not None and not isinstance(self.check_url, str):
            raise ValueError("check_url must be a string or null")
        if not isinstance(self.bank_id, str):
            raise ValueError("bank_id must be a string")
        if not isinstance(self.timestamp, datetime):
            raise ValueError("payment_date must be an ISO datetime")
        if self.timestamp.tzinfo is None:
            raise ValueError("payment_date must include a timezone")
        if isinstance(self.payment_type, bool) or not isinstance(
            self.payment_type, int
        ):
            raise ValueError("payment_type must be an integer")
        if not isinstance(self.source_name, str):
            raise ValueError("payment_point must be a string")
        if not isinstance(self.source_details, PaymentPointDetails):
            raise ValueError(
                "payment_point_details must be an object"
            )

    @classmethod
    async def create_from_json_list_resilient(
        cls,
        json_data_list: Any,
        api_object: PikComfortAPI,
        account_type: str,
        account_id: str,
    ) -> Tuple[
        List["PikComfortPayment"], Dict[str, PaymentFailure], bool
    ]:
        """Build payments one by one, reporting malformed items instead of raising.

        A payment is a single atomic unit: if any required part, including its
        nested payment point details, cannot be parsed, no object is produced
        for it. Items without usable identity are reported under an
        account-scoped, bounded key.
        """
        payments: List[PikComfortPayment] = []
        failures: Dict[str, PaymentFailure] = {}

        if not isinstance(json_data_list, list):
            failure = _payment_section_failure(account_type, account_id)
            return payments, {failure.key: failure}, False

        section_is_complete = True
        for index, item_data in enumerate(json_data_list):
            identity = _payment_identity(item_data)
            if identity is None:
                section_is_complete = False
                failure = _payment_identity_failure(
                    index, item_data, account_type, account_id
                )
                failures[failure.key] = failure
                continue

            payment_id, payment_type = identity
            key = payment_failure_key(payment_type, payment_id)

            try:
                payment = await cls.create_from_json(item_data, api_object)
            except PAYMENT_PARSE_ERRORS as error:
                section_is_complete = False
                failures[key] = PaymentFailure(
                    key=key,
                    payment_id=payment_id,
                    payment_type=payment_type,
                    error=_format_payment_error(error),
                )
            else:
                payments.append(payment)

        return payments, failures, section_is_complete

    @property
    def status(self) -> PaymentStatus:
        return PaymentStatus(self.status_id)

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        assert self.id == json_data["_uid"], "UID does not match"
        assert self.type == json_data["_type"], "type does not match"

        timestamp = _parse_cloud_datetime(json_data["payment_date"])

        await self.source_details.update_from_json(json_data["payment_point_details"])

        self.amount = json_data["amount"]
        self.status_id = json_data["status"]
        self.check_url = json_data["check_url"]
        self.bank_id = json_data["bank_id"]
        self.timestamp = timestamp
        self.payment_type = json_data["payment_type"]
        self.source_name = json_data["payment_point"]


@attr.s(slots=True)
class PaymentPointDetails(_BaseModel):
    icon_name: str = attr.ib()
    normalized_name: str = attr.ib()
    color: str = attr.ib()

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        if not isinstance(json_data, Mapping):
            raise ValueError(
                "payment_point_details must be an object"
            )

        details = cls(
            api=api_object,
            icon_name=json_data["icon_name"],
            normalized_name=json_data["normalized_name"],
            color=json_data["color"],
        )
        details._validate()
        return details

    def _validate(self) -> None:
        """Reject nested detail values that are not strings."""
        if not isinstance(self.icon_name, str):
            raise ValueError("icon_name must be a string")
        if not isinstance(self.normalized_name, str):
            raise ValueError("normalized_name must be a string")
        if not isinstance(self.color, str):
            raise ValueError("color must be a string")

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        self.icon_name = json_data["icon_name"]
        self.normalized_name = json_data["normalized_name"]
        self.color = json_data["color"]


@attr.s(slots=True)
class HotCategory:
    _id: str = attr.ib()
    _type: str = attr.ib()
    title: str = attr.ib()
    icon_name: str = attr.ib()
    classifier_id: str = attr.ib()


@attr.s(slots=True)
class PikComfortMeterReading(_BaseIdentifiableModel):
    value: float = attr.ib()
    tariff_type: int = attr.ib()
    date: date = attr.ib()
    meter: "PikComfortMeterReadingMeterInfo" = attr.ib()

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        date_ = datetime.fromisoformat(json_data["date"]).date()
        meter = await PikComfortMeterReadingMeterInfo.create_from_json(
            json_data["meter"], api_object
        )

        return cls(
            api=api_object,
            id=json_data["_uid"],
            type=json_data["_type"],
            value=json_data["value"],
            tariff_type=json_data["tariff_type"],
            date=date_,
            meter=meter,
        )

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        assert self.id == json_data["_uid"], "UID does not match"
        assert self.type == json_data["_type"], "type does not match"

        date_ = datetime.fromisoformat(json_data["date"]).date()

        await self.meter.update_from_json(json_data["meter"])

        self.value = json_data["value"]
        self.tariff_type = json_data["tariff_type"]
        self.date = date_


@attr.s(slots=True)
class PikComfortMeterReadingMeterInfo(_BaseIdentifiableModel):
    import_id: str = attr.ib()
    resource_type_id: int = attr.ib()
    is_auto: bool = attr.ib()
    factory_number: str = attr.ib()
    meter_type: int = attr.ib()

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        return cls(
            api=api_object,
            id=json_data["_uid"],
            type=json_data["_type"],
            import_id=json_data["import_id"],
            resource_type_id=json_data["resource_type"],
            is_auto=json_data["is_auto"],
            factory_number=json_data["factory_number"],
            meter_type=json_data["meter_type"],
        )

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        assert self.id == json_data["_uid"], "UID does not match"
        assert self.type == json_data["_type"], "type does not match"

        self.import_id = json_data["import_id"]
        self.resource_type_id = json_data["resource_type"]
        self.is_auto = json_data["is_auto"]
        self.factory_number = json_data["factory_number"]
        self.meter_type = json_data["meter_type"]

    @property
    def meter(self) -> Optional[PikComfortMeter]:
        info = self.api.info
        if info is None:
            return None

        meter_id, meter_type = self.id, self.type

        for account in info.accounts:
            for meter in account.meters:
                if meter.id == meter_id and meter.type == meter_type:
                    return meter

        return None

    @property
    def resource_type(self) -> MeterResourceType:
        return MeterResourceType(self.resource_type_id)


@attr.s(slots=True)
class TicketClassifier(_BaseIdentifiableModel):
    name: str = attr.ib()
    level: int = attr.ib()
    created_at: datetime = attr.ib()
    updated_at: datetime = attr.ib()
    parent_id: Optional[str] = attr.ib(default=None)
    hint: Optional[str] = attr.ib(default=None)

    @classmethod
    async def create_from_json(cls, json_data: Mapping[str, Any], api_object: PikComfortAPI):
        created_at = _parse_cloud_datetime(json_data["created"])
        updated_at = _parse_cloud_datetime(json_data["updated"])
        id_ = json_data["_uid"]
        parent_id = json_data.get("parent")
        if parent_id == id_:
            parent_id = None

        return cls(
            api=api_object,
            id=id_,
            type=json_data["_type"],
            name=json_data["name"],
            level=json_data["level"],
            created_at=created_at,
            updated_at=updated_at,
            parent_id=parent_id,
            hint=json_data.get("hint") or None,
        )

    async def update_from_json(self, json_data: Mapping[str, Any]) -> None:
        id_ = json_data["_uid"]
        assert self.id == id_, "UID does not match"
        assert self.type == json_data["_type"], "type does not match"

        created_at = _parse_cloud_datetime(json_data["created"])
        updated_at = _parse_cloud_datetime(json_data["updated"])

        parent_id = json_data.get("parent")
        if parent_id == id_:
            parent_id = None

        self.name = json_data["name"]
        self.level = json_data["level"]
        self.created_at = created_at
        self.updated_at = updated_at
        self.parent_id = parent_id
        self.hint = json_data.get("hint") or None

    @property
    def parent(self) -> Optional["TicketClassifier"]:
        parent_id = self.parent_id
        if not parent_id:
            return None

        classifiers = self.api.classifiers
        if classifiers is None:
            raise PikComfortException("Classifiers must be updated")

        for classifier in classifiers:
            if classifier.id == parent_id:
                return classifier

        return None

    @property
    def has_children(self) -> bool:
        classifiers = self.api.classifiers
        if classifiers is None:
            raise PikComfortException("Classifiers must be updated")

        for classifier in classifiers:
            if classifier.parent_id == self.id:
                return True

        return False

    @property
    def children(self) -> Tuple["TicketClassifier", ...]:
        classifiers = self.api.classifiers
        if classifiers is None:
            raise PikComfortException("Classifiers must be updated")

        return tuple(
            classifier for classifier in classifiers if classifier.parent_id == self.id
        )

    @property
    def path_to(self) -> Tuple["TicketClassifier", ...]:
        return tuple(reversed(self.path_from))

    @property
    def path_from(self) -> Tuple["TicketClassifier", ...]:
        path = []
        path_item = self
        while path_item is not None:
            if path_item in path:
                _LOGGER.error(
                    f"Detected loop while building classifier path: "
                    f"for={self.id}, "
                    f"current_path={tuple(map(lambda x: x.id, reversed(path)))}, "
                    f"path_item={path_item}"
                )
                raise PikComfortException("Path loop detected")

            path.append(path_item)
            path_item = path_item.parent

        return tuple(path)

    @property
    def parents(self) -> Tuple["TicketClassifier", ...]:
        return self.path_from[1:]

    async def async_create_ticket(
            self,
            description: str,
            account_id: Optional[str] = None,
            *,
            check_classifier: bool = True,
            check_account: bool = True,
    ) -> PikComfortTicket:
        return await self.api.async_create_ticket(
            self.id,
            description,
            account_id,
            check_classifier=check_classifier,
            check_account=check_account,
        )
