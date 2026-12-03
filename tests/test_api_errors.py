"""Typed API errors: status codes, auth detection and tolerant parsing."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

import aiohttp
import pytest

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
