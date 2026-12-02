"""Data update coordination for the PIK Comfort integration."""

from __future__ import annotations

import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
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

    async def _async_update_data(self) -> InfoResult:
        try:
            return await self.api_object.async_update_info()

        except PikComfortException as error:
            if is_auth_error(error):
                raise ConfigEntryAuthFailed(str(error)) from error
            raise UpdateFailed(str(error)) from error
