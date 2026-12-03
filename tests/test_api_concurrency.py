"""Concurrency bound for the dashboard and account request burst."""

from __future__ import annotations

import asyncio

import aiohttp
import pytest

from custom_components.pik_comfort import api as api_module
from custom_components.pik_comfort.api import (
    MAX_CONCURRENT_REQUESTS,
    InfoResult,
    PikComfortAPI,
    ServerError,
)

from .fake_cloud import FakePikCloud


class _Response:
    """Minimal aiohttp response for the controlled session."""

    def __init__(self, status: int = 200, payload=None) -> None:
        self.status = status
        self.payload = payload
        self.headers: dict[str, str] = {}

    async def json(self):
        return self.payload

    async def text(self) -> str:
        return "" if self.payload is None else str(self.payload)


class _Request:
    """Async context manager representing one active HTTP attempt."""

    def __init__(self, session: "_Session", url: str) -> None:
        self.session = session
        self.url = url

    async def __aenter__(self):
        session = self.session
        session.active += 1
        session.max_active = max(session.max_active, session.active)
        if session.active >= session.limit:
            session.reached_limit.set()

        try:
            gate = session.gate(self.url)
            if gate is not None:
                await gate.wait()
            return session.response(self.url)
        except BaseException:
            session.active -= 1
            raise

    async def __aexit__(self, exc_type, exc, traceback) -> bool:
        self.session.active -= 1
        self.session.completed += 1
        return False


class _Session:
    """Controlled session that records real in-flight request counts."""

    def __init__(self, *, limit: int = MAX_CONCURRENT_REQUESTS) -> None:
        self.limit = limit
        self.timeout = aiohttp.ClientTimeout(total=300)
        self.active = 0
        self.max_active = 0
        self.completed = 0
        self.attempts: dict[str, int] = {}
        self.reached_limit = asyncio.Event()
        self.release = asyncio.Event()
        self.hold = asyncio.Event()
        self.gate = lambda url: None

    def request(self, method: str, url: str, **kwargs):
        return _Request(self, url)

    def response(self, url: str) -> _Response:
        attempt = self.attempts.get(url, 0) + 1
        self.attempts[url] = attempt
        path = "/" + url.rstrip("/").rsplit("/", 1)[-1]

        if url.endswith("/fail"):
            return _Response(400, {"code": "validation_error"})
        if url.endswith("/retry") and attempt == 1:
            return _Response(500, {"code": "server_error"})
        return _Response(200, {"ok": path})


def _stub_api(session: _Session) -> PikComfortAPI:
    return PikComfortAPI(
        username=FakePikCloud.PHONE,
        token=FakePikCloud.TOKEN,
        device_name=FakePikCloud.DEVICE_NAME,
        session=session,
    )


async def _wait_for_active(session: _Session, count: int) -> None:
    """Yield until the controlled session has at least ``count`` requests."""
    for _ in range(1000):
        if session.active >= count:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"active requests never reached {count}")


async def test_account_burst_never_exceeds_limit():
    """All account fetches complete while the active count stays bounded."""
    session = _Session()
    session.gate = lambda url: session.release
    api_object = _stub_api(session)
    dashboards = [{"_uid": f"account-{index}"} for index in range(9)]

    task = asyncio.create_task(
        InfoResult.request_accounts(api_object, dashboards)
    )

    try:
        await asyncio.wait_for(session.reached_limit.wait(), timeout=1)
    finally:
        # Never leave the gated requests hanging, even if the limit failed.
        session.release.set()

    results = await asyncio.wait_for(task, timeout=1)

    assert len(results) == len(dashboards)
    assert session.completed == len(dashboards)
    assert session.max_active == MAX_CONCURRENT_REQUESTS
    assert session.max_active <= MAX_CONCURRENT_REQUESTS


async def test_retry_backoff_does_not_hold_a_slot(monkeypatch):
    """A sleeping retry frees its slot for other account requests."""
    session = _Session()
    session.gate = (
        lambda url: session.hold if "/slow" in url else None
    )
    api_object = _stub_api(session)

    backoff_started = asyncio.Event()
    backoff_release = asyncio.Event()

    async def controlled_sleep(delay: float) -> None:
        backoff_started.set()
        await backoff_release.wait()

    monkeypatch.setattr(api_module, "_sleep_before_retry", controlled_sleep)
    monkeypatch.setattr(api_module.random, "uniform", lambda low, high: 0.0)

    retry_task = asyncio.create_task(api_object.async_request("/retry"))
    await asyncio.wait_for(backoff_started.wait(), timeout=1)
    assert not retry_task.done()
    assert session.active == 0

    slow_tasks = [
        asyncio.create_task(api_object.async_request(f"/slow-{index}"))
        for index in range(3)
    ]
    await _wait_for_active(session, 3)
    assert session.max_active == 3

    # The retry is sleeping. If it still held its slot, the four slow/extra
    # requests would fill the limit and this request could never start.
    extra = await asyncio.wait_for(
        api_object.async_request("/extra"), timeout=1
    )
    assert extra == {"ok": "/extra"}
    assert session.active == 3
    assert session.max_active <= MAX_CONCURRENT_REQUESTS

    backoff_release.set()
    session.hold.set()
    retry_result, *slow_results = await asyncio.gather(
        retry_task, *slow_tasks
    )

    assert retry_result == {"ok": "/retry"}
    assert slow_results == [
        {"ok": f"/slow-{index}"} for index in range(3)
    ]
    assert session.max_active <= MAX_CONCURRENT_REQUESTS


async def test_error_releases_slot_for_next_request():
    """A failed attempt does not leak its concurrency slot."""
    session = _Session(limit=1)
    api_object = _stub_api(session)
    api_object._request_semaphore = asyncio.Semaphore(1)

    with pytest.raises(ServerError):
        await api_object.async_request("/fail")

    result = await asyncio.wait_for(
        api_object.async_request("/after-fail"), timeout=1
    )
    assert result == {"ok": "/after-fail"}
    assert session.active == 0


async def test_cancellation_releases_slot_for_next_request():
    """A cancelled attempt does not leak its concurrency slot."""
    session = _Session(limit=1)
    session.gate = lambda url: session.hold if "/cancel" in url else None
    api_object = _stub_api(session)
    api_object._request_semaphore = asyncio.Semaphore(1)

    task = asyncio.create_task(api_object.async_request("/cancel"))
    await _wait_for_active(session, 1)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert session.active == 0
    result = await asyncio.wait_for(
        api_object.async_request("/after-cancel"), timeout=1
    )
    assert result == {"ok": "/after-cancel"}
