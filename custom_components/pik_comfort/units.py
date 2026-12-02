"""Meter unit conversion rules shared by the PIK Comfort platforms."""

from __future__ import annotations

from typing import Any, Final, Mapping, Optional

UNIT_CONVERSIONS: Final[Mapping[str, Mapping[str, Any]]] = {
    "кВт⋅ч": {"unit": "kWh", "scale": 1.0},
    "кВт-ч": {"unit": "kWh", "scale": 1.0},
    "м³": {"unit": "m³", "scale": 1.0},
    "м3": {"unit": "m³", "scale": 1.0},
    "Гкал": {"unit": "GJ", "scale": 4.1868},
}


def unit_details(unit_name: str) -> Optional[Mapping[str, Any]]:
    """Return the conversion rule for a meter unit, if one is known.

    This helper is called from entity properties, so it must stay free of
    side effects. Unknown units are reported through the issue registry during
    reconciliation instead.
    """
    return UNIT_CONVERSIONS.get(unit_name)
