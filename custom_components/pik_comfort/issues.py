"""Home Assistant Repairs issues owned by the PIK Comfort integration."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.pik_comfort.api import PikComfortMeter
from custom_components.pik_comfort.const import DOMAIN
from custom_components.pik_comfort.runtime import PikComfortConfigEntry

UNKNOWN_METER_UNIT_ISSUE: Final = "unknown_meter_unit"

_ISSUE_PREFIX: Final = UNKNOWN_METER_UNIT_ISSUE + ":"


def unknown_meter_unit_issue_id(
    config_entry: PikComfortConfigEntry, meter_id: str
) -> str:
    """Return the stable issue id for one entry and meter."""
    return f"{_ISSUE_PREFIX}{config_entry.entry_id}:{meter_id}"


def _owned_issues(
    hass: HomeAssistant, config_entry: PikComfortConfigEntry
) -> dict[tuple[str, str], ir.IssueEntry]:
    prefix = f"{_ISSUE_PREFIX}{config_entry.entry_id}:"
    registry = ir.async_get(hass)
    return {
        key: issue
        for key, issue in registry.issues.items()
        if key[0] == DOMAIN
        and issue.config_entry_id == config_entry.entry_id
        and issue.issue_id.startswith(prefix)
    }


def async_reconcile_unknown_unit_issues(
    hass: HomeAssistant,
    config_entry: PikComfortConfigEntry,
    unknown_unit_meters: Iterable[PikComfortMeter],
) -> None:
    """Keep one issue per meter whose unit cannot be converted safely.

    The caller must only pass meters from an authoritative successful
    snapshot. Issues that are no longer expected are removed, so a meter that
    becomes readable or disappears entirely does not leave a stale repair.
    """
    expected: set[str] = set()
    for meter in unknown_unit_meters:
        issue_id = unknown_meter_unit_issue_id(config_entry, meter.id)
        expected.add(issue_id)
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            config_entry_id=config_entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=UNKNOWN_METER_UNIT_ISSUE,
            translation_placeholders={
                "meter": meter.factory_number or meter.id,
                "unit": meter.unit_name,
            },
        )

    for issue in _owned_issues(hass, config_entry).values():
        if issue.issue_id not in expected:
            ir.async_delete_issue(hass, DOMAIN, issue.issue_id)


def async_delete_unknown_unit_issues(
    hass: HomeAssistant, config_entry: PikComfortConfigEntry
) -> None:
    """Remove every unknown-unit issue owned by this config entry."""
    for issue in _owned_issues(hass, config_entry).values():
        ir.async_delete_issue(hass, DOMAIN, issue.issue_id)
