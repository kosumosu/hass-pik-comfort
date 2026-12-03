"""Shared fixtures for the PIK Comfort integration tests.

By default the suite runs against an in-process fake cloud. To run the same
scenarios against the real PIK Comfort cloud, pass ``--pik-cloud=real`` and
provide credentials through environment variables (see ``README``). Real
credentials are never stored in the repository or in fixtures.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import pytest
from homeassistant.const import CONF_TOKEN
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant.common import MockConfigEntry

from custom_components.pik_comfort import api as api_module
from custom_components.pik_comfort.api import PikComfortAPI
from custom_components.pik_comfort.const import (
    CONF_DEVICE_NAME,
    CONF_PHONE_NUMBER,
    DOMAIN,
)
from tests.fake_cloud import FakePikCloud


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register the cloud selection option."""
    parser.addoption(
        "--pik-cloud",
        action="store",
        choices=("fake", "real"),
        default=os.environ.get("PIK_COMFORT_CLOUD", "fake"),
        help=(
            "Backend for the test suite: 'fake' (default, in-process server) "
            "or 'real' (the actual PIK Comfort cloud, requires credentials)."
        ),
    )


def pytest_configure(config: pytest.Config) -> None:
    """Register test markers."""
    config.addinivalue_line(
        "markers", "fake_cloud: test only makes sense against the fake cloud"
    )
    config.addinivalue_line(
        "markers", "real_cloud: test only makes sense against the real cloud"
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Skip tests that do not match the selected backend."""
    mode = config.getoption("pik_cloud")
    for item in items:
        if mode == "fake" and item.get_closest_marker("real_cloud"):
            item.add_marker(pytest.mark.skip(reason="requires --pik-cloud=real"))
        elif mode == "real" and item.get_closest_marker("fake_cloud"):
            item.add_marker(pytest.mark.skip(reason="requires --pik-cloud=fake"))


@pytest.fixture(autouse=True)
def fast_api_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never sleep for real between transient API retries in tests."""
    async def _no_sleep(delay: float) -> None:
        return None

    monkeypatch.setattr(api_module, "_sleep_before_retry", _no_sleep)
    monkeypatch.setattr(api_module.random, "uniform", lambda low, high: 0.0)


@dataclass
class Credentials:
    """Credentials used by the current backend."""

    phone: str
    password: str | None
    token: str | None
    device_name: str


@pytest.fixture(scope="session")
def cloud_mode(pytestconfig: pytest.Config) -> str:
    """Return the selected backend."""
    return pytestconfig.getoption("pik_cloud")


@pytest.fixture
async def pik_cloud(
    cloud_mode: str,
    socket_enabled: None,
    aiohttp_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    """Start the fake cloud and point the integration at it.

    In real-cloud mode this fixture is a no-op.
    """
    if cloud_mode != "fake":
        yield None
        return

    server = FakePikCloud()
    client = await aiohttp_client(server.create_app())
    server.client = client
    base_url = str(client.make_url("")).rstrip("/")
    monkeypatch.setattr(PikComfortAPI, "BASE_PIK_URL", base_url)
    yield server


@pytest.fixture
def pik_credentials(cloud_mode: str, pik_cloud: Any) -> Credentials:
    """Return credentials for the selected backend."""
    if cloud_mode == "fake":
        return Credentials(
            phone=FakePikCloud.PHONE,
            password=FakePikCloud.PASSWORD,
            token=FakePikCloud.TOKEN,
            device_name=FakePikCloud.DEVICE_NAME,
        )

    phone = os.environ.get("PIK_COMFORT_PHONE")
    password = os.environ.get("PIK_COMFORT_PASSWORD")
    token = os.environ.get("PIK_COMFORT_TOKEN")
    device_name = os.environ.get("PIK_COMFORT_DEVICE_NAME", "pytest-device")

    if not phone or not (password or token):
        pytest.skip(
            "set PIK_COMFORT_PHONE and PIK_COMFORT_PASSWORD "
            "(or PIK_COMFORT_TOKEN) to run against the real cloud"
        )

    return Credentials(
        phone=phone,
        password=password,
        token=token,
        device_name=device_name,
    )


@pytest.fixture
async def pik_session(hass):
    """Return the Home Assistant shared aiohttp session."""
    return async_get_clientsession(hass)


@pytest.fixture
async def pik_token(
    pik_credentials: Credentials,
    pik_session,
) -> str:
    """Return a valid auth token, authenticating on demand in real mode."""
    if pik_credentials.token:
        return pik_credentials.token

    if not pik_credentials.password:
        pytest.skip("PIK_COMFORT_PASSWORD is required to obtain a token")

    api_object = PikComfortAPI(
        username=pik_credentials.phone,
        device_name=pik_credentials.device_name,
        session=pik_session,
    )
    await api_object.async_authenticate(pik_credentials.password)
    assert api_object.token
    return api_object.token


@pytest.fixture
def entry_data(
    pik_credentials: Credentials,
    pik_token: str,
) -> dict[str, Any]:
    """Return valid config entry data for the selected backend."""
    return {
        CONF_PHONE_NUMBER: pik_credentials.phone,
        CONF_TOKEN: pik_token,
    }


@pytest.fixture
def mock_config_entry(
    entry_data: dict[str, Any], pik_credentials: Credentials
) -> MockConfigEntry:
    """Return a config entry with valid data."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="PIK Comfort test",
        version=8,
        unique_id=entry_data[CONF_PHONE_NUMBER],
        data=entry_data,
        options={CONF_DEVICE_NAME: pik_credentials.device_name},
    )


@pytest.fixture
def allow_negative_auth(cloud_mode: str) -> None:
    """Guard tests that intentionally fail authentication.

    Against the real cloud these tests are disabled by default to avoid
    triggering account lockouts or rate limits.
    """
    if cloud_mode == "real" and os.environ.get("PIK_COMFORT_ALLOW_NEGATIVE") != "1":
        pytest.skip(
            "negative auth tests are disabled for the real cloud; "
            "set PIK_COMFORT_ALLOW_NEGATIVE=1 to enable them"
        )
