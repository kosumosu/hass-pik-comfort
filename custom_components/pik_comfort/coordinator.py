"""Data update coordination for the PIK Comfort integration."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HassJob, HassJobType, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from custom_components.pik_comfort.api import (
    InfoResult,
    PikComfortAPI,
    PikComfortException,
    is_auth_error,
)
from custom_components.pik_comfort.const import (
    DEFAULT_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


def _next_aligned_slot(slot: float, interval: float, now: float) -> float:
    """Return the first fixed-cadence slot strictly after ``now``.

    ``slot`` is the anchor of the cadence (usually the previously planned
    slot). Once it is no longer in the future, whole intervals are skipped
    until the next slot is. This keeps polling aligned to the original
    schedule instead of drifting by the duration of each update.
    """
    if slot > now:
        return slot

    steps = math.floor((now - slot) / interval) + 1
    return slot + steps * interval


class PikComfortCoordinator(DataUpdateCoordinator[InfoResult]):
    """Fetch the account dashboard on a fixed schedule and notify entities.

    The API object updates its :class:`InfoResult` in place, so entities keep
    reading the same object. The coordinator owns the schedule, coalesces
    simultaneous requests and turns an unusable token into the standard
    ``ConfigEntryAuthFailed`` signal, which starts the reauth flow even when
    the token expires between Home Assistant restarts.

    An update is a single-flight operation: fetching the dashboard and
    recreating the entities from it run together. Concurrent callers join the
    operation instead of starting another one, so a burst of
    ``homeassistant.update_entity`` calls produces one API request and one
    reconciliation.

    Scheduling is anchored to the previously planned slot on the event loop's
    monotonic clock (``_next_slot``). Completing an update early therefore
    does not move the next poll to ``completion + interval``. A manual update
    keeps a still-future slot unchanged; an overrun skips missed slots and
    schedules the next future aligned one. ``_scheduled_slot`` records the
    slot that is currently firing so the schedule can advance from it even if
    the update itself took much longer than one interval.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api_object: PikComfortAPI,
    ) -> None:
        scan_interval = config_entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"PIK Comfort ({config_entry.entry_id})",
            update_interval=timedelta(seconds=scan_interval),
        )
        self.api_object = api_object
        self._reconcile: Callable[[], Awaitable[None]] | None = None
        self._update_task: asyncio.Task[None] | None = None

        # Absolute loop-clock time of the next planned poll. It is the anchor
        # that keeps the cadence fixed across updates of different durations.
        self._next_slot: float | None = None
        # The slot that is currently firing, used to advance the anchor by at
        # least one interval even if the update finishes quickly.
        self._scheduled_slot: float | None = None

    @callback
    def async_set_reconcile_callback(
        self, reconcile: Callable[[], Awaitable[None]]
    ) -> None:
        """Set the callback that recreates entities from fresh data.

        The callback is not a coordinator listener: reconciliation must run
        inside the same single-flight operation as the fetch. Otherwise a
        second manual update could wait for the request only and start its own
        reconciliation on top of the one already running.
        """
        self._reconcile = reconcile

    async def async_update(self, *, force: bool = False) -> None:
        """Fetch data and reconcile entities, coalescing concurrent calls.

        A call that arrives while an update is running joins it and returns
        without issuing another API request. ``force`` is for callers whose
        data changed on the server (readings submission): they wait for the
        running update and then request one more pass.
        """
        task = self._async_current_update()
        if task is None:
            await asyncio.shield(self._async_start_update())
            return

        await asyncio.shield(task)
        if not force:
            return

        # The joined operation may have fetched data before the change the
        # caller wants to see. Run one more pass, joining a pass another
        # caller has already started.
        task = self._async_current_update()
        if task is None:
            task = self._async_start_update()
        await asyncio.shield(task)

    async def async_refresh(self) -> None:
        """Refresh through the single-flight operation."""
        await self.async_update()

    async def async_request_refresh(self) -> None:
        """Run the standard CoordinatorEntity update through single-flight.

        ``CoordinatorEntity.async_update`` calls this method. The base class
        would jump straight to ``_async_refresh``, skipping reconciliation and
        bypassing the join logic, so it must use the same operation as a
        scheduled or manual update.
        """
        await self.async_update()

    @callback
    def _loop_time(self) -> float:
        """Return the event loop's monotonic clock."""
        return self.hass.loop.time()

    @callback
    def _schedule_timer(self, when: float) -> None:
        """Arm the one-shot timer for an absolute loop-clock slot."""
        refresh_job = HassJob(
            self.__wrap_handle_refresh_interval,
            f"{self.name} refresh interval",
            job_type=HassJobType.Callback,
            cancel_on_shutdown=True,
        )
        self._unsub_refresh = self.hass.loop.call_at(
            when, self.__wrap_handle_refresh_interval, refresh_job
        ).cancel

    @callback
    def __wrap_handle_refresh_interval(self, _: HassJob) -> None:
        """Start a scheduled refresh as a background task."""
        if self.config_entry:
            self.config_entry.async_create_background_task(
                self.hass,
                self._handle_refresh_interval(),
                name=f"{self.name} - {self.config_entry.title} - refresh",
                eager_start=True,
            )
        else:
            self.hass.async_create_background_task(
                self._handle_refresh_interval(),
                name=f"{self.name} - refresh",
                eager_start=True,
            )

    @callback
    def _schedule_refresh(self) -> None:
        """Schedule the next poll on the fixed cadence.

        This mirrors ``DataUpdateCoordinator._schedule_refresh`` (listener,
        ``pref_disable_polling``, ``retry_after``, job and cancellation
        handling) but keeps an absolute slot anchor instead of scheduling
        ``now + interval`` after every completed update.
        """
        if self._update_interval_seconds is None:
            return

        if self.config_entry and self.config_entry.pref_disable_polling:
            return

        # As in the base class, do not cancel the debouncer here.
        self._async_unsub_refresh()

        interval = self._update_interval_seconds
        now = self._loop_time()
        retry_after = self._retry_after
        self._retry_after = None
        scheduled_slot = self._scheduled_slot
        self._scheduled_slot = None

        if retry_after is not None:
            # Preserve the base-class override for a requested retry backoff.
            next_slot = now + retry_after + self._microsecond
        elif scheduled_slot is not None:
            # Advance from the slot that fired, even when the update finished
            # before its deadline, and skip any slots missed during an overrun.
            next_slot = _next_aligned_slot(
                scheduled_slot + interval, interval, now
            )
        elif self._next_slot is not None:
            # Manual refresh: keep the planned slot while it is still ahead.
            next_slot = _next_aligned_slot(self._next_slot, interval, now)
        else:
            next_slot = now + interval + self._microsecond

        self._next_slot = next_slot
        self._schedule_timer(next_slot)
        _LOGGER.debug(
            "[%s] Next poll planned at loop time %.3f (in %.1fs)",
            self.name,
            next_slot,
            next_slot - now,
        )

    async def _handle_refresh_interval(self, _now=None) -> None:
        """Run a scheduled refresh through the single-flight operation."""
        self._unsub_refresh = None
        fired_slot = self._next_slot
        self._scheduled_slot = fired_slot
        try:
            await self.async_update()
        finally:
            self._scheduled_slot = None
            self._ensure_refresh_scheduled(fired_slot)

    @callback
    def _ensure_refresh_scheduled(self, fired_slot: float | None) -> None:
        """Make sure a scheduled occurrence leaves a future poll armed.

        A scheduled callback normally lets ``_async_refresh`` arm the timer.
        If that refresh had already finished its fetch before reconciliation
        and the next slot then joined the still-running operation, the timer
        was consumed without arming another one. This advances the anchor and
        re-arms it so polling cannot silently stop.
        """
        if self._update_interval_seconds is None:
            return

        if self.config_entry and self.config_entry.pref_disable_polling:
            return

        if self._shutdown_requested or self.hass.is_stopping:
            return

        if not self._listeners:
            return

        if not self.last_update_success and isinstance(
            self.last_exception, ConfigEntryAuthFailed
        ):
            # Leave auth failures to the reauth flow instead of polling with
            # an unusable token.
            return

        now = self._loop_time()
        if self._next_slot is not None and self._next_slot > now:
            return

        interval = self._update_interval_seconds
        if self._next_slot is not None:
            next_slot = _next_aligned_slot(self._next_slot, interval, now)
        elif fired_slot is not None:
            next_slot = _next_aligned_slot(fired_slot + interval, interval, now)
        else:
            next_slot = now + interval + self._microsecond

        self._next_slot = next_slot
        self._schedule_timer(next_slot)

    @callback
    def _overall_timeout(self) -> float | None:
        """Return the time allowed for one whole fetch operation.

        A scheduled update at slot ``T`` must finish before ``T + interval``;
        a manual update must not cross the next planned poll. Before the first
        poll has been planned there is no anchor, so one scan interval is the
        bound. ``None`` means polling is disabled and no deadline is imposed.
        """
        interval = self._update_interval_seconds
        if interval is None:
            return None

        now = self._loop_time()
        if self._next_slot is None:
            return interval

        deadline = _next_aligned_slot(self._next_slot, interval, now)
        return max(0.0, deadline - now)

    async def async_cancel_update(self) -> None:
        """Cancel an in-flight update so teardown cannot race with it."""
        task = self._update_task
        if task is None or task.done():
            return

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Unexpected error while cancelling an update")

    async def _async_update_operation(self) -> None:
        try:
            await self._async_do_refresh()
            if not self.last_update_success:
                # The refresh handled a fetch failure itself and already
                # notified coordinator listeners. The models still hold stale
                # data, so reconciling would rebuild entities from it and hide
                # the original error.
                return

            if self._reconcile is not None:
                await self._reconcile()

        except UpdateFailed as error:
            # The data itself may have been fetched, but rebuilding entities
            # failed. Do not keep reporting a successful update.
            self.async_handle_update_failure(error)

        except Exception as error:  # noqa: BLE001
            _LOGGER.exception("Unexpected error while updating PIK Comfort")
            self.async_handle_update_failure(error)

    @callback
    def async_handle_update_failure(self, error: Exception) -> None:
        """Report a failed update and notify the subscribing entities."""
        self.async_set_update_error(error)

    async def _async_do_refresh(self) -> None:
        async with self._debounced_refresh.async_lock():
            await self._async_refresh(log_failures=True)

    @callback
    def _async_current_update(self) -> asyncio.Task[None] | None:
        task = self._update_task
        if task is None or task.done():
            return None
        return task

    @callback
    def _async_start_update(self) -> asyncio.Task[None]:
        task = self.config_entry.async_create_task(
            self.hass,
            self._async_update_operation(),
            name=f"pik_comfort update {self.config_entry.entry_id}",
            eager_start=True,
        )
        self._update_task = task
        task.add_done_callback(self._async_update_finished)
        return task

    @callback
    def _async_update_finished(self, task: asyncio.Task[None]) -> None:
        if self._update_task is task:
            self._update_task = None

    async def _async_update_data(self) -> InfoResult:
        try:
            # The API applies its own 30-second ceiling per attempt. This
            # outer timeout covers the whole fetch (dashboard, all account
            # reads and any retry sleeps) and ends before the next poll.
            async with asyncio.timeout(self._overall_timeout()):
                return await self.api_object.async_update_info()

        except PikComfortException as error:
            if is_auth_error(error):
                raise ConfigEntryAuthFailed(str(error)) from error
            raise UpdateFailed(str(error)) from error
