"""Runtime state owned by a single PIK Comfort config entry."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigEntry

from custom_components.pik_comfort.api import PikComfortAPI
from custom_components.pik_comfort.coordinator import PikComfortCoordinator


@dataclass(slots=True)
class PikComfortRuntimeData:
    """Objects that live only while the config entry is loaded."""

    api_object: PikComfortAPI
    coordinator: PikComfortCoordinator
    entities: dict[type, list[Any]] = field(default_factory=dict)
    platform_entity_registrars: dict[
        str, Callable[[], Awaitable[None]]
    ] = field(default_factory=dict)


type PikComfortConfigEntry = ConfigEntry[PikComfortRuntimeData]
