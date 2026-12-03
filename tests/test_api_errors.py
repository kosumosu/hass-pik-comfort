"""Typed API errors: status codes, auth detection and tolerant parsing."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

import aiohttp
import pytest

from custom_components.pik_comfort import api as api_module
from custom_components.pik_comfort.api import (
    PikComfortAPI,
    PikComfortAuthError,
    PikComfortException,
    RequestError,
    ServerError,
    is_auth_error,
)

from .conftest import Credentials
from .fake_cloud import FakePikCloud


def _capture_request_kwargs(monkeypatch, session) -> dict:
    """Record request kwargs while still using the real aiohttp session."""
    captured: dict = {}
    original_request = session.request

    @asynccontextmanager
    async def recording_request(method, url, **kwargs):
        captured.update(kwargs)
        async with original_request(method, url, **kwargs) as response:
            yield response

    monkeypatch.setattr(session, "request", recording_request)
    return captured


class _StubResponse:
    """Minimal aiohttp response used by deterministic retry tests."""

    def __init__(
        self,
        status: int = 200,
        payload=None,
        headers: dict | None = None,
        json_error: BaseException | None = None,
    ) -> None:
        self.status = status
        self.payload = payload
        self.headers = headers or {}
        self.json_error = json_error

    async def json(self):
        if self.json_error is not None:
            raise self.json_error
        return self.payload

    async def text(self) -> str:
        if isinstance(self.payload, str):
            return self.payload
        return "" if self.payload is None else str(self.payload)


class _StubRequest:
    """Async context manager that either returns a response or raises."""

    def __init__(self, outcome) -> None:
        self.outcome = outcome

    async def __aenter__(self):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    async def __aexit__(self, exc_type, exc, traceback) -> bool:
        return False


class _StubSession:
    """Controlled session that records calls and replays outcomes."""

    def __init__(self, outcomes) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, str, dict]] = []
        self.timeout = aiohttp.ClientTimeout(total=300)

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if not self.outcomes:
            raise AssertionError("unexpected extra request")
        return _StubRequest(self.outcomes.pop(0))


def _stub_api(session: _StubSession) -> PikComfortAPI:
    """Return an API client backed by a controlled session."""
    return PikComfortAPI(
        username=FakePikCloud.PHONE,
        token=FakePikCloud.TOKEN,
        device_name=FakePikCloud.DEVICE_NAME,
        session=session,
    )


@pytest.fixture
def retry_delays(monkeypatch) -> list[float]:
    """Capture retry delays and remove jitter for deterministic assertions."""
    delays: list[float] = []

    async def _record_sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(api_module, "_sleep_before_retry", _record_sleep)
    monkeypatch.setattr(api_module.random, "uniform", lambda low, high: 0.0)
    return delays


@pytest.fixture
async def api(pik_cloud, pik_credentials: Credentials, pik_session):
    """Return an API client pointed at the fake cloud."""
    return PikComfortAPI(
        username=pik_credentials.phone,
        token=pik_credentials.token,
        device_name=pik_credentials.device_name,
        session=pik_session,
    )


@pytest.mark.fake_cloud
async def test_401_raises_auth_error(pik_cloud, api):
    """An invalidated token surfaces as a typed auth error."""
    pik_cloud.token_invalidated = True

    with pytest.raises(PikComfortAuthError) as exc_info:
        await api.async_update_info()

    assert exc_info.value.status == 401
    assert is_auth_error(exc_info.value)


@pytest.mark.fake_cloud
async def test_non_json_401_is_auth_error(api):
    """A 401 with an HTML body does not raise a JSON decoding error."""
    with pytest.raises(PikComfortAuthError) as exc_info:
        await api.async_request("/dev/html-error/401")

    assert exc_info.value.status == 401
    assert is_auth_error(exc_info.value)


@pytest.mark.fake_cloud
@pytest.mark.parametrize("status", [500, 502])
async def test_non_json_error_body_is_request_error(api, status: int):
    """Non-auth HTTP errors keep their status instead of leaking JSON errors."""
    with pytest.raises(RequestError) as exc_info:
        await api.async_request(f"/dev/html-error/{status}")

    assert exc_info.value.status == status
    assert not is_auth_error(exc_info.value)


@pytest.mark.fake_cloud
async def test_non_json_success_body_is_request_error(api):
    """A successful response with a garbage body is reported as a request error."""
    with pytest.raises(RequestError) as exc_info:
        await api.async_request("/dev/html-error/200")

    assert exc_info.value.status == 200
    assert not is_auth_error(exc_info.value)


@pytest.mark.fake_cloud
async def test_submit_readings_success(pik_cloud, api):
    """Meter readings are submitted through the shared request path."""
    await api.async_update_info()
    meter = api.info.accounts[0].meters[0]

    assert await meter.async_submit_readings(1.0) == []
    assert any(
        request["path"] == "/api/v2/mobile/usermeterreading-list/"
        for request in pik_cloud.requests
    )


@pytest.mark.fake_cloud
async def test_submit_readings_reports_auth_error(pik_cloud, api):
    """An expired token during readings submission is an auth error."""
    await api.async_update_info()
    meter = api.info.accounts[0].meters[0]
    pik_cloud.token_invalidated = True

    with pytest.raises(PikComfortAuthError):
        await meter.async_submit_readings(1.0)


@pytest.mark.fake_cloud
async def test_requests_look_like_the_android_app(pik_cloud, api):
    """The cloud must see the official app, not Home Assistant."""
    await api.async_update_info()

    dashboard_requests = [
        request
        for request in pik_cloud.requests
        if request["path"] == "/api/v20/aggregate/dashboard/"
    ]
    assert dashboard_requests
    headers = dashboard_requests[-1]["headers"]

    assert headers["User-Agent"] == "okhttp/4.4.1"
    assert headers["X-Source"] == "Android"
    assert headers["Origin"] == "https://new.pik-comfort.ru/"
    assert headers["Authorization"] == f"Token {api.token}"


@pytest.mark.fake_cloud
async def test_response_bodies_are_not_logged_at_info(
    pik_cloud, api, caplog
):
    """INFO logging never includes response payloads or auth secrets."""
    caplog.set_level(logging.INFO)
    payload_sentinel = "dashboard-payload-sentinel-8f3a"
    password = "password-sentinel-3e6d"
    pik_cloud.PASSWORD = password
    pik_cloud.dashboard_data["debug_sentinel"] = payload_sentinel

    await api.async_authenticate(password)
    await api.async_update_info()

    assert payload_sentinel not in caplog.text
    assert pik_cloud.TOKEN not in caplog.text
    assert password not in caplog.text


@pytest.mark.fake_cloud
async def test_error_response_bodies_are_not_logged_at_error(
    pik_cloud, api, caplog
):
    """ERROR logging keeps status/code but omits server and auth bodies."""
    caplog.set_level(logging.ERROR)
    payload_sentinel = "error-payload-sentinel-4c1e"
    pik_cloud.dashboard_error = {
        "code": "server_error",
        "message": payload_sentinel,
    }

    with pytest.raises(ServerError) as exc_info:
        await api.async_update_info()

    assert exc_info.value.error_code == "server_error"
    assert payload_sentinel not in caplog.text
    assert "server_error" in caplog.text

    pik_cloud.dashboard_error = None
    pik_cloud.token_invalidated = True

    with pytest.raises(PikComfortAuthError):
        await api.async_update_info()

    assert "Invalid token" not in caplog.text


@pytest.mark.fake_cloud
async def test_response_bodies_are_logged_at_debug(
    pik_cloud, api, caplog
):
    """DEBUG logs expose raw payloads while request passwords stay hidden."""
    caplog.set_level(logging.DEBUG)
    payload_sentinel = "debug-payload-sentinel-2d7b"
    password = "password-sentinel-91af"
    pik_cloud.PASSWORD = password
    pik_cloud.dashboard_data["debug_sentinel"] = payload_sentinel

    await api.async_authenticate(password)
    await api.async_update_info()

    assert payload_sentinel in caplog.text
    assert pik_cloud.TOKEN in caplog.text
    assert password not in caplog.text


@pytest.mark.fake_cloud
async def test_error_response_bodies_are_logged_at_debug(
    pik_cloud, api, caplog
):
    """DEBUG logs also expose raw error response payloads."""
    caplog.set_level(logging.DEBUG)
    payload_sentinel = "debug-error-payload-sentinel-6a90"
    pik_cloud.dashboard_error = {
        "code": "server_error",
        "message": payload_sentinel,
    }

    with pytest.raises(ServerError):
        await api.async_update_info()

    assert payload_sentinel in caplog.text


@pytest.mark.fake_cloud
async def test_default_request_timeout_is_30_seconds(
    pik_cloud, api, pik_session, monkeypatch
):
    """Every request gets a bounded timeout without changing the session."""
    captured = _capture_request_kwargs(monkeypatch, pik_session)
    session_timeout = pik_session.timeout

    await api.async_update_info()

    timeout = captured["timeout"]
    assert isinstance(timeout, aiohttp.ClientTimeout)
    assert timeout.total == 30
    assert pik_session.timeout == session_timeout
    assert pik_session.timeout.total == session_timeout.total


@pytest.mark.fake_cloud
async def test_explicit_request_timeout_is_preserved(
    pik_cloud, api, pik_session, monkeypatch
):
    """A caller-provided timeout is forwarded instead of being replaced."""
    captured = _capture_request_kwargs(monkeypatch, pik_session)
    explicit_timeout = aiohttp.ClientTimeout(total=7)

    await api.async_request(
        "/api/v20/aggregate/dashboard/", timeout=explicit_timeout
    )

    assert captured["timeout"] is explicit_timeout
    assert explicit_timeout.total == 7


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
async def test_get_retries_retryable_statuses(
    status: int, retry_delays
) -> None:
    """A retryable read status is retried once before succeeding."""
    session = _StubSession(
        [
            _StubResponse(status, {"code": "transient"}),
            _StubResponse(200, {"ok": True}),
        ]
    )
    api_object = _stub_api(session)

    assert await api_object.async_request("/dashboard") == {"ok": True}
    assert len(session.calls) == 2
    assert len(retry_delays) == 1


async def test_get_retries_500_twice_then_succeeds(retry_delays) -> None:
    """Two transient failures consume exactly three total attempts."""
    session = _StubSession(
        [
            _StubResponse(500, {"code": "server_error"}),
            _StubResponse(500, {"code": "server_error"}),
            _StubResponse(200, {"ok": True}),
        ]
    )
    api_object = _stub_api(session)

    assert await api_object.async_request("/dashboard") == {"ok": True}
    assert len(session.calls) == 3
    assert retry_delays == [1.0, 2.0]


@pytest.mark.parametrize(
    ("retry_after", "expected_delay"),
    [("2", 2.0), ("60", 10.0), ("not-a-number", 1.0)],
)
async def test_get_429_honors_retry_after(
    retry_delays, retry_after: str, expected_delay: float
) -> None:
    """A numeric Retry-After controls the delay and is capped."""
    session = _StubSession(
        [
            _StubResponse(
                429,
                {"code": "rate_limited"},
                headers={"Retry-After": retry_after},
            ),
            _StubResponse(200, {"ok": True}),
        ]
    )
    api_object = _stub_api(session)

    assert await api_object.async_request("/dashboard") == {"ok": True}
    assert retry_delays == [expected_delay]


async def test_get_retries_connection_and_timeout_errors(
    retry_delays,
) -> None:
    """Connection errors and per-attempt timeouts are retried."""
    session = _StubSession(
        [
            aiohttp.ClientConnectionError("connection dropped"),
            asyncio.TimeoutError(),
            _StubResponse(200, {"ok": True}),
        ]
    )
    api_object = _stub_api(session)

    assert await api_object.async_request("/dashboard") == {"ok": True}
    assert len(session.calls) == 3
    assert retry_delays == [1.0, 2.0]


async def test_get_stops_after_three_attempts(retry_delays) -> None:
    """A permanent transient failure ends after three total attempts."""
    session = _StubSession(
        [
            _StubResponse(500, {"code": "server_error"})
            for _ in range(3)
        ]
    )
    api_object = _stub_api(session)

    with pytest.raises(ServerError) as exc_info:
        await api_object.async_request("/dashboard")

    assert exc_info.value.status == 500
    assert exc_info.value.error_code == "server_error"
    assert len(session.calls) == 3
    assert retry_delays == [1.0, 2.0]


async def test_post_is_not_retried(retry_delays) -> None:
    """POST requests are never retried, even for a retryable status."""
    session = _StubSession(
        [_StubResponse(500, {"code": "server_error"})]
    )
    api_object = _stub_api(session)

    with pytest.raises(ServerError):
        await api_object.async_request(
            "/tickets", method="POST", json={"description": "hello"}
        )

    assert len(session.calls) == 1
    assert retry_delays == []


async def test_401_is_not_retried(retry_delays) -> None:
    """Authentication rejection happens exactly once."""
    session = _StubSession(
        [_StubResponse(401, {"code": "authentication_failed"})]
    )
    api_object = _stub_api(session)

    with pytest.raises(PikComfortAuthError):
        await api_object.async_request("/dashboard")

    assert len(session.calls) == 1
    assert retry_delays == []


async def test_auth_error_payload_is_not_retried(retry_delays) -> None:
    """A retryable status carrying an auth code is still not retried."""
    session = _StubSession(
        [_StubResponse(500, {"code": "authentication_failed"})]
    )
    api_object = _stub_api(session)

    with pytest.raises(ServerError):
        await api_object.async_request("/dashboard")

    assert len(session.calls) == 1
    assert retry_delays == []


async def test_non_retryable_4xx_is_not_retried(retry_delays) -> None:
    """Validation and other 4xx errors are not transient."""
    session = _StubSession(
        [_StubResponse(422, {"code": "validation_error"})]
    )
    api_object = _stub_api(session)

    with pytest.raises(ServerError):
        await api_object.async_request("/dashboard")

    assert len(session.calls) == 1
    assert retry_delays == []


async def test_invalid_json_success_is_not_retried(retry_delays) -> None:
    """A successful status with an invalid body is a final request error."""
    session = _StubSession(
        [_StubResponse(200, json_error=ValueError("invalid json"))]
    )
    api_object = _stub_api(session)

    with pytest.raises(RequestError) as exc_info:
        await api_object.async_request("/dashboard")

    assert exc_info.value.status == 200
    assert len(session.calls) == 1
    assert retry_delays == []


async def test_connection_failure_is_chained_after_three_attempts(
    retry_delays,
) -> None:
    """Final transport failures keep the underlying cause."""
    session = _StubSession(
        [aiohttp.ClientConnectionError("connection dropped") for _ in range(3)]
    )
    api_object = _stub_api(session)

    with pytest.raises(RequestError) as exc_info:
        await api_object.async_request("/dashboard")

    assert isinstance(
        exc_info.value.__cause__, aiohttp.ClientConnectionError
    )
    assert len(session.calls) == 3
    assert retry_delays == [1.0, 2.0]


async def test_retry_error_logs_do_not_include_payload(
    retry_delays, caplog
) -> None:
    """Retries keep ERROR logs free of response payloads."""
    caplog.set_level(logging.ERROR)
    payload_sentinel = "retry-error-payload-sentinel-1c2d"
    session = _StubSession(
        [
            _StubResponse(
                500,
                {"code": "server_error", "message": payload_sentinel},
            )
            for _ in range(3)
        ]
    )
    api_object = _stub_api(session)

    with pytest.raises(ServerError):
        await api_object.async_request("/dashboard")

    assert len(session.calls) == 3
    assert payload_sentinel not in caplog.text
    assert "server_error" in caplog.text


def test_is_auth_error():
    """Auth errors are recognized by type, status and error code."""
    assert is_auth_error(PikComfortAuthError("done", 401, None))
    assert is_auth_error(RequestError("done", 401, None))
    assert is_auth_error(RequestError("done", 403, None))
    assert is_auth_error(ServerError("done", 400, {}, "auth_invalid", "bad"))
    assert is_auth_error(
        ServerError("done", 400, {}, "authentication_failed", "bad")
    )
    assert not is_auth_error(RequestError("done", 500, None))
    assert not is_auth_error(ServerError("done", 400, {}, "invalid", "bad"))
    assert not is_auth_error(PikComfortException("done"))
