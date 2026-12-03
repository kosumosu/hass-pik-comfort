"""Home Assistant Repairs issues owned by the PIK Comfort integration."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.pik_comfort.api import (
    MeterFailure,
    PaymentFailure,
    PikComfortMeter,
    ReceiptFailure,
    TicketFailure,
)
from custom_components.pik_comfort.const import DOMAIN
from custom_components.pik_comfort.runtime import PikComfortConfigEntry

UNKNOWN_METER_UNIT_ISSUE: Final = "unknown_meter_unit"
MALFORMED_METER_ISSUE: Final = "malformed_meter"
MALFORMED_TICKET_ISSUE: Final = "malformed_ticket"
MALFORMED_PAYMENT_ISSUE: Final = "malformed_payment"
MALFORMED_RECEIPT_ISSUE: Final = "malformed_receipt"


def _issue_id(
    issue_kind: str, config_entry: PikComfortConfigEntry, key: str
) -> str:
    return f"{issue_kind}:{config_entry.entry_id}:{key}"


def unknown_meter_unit_issue_id(
    config_entry: PikComfortConfigEntry, meter_id: str
) -> str:
    """Return the stable issue id for one entry and meter."""
    return _issue_id(UNKNOWN_METER_UNIT_ISSUE, config_entry, meter_id)


def malformed_meter_issue_id(
    config_entry: PikComfortConfigEntry, key: str
) -> str:
    """Return the stable issue id for one failed meter identity."""
    return _issue_id(MALFORMED_METER_ISSUE, config_entry, key)


def malformed_ticket_issue_id(
    config_entry: PikComfortConfigEntry, key: str
) -> str:
    """Return the stable issue id for one failed ticket identity."""
    return _issue_id(MALFORMED_TICKET_ISSUE, config_entry, key)


def malformed_payment_issue_id(
    config_entry: PikComfortConfigEntry, key: str
) -> str:
    """Return the stable issue id for one failed payment identity."""
    return _issue_id(MALFORMED_PAYMENT_ISSUE, config_entry, key)


def malformed_receipt_issue_id(
    config_entry: PikComfortConfigEntry, key: str
) -> str:
    """Return the stable issue id for one failed receipt identity."""
    return _issue_id(MALFORMED_RECEIPT_ISSUE, config_entry, key)


def _owned_issues(
    hass: HomeAssistant,
    config_entry: PikComfortConfigEntry,
    issue_kind: str,
) -> dict[tuple[str, str], ir.IssueEntry]:
    prefix = f"{issue_kind}:{config_entry.entry_id}:"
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

    for issue in _owned_issues(
        hass, config_entry, UNKNOWN_METER_UNIT_ISSUE
    ).values():
        if issue.issue_id not in expected:
            ir.async_delete_issue(hass, DOMAIN, issue.issue_id)


def async_reconcile_malformed_meter_issues(
    hass: HomeAssistant,
    config_entry: PikComfortConfigEntry,
    failures: Iterable[MeterFailure],
) -> None:
    """Keep one bounded warning per meter that failed to parse.

    Recovery or an authoritative disappearance removes the issue. Repeating a
    refresh with the same failure reuses the same issue id, so issues do not
    accumulate.
    """
    expected: set[str] = set()
    for failure in failures:
        issue_id = malformed_meter_issue_id(config_entry, failure.key)
        expected.add(issue_id)
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            config_entry_id=config_entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=MALFORMED_METER_ISSUE,
            translation_placeholders={
                "meter": failure.meter_id or failure.label or failure.key,
                "error": failure.error,
            },
        )

    for issue in _owned_issues(
        hass, config_entry, MALFORMED_METER_ISSUE
    ).values():
        if issue.issue_id not in expected:
            ir.async_delete_issue(hass, DOMAIN, issue.issue_id)


def async_reconcile_malformed_ticket_issues(
    hass: HomeAssistant,
    config_entry: PikComfortConfigEntry,
    failures: Iterable[TicketFailure],
) -> None:
    """Keep one bounded warning per ticket that failed to parse.

    Recovery or an authoritative disappearance removes the issue. Repeating a
    refresh with the same failure reuses the same issue id, so issues do not
    accumulate.
    """
    expected: set[str] = set()
    for failure in failures:
        issue_id = malformed_ticket_issue_id(config_entry, failure.key)
        expected.add(issue_id)
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            config_entry_id=config_entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=MALFORMED_TICKET_ISSUE,
            translation_placeholders={
                "ticket": failure.ticket_id or failure.label or failure.key,
                "error": failure.error,
            },
        )

    for issue in _owned_issues(
        hass, config_entry, MALFORMED_TICKET_ISSUE
    ).values():
        if issue.issue_id not in expected:
            ir.async_delete_issue(hass, DOMAIN, issue.issue_id)


def async_reconcile_malformed_payment_issues(
    hass: HomeAssistant,
    config_entry: PikComfortConfigEntry,
    failures: Iterable[PaymentFailure],
) -> None:
    """Keep one bounded warning per payment that failed to parse.

    Recovery or an authoritative disappearance removes the issue. Repeating a
    refresh with the same failure reuses the same issue id, so issues do not
    accumulate.
    """
    expected: set[str] = set()
    for failure in failures:
        issue_id = malformed_payment_issue_id(config_entry, failure.key)
        expected.add(issue_id)
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            config_entry_id=config_entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=MALFORMED_PAYMENT_ISSUE,
            translation_placeholders={
                "payment": failure.payment_id
                or failure.label
                or failure.key,
                "error": failure.error,
            },
        )

    for issue in _owned_issues(
        hass, config_entry, MALFORMED_PAYMENT_ISSUE
    ).values():
        if issue.issue_id not in expected:
            ir.async_delete_issue(hass, DOMAIN, issue.issue_id)


def async_reconcile_malformed_receipt_issues(
    hass: HomeAssistant,
    config_entry: PikComfortConfigEntry,
    failures: Iterable[ReceiptFailure],
) -> None:
    """Keep one bounded warning per receipt that failed to parse.

    Recovery or an authoritative disappearance removes the issue. Repeating a
    refresh with the same failure reuses the same issue id, so issues do not
    accumulate.
    """
    expected: set[str] = set()
    for failure in failures:
        issue_id = malformed_receipt_issue_id(config_entry, failure.key)
        expected.add(issue_id)
        receipt = failure.label or (
            failure.period.isoformat()
            if failure.period is not None
            else failure.key
        )
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            config_entry_id=config_entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=MALFORMED_RECEIPT_ISSUE,
            translation_placeholders={
                "receipt": receipt,
                "error": failure.error,
            },
        )

    for issue in _owned_issues(
        hass, config_entry, MALFORMED_RECEIPT_ISSUE
    ).values():
        if issue.issue_id not in expected:
            ir.async_delete_issue(hass, DOMAIN, issue.issue_id)


def async_delete_unknown_unit_issues(
    hass: HomeAssistant, config_entry: PikComfortConfigEntry
) -> None:
    """Remove every unknown-unit issue owned by this config entry."""
    for issue in _owned_issues(
        hass, config_entry, UNKNOWN_METER_UNIT_ISSUE
    ).values():
        ir.async_delete_issue(hass, DOMAIN, issue.issue_id)


def async_delete_pik_comfort_issues(
    hass: HomeAssistant, config_entry: PikComfortConfigEntry
) -> None:
    """Remove every issue owned by this config entry."""
    registry = ir.async_get(hass)
    for (domain, issue_id), issue in list(registry.issues.items()):
        if domain == DOMAIN and issue.config_entry_id == config_entry.entry_id:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
