"""Data update coordination for the PIK Comfort integration."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant, callback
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


class PikComfortCoordinator(DataUpdateCoordinator[InfoResult]):
    """Fetch the account dashboard on a schedule and notify entities.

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

    async def _handle_refresh_interval(self, _now=None) -> None:
        """Run a scheduled refresh through the single-flight operation."""
        self._unsub_refresh = None
        await self.async_update()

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
                # The refresh handled a fetch failure itself. The models still
                # hold stale data, so reconciling would rebuild entities from
                # it and hide the original error. Only surface the failure.
                self._async_write_entity_states()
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
        """Report a failed update and make it visible on every entity."""
        self.async_set_update_error(error)
        self._async_write_entity_states()

    @callback
    def _async_write_entity_states(self) -> None:
        """Rewrite every entity state so the failure becomes visible.

        Entities are not ``CoordinatorEntity`` instances yet, so notifying
        coordinator listeners does not rewrite their states. Without this a
        failed reconciliation would leave the last known values on screen.
        """
        runtime = getattr(self.config_entry, "runtime_data", None)
        entities = getattr(runtime, "entities", None) or {}

        for entity_list in entities.values():
            for entity in entity_list:
                if entity.hass is not None:
                    entity.async_write_ha_state()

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
            return await self.api_object.async_update_info()

        except PikComfortException as error:
            if is_auth_error(error):
                raise ConfigEntryAuthFailed(str(error)) from error
            raise UpdateFailed(str(error)) from error
