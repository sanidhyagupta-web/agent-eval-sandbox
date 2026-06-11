"""
Audit logging for the spending limits service.

Provides structured audit trails and compliance report generation
for all limit-related events (checks, overrides, tier changes).
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional


def _now_utc() -> datetime:
    return datetime.now(tz=timezone.utc)


def _make_aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _decimal_default(obj: Any) -> Any:
    """JSON serialiser helper for Decimal and datetime."""
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj)} is not JSON serialisable")


class LimitAuditLogger:
    """
    Records and retrieves audit events for spending limit operations.

    All events are stored in an in-memory list keyed by account_id for
    simplicity. In production this would delegate to a persistent store.
    """

    # Event type constants
    EVENT_LIMIT_CHECK = "LIMIT_CHECK"
    EVENT_OVERRIDE_APPLIED = "OVERRIDE_APPLIED"
    EVENT_TIER_CHANGE = "TIER_CHANGE"

    def __init__(self) -> None:
        # account_id -> list of event dicts
        self._events: Dict[str, List[Dict[str, Any]]] = {}
        # global list preserving insertion order for reports
        self._all_events: List[Dict[str, Any]] = []

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _record(self, account_id: str, event: Dict[str, Any]) -> None:
        self._events.setdefault(account_id, []).append(event)
        self._all_events.append(event)

    def _make_event(self, event_type: str, account_id: str, **kwargs: Any) -> Dict[str, Any]:
        event: Dict[str, Any] = {
            "event_id": str(uuid.uuid4()),
            "event_type": event_type,
            "account_id": account_id,
            "timestamp": _now_utc(),
        }
        event.update(kwargs)
        return event

    # ------------------------------------------------------------------
    # Public logging methods
    # ------------------------------------------------------------------

    def log_limit_check(
        self,
        account_id: str,
        amount: Decimal,
        result: Any,  # LimitCheckResult — kept as Any to avoid circular import
        request_id: str,
    ) -> None:
        """
        Record a limit-check event including the outcome and usage figures.
        """
        event = self._make_event(
            self.EVENT_LIMIT_CHECK,
            account_id,
            request_id=request_id,
            amount=amount,
            allowed=result.allowed,
            limit_type=result.limit_type,
            limit_value=result.limit_value,
            current_usage=result.current_usage,
            remaining=result.remaining,
            message=result.message,
        )
        self._record(account_id, event)

    def log_override_applied(
        self,
        account_id: str,
        override_id: str,
        approved_by: str,
        old_limit: Decimal,
        new_limit: Decimal,
    ) -> None:
        """
        Record that a limit override was applied to an account.
        """
        event = self._make_event(
            self.EVENT_OVERRIDE_APPLIED,
            account_id,
            override_id=override_id,
            approved_by=approved_by,
            old_limit=old_limit,
            new_limit=new_limit,
        )
        self._record(account_id, event)

    def log_tier_change(
        self,
        account_id: str,
        old_tier: str,
        new_tier: str,
        changed_by: str,
    ) -> None:
        """
        Record that an account's tier was updated.
        """
        event = self._make_event(
            self.EVENT_TIER_CHANGE,
            account_id,
            old_tier=old_tier,
            new_tier=new_tier,
            changed_by=changed_by,
        )
        self._record(account_id, event)

    # ------------------------------------------------------------------
    # Retrieval methods
    # ------------------------------------------------------------------

    def get_audit_trail(
        self,
        account_id: str,
        from_date: date,
        to_date: date,
    ) -> List[Dict[str, Any]]:
        """
        Return all audit events for *account_id* between *from_date* and
        *to_date* (inclusive), ordered by timestamp ascending.
        """
        from_dt = _make_aware(datetime(from_date.year, from_date.month, from_date.day, 0, 0, 0))
        to_dt = _make_aware(datetime(to_date.year, to_date.month, to_date.day, 23, 59, 59, 999999))

        events = self._events.get(account_id, [])
        return [
            e
            for e in events
            if from_dt <= _make_aware(e["timestamp"]) <= to_dt
        ]

    def export_compliance_report(
        self,
        from_date: date,
        to_date: date,
        format: str = "json",
    ) -> str:
        """
        Export a compliance report for all accounts covering events between
        *from_date* and *to_date*.

        Parameters
        ----------
        from_date : date
            Start of the reporting window (inclusive).
        to_date : date
            End of the reporting window (inclusive).
        format : str
            Output format — only ``"json"`` is supported in this version.

        Returns
        -------
        str
            Serialised compliance report.
        """
        if format.lower() != "json":
            raise ValueError(
                f"Unsupported format '{format}'. Only 'json' is currently supported."
            )

        from_dt = _make_aware(datetime(from_date.year, from_date.month, from_date.day, 0, 0, 0))
        to_dt = _make_aware(datetime(to_date.year, to_date.month, to_date.day, 23, 59, 59, 999999))

        included = [
            e
            for e in self._all_events
            if from_dt <= _make_aware(e["timestamp"]) <= to_dt
        ]

        # Aggregate stats
        accounts_seen: set[str] = set()
        denied_checks = 0
        overrides_applied = 0
        tier_changes = 0

        for e in included:
            accounts_seen.add(e["account_id"])
            if e["event_type"] == self.EVENT_LIMIT_CHECK and not e.get("allowed", True):
                denied_checks += 1
            elif e["event_type"] == self.EVENT_OVERRIDE_APPLIED:
                overrides_applied += 1
            elif e["event_type"] == self.EVENT_TIER_CHANGE:
                tier_changes += 1

        report = {
            "report_id": str(uuid.uuid4()),
            "generated_at": _now_utc(),
            "period": {
                "from": from_date,
                "to": to_date,
            },
            "summary": {
                "total_events": len(included),
                "unique_accounts": len(accounts_seen),
                "denied_transactions": denied_checks,
                "overrides_applied": overrides_applied,
                "tier_changes": tier_changes,
            },
            "events": included,
        }

        return json.dumps(report, default=_decimal_default, indent=2)
