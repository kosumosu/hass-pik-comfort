"""Typed API errors: status codes, auth detection and tolerant parsing."""

from __future__ import annotations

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


@pytest.fixture
async def api(pik_cloud, pik_credentials: Credentials):
    """Return an API client pointed at the fake cloud."""
    api_object = PikComfortAPI(
        username=pik_credentials.phone,
        token=pik_credentials.token,
        device_name=pik_credentials.device_name,
    )
    try:
        yield api_object
    finally:
        await api_object.async_close()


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
