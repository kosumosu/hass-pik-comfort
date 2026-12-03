"""Fixed-cadence polling and the per-refresh overall deadline."""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta

import pytest

from custom_components.pik_comfort import api as api_module

pytestmark = pytest.mark.fake_cloud


async def _setup_entry(hass, entry):
    """Set up an entry and return its coordinator."""
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data.coordinator


def _dashboard_requests(pik_cloud) -> int:
    return sum(
        request["path"] == "/api/v20/aggregate/dashboard/"
        for request in pik_cloud.requests
    )


def _prepare_schedule(
    coordinator,
    monkeypatch,
    *,
    interval: float,
    slot_offset: float,
) -> tuple[list[float], list[float]]:
    """Replace the real timer and clock with deterministic test doubles."""
    coordinator.update_interval = timedelta(seconds=interval)
    coordinator._microsecond = 0.0
    coordinator._async_unsub_refresh()

    booked: list[float] = []
    monkeypatch.setattr(coordinator, "_schedule_timer", booked.append)

    clock = [coordinator.hass.loop.time() + slot_offset]
    monkeypatch.setattr(coordinator, "_loop_time", lambda: clock[0])
    coordinator._next_slot = clock[0]
    return clock, booked


async def test_scheduled_refresh_anchors_to_previous_slot(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """Finishing early plans the next poll at the previous slot + interval."""
    coordinator = await _setup_entry(hass, mock_config_entry)
    interval = 60.0
    clock, booked = _prepare_schedule(
        coordinator, monkeypatch, interval=interval, slot_offset=30.0
    )
    slot = clock[0]
    original_update = coordinator.api_object.async_update_info

    async def completes_early():
        clock[0] = slot + interval * 0.4
        return await original_update()

    monkeypatch.setattr(
        coordinator.api_object, "async_update_info", completes_early
    )

    await coordinator._handle_refresh_interval()

    assert coordinator._next_slot == slot + interval
    assert booked == [slot + interval]


async def test_manual_refresh_keeps_planned_slot(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """A manual refresh does not move a slot that is still in the future."""
    coordinator = await _setup_entry(hass, mock_config_entry)
    interval = 60.0
    clock, booked = _prepare_schedule(
        coordinator, monkeypatch, interval=interval, slot_offset=30.0
    )
    slot = clock[0]
    clock[0] = slot - 10.0

    await coordinator.async_refresh()

    assert coordinator._next_slot == slot
    assert booked == [slot]


async def test_overrun_skips_missed_slots(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """An update longer than several intervals stays on the same cadence."""
    coordinator = await _setup_entry(hass, mock_config_entry)
    interval = 60.0
    clock, booked = _prepare_schedule(
        coordinator, monkeypatch, interval=interval, slot_offset=30.0
    )
    slot = clock[0]
    original_update = coordinator.api_object.async_update_info

    async def overruns():
        clock[0] = slot + interval * 3.2
        return await original_update()

    monkeypatch.setattr(
        coordinator.api_object, "async_update_info", overruns
    )

    await coordinator._handle_refresh_interval()

    expected = slot + interval * 4
    assert coordinator._next_slot == expected
    assert booked == [expected]


async def test_slot_joining_finishing_reconcile_rearms_timer(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """A slot that joins a still-running operation does not stop polling."""
    coordinator = await _setup_entry(hass, mock_config_entry)
    interval = 60.0
    clock, booked = _prepare_schedule(
        coordinator, monkeypatch, interval=interval, slot_offset=30.0
    )
    slot = clock[0]

    original_reconcile = coordinator._reconcile
    assert original_reconcile is not None
    reconcile_started = asyncio.Event()
    reconcile_release = asyncio.Event()

    async def blocking_reconcile() -> None:
        reconcile_started.set()
        await reconcile_release.wait()
        await original_reconcile()

    coordinator.async_set_reconcile_callback(blocking_reconcile)

    first = asyncio.create_task(coordinator._handle_refresh_interval())
    await reconcile_started.wait()

    # The fetch already armed the next slot before reconciliation blocked.
    assert booked == [slot + interval]

    # That slot fires and joins the operation that is still reconciling.
    clock[0] = slot + interval
    second = asyncio.create_task(coordinator._handle_refresh_interval())
    await asyncio.sleep(0)
    reconcile_release.set()
    await asyncio.gather(first, second)

    assert coordinator._next_slot == slot + interval * 2
    assert booked == [slot + interval, slot + interval * 2]


async def test_overall_deadline_cuts_retries_and_later_poll_recovers(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """The whole retrying fetch is cut off before the next poll, then recovers."""
    coordinator = await _setup_entry(hass, mock_config_entry)
    interval = 0.5
    coordinator.update_interval = timedelta(seconds=interval)
    coordinator._microsecond = 0.0
    coordinator._async_unsub_refresh()

    booked: list[float] = []
    monkeypatch.setattr(coordinator, "_schedule_timer", booked.append)
    slot = coordinator.hass.loop.time()
    coordinator._next_slot = slot

    retry_started = asyncio.Event()

    async def blocking_retry_sleep(delay: float) -> None:
        retry_started.set()
        await asyncio.sleep(10)

    monkeypatch.setattr(
        api_module, "_sleep_before_retry", blocking_retry_sleep
    )

    pik_cloud.dashboard_error = {"code": "server_error", "message": "boom"}
    requests_before = _dashboard_requests(pik_cloud)

    started = time.monotonic()
    await coordinator._handle_refresh_interval()
    elapsed = time.monotonic() - started

    assert elapsed < 2.0
    assert retry_started.is_set()
    assert not coordinator.last_update_success
    # The first attempt returned 500, then the retry backoff was cancelled by
    # the overall deadline instead of waiting for the 30-second attempt ceiling.
    assert _dashboard_requests(pik_cloud) - requests_before == 1
    assert booked
    assert booked[-1] > coordinator.hass.loop.time()
    assert (booked[-1] - slot) % interval == pytest.approx(0.0)

    # A later scheduled poll can recover once the cloud is healthy again.
    pik_cloud.dashboard_error = None
    assert coordinator._next_slot is not None
    assert coordinator._next_slot > coordinator.hass.loop.time()
    await coordinator._handle_refresh_interval()

    assert coordinator.last_update_success


async def test_manual_refresh_is_bounded_by_next_slot(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """A manual refresh cannot run past the next planned poll."""
    coordinator = await _setup_entry(hass, mock_config_entry)
    interval = 1.0
    coordinator.update_interval = timedelta(seconds=interval)
    coordinator._microsecond = 0.0
    coordinator._async_unsub_refresh()

    booked: list[float] = []
    monkeypatch.setattr(coordinator, "_schedule_timer", booked.append)
    slot = coordinator.hass.loop.time() + 0.3
    coordinator._next_slot = slot

    started = asyncio.Event()
    never = asyncio.Event()

    async def blocked_update():
        started.set()
        await never.wait()

    monkeypatch.setattr(
        coordinator.api_object, "async_update_info", blocked_update
    )

    began = time.monotonic()
    await coordinator.async_refresh()
    elapsed = time.monotonic() - began

    assert started.is_set()
    assert elapsed < 1.0
    assert not coordinator.last_update_success
    assert booked
    assert (booked[-1] - slot) % interval == pytest.approx(0.0)
