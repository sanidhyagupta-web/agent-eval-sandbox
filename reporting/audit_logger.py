"""
Audit logger for the financial reporting pipeline.

Records every financial action to an immutable audit trail.  This module is
the critical location in the call graph where the changed
:func:`~reporting.formatters.format_currency` function creates a data
integrity problem: ``formatted_amount`` values in existing audit records were
written in the old ``"$1,234.56"`` format, while new records are written in
``"USD 1,234.56"`` format.  Textual queries against the ``formatted_amount``
column (e.g. :meth:`AuditLogger.find_by_amount_string`) will silently return
incomplete results across the mixed dataset.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from .formatters import format_currency, format_date, format_datetime, format_number
from .models import AuditRecord, Currency, Transaction

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Minimal in-memory DB stub (replace with SQLAlchemy Session in production)
# ---------------------------------------------------------------------------

class _InMemoryDb:
    """Thin stub that mimics a SQLAlchemy session for demo purposes."""

    def __init__(self) -> None:
        self._records: List[AuditRecord] = []

    def add(self, record: AuditRecord) -> None:
        self._records.append(record)

    def commit(self) -> None:
        pass  # no-op for in-memory store

    def query(self, model_cls: Any) -> "_QuerySet":
        return _QuerySet(list(self._records))


class _QuerySet:
    def __init__(self, records: List[AuditRecord]) -> None:
        self._records = records

    def filter(self, *predicates: Any) -> "_QuerySet":
        # Predicates are ignored in the stub; real implementation uses SQLAlchemy
        return self

    def filter_by(self, **kwargs: Any) -> "_QuerySet":
        filtered = self._records
        for attr, val in kwargs.items():
            filtered = [r for r in filtered if getattr(r, attr, None) == val]
        return _QuerySet(filtered)

    def order_by(self, *args: Any) -> "_QuerySet":
        return self

    def limit(self, n: int) -> "_QuerySet":
        return _QuerySet(self._records[:n])

    def all(self) -> List[AuditRecord]:
        return list(self._records)

    def first(self) -> Optional[AuditRecord]:
        return self._records[0] if self._records else None

    def count(self) -> int:
        return len(self._records)


# ---------------------------------------------------------------------------
# AuditLogger
# ---------------------------------------------------------------------------

class AuditLogger:
    """
    Records and queries the financial audit trail.

    Each write operation calls :func:`~reporting.formatters.format_currency` to
    produce a ``formatted_amount`` string that is stored alongside the numeric
    amount.  After the format change in this PR, new records carry
    ``"USD 1,234.56"`` while historical records carry ``"$1,234.56"``.
    Methods that query by ``formatted_amount`` pattern are therefore affected.

    Parameters
    ----------
    db:
        Database session (SQLAlchemy Session or compatible stub).
    performed_by:
        Default actor identifier used when none is supplied explicitly.
    """

    def __init__(
        self,
        db: Optional[Any] = None,
        performed_by: str = "system",
    ) -> None:
        self.db = db if db is not None else _InMemoryDb()
        self.performed_by = performed_by

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------

    def log_transaction(
        self,
        transaction: Transaction,
        action: str = "created",
        performed_by: Optional[str] = None,
    ) -> AuditRecord:
        """
        Record a financial transaction event to the audit trail.

        The formatted amount is produced by :func:`~reporting.formatters.format_currency`
        and stored in ``AuditRecord.formatted_amount``.  With the format change
        in this PR the stored value changes from ``"$1,234.56"`` to
        ``"USD 1,234.56"``, creating a mixed-format dataset.

        Parameters
        ----------
        transaction:
            The transaction being audited.
        action:
            Verb describing the action, e.g. ``"created"``, ``"voided"``.
        performed_by:
            Actor identifier; falls back to ``self.performed_by``.

        Returns
        -------
        AuditRecord
            The newly created audit record.
        """
        formatted = format_currency(transaction.amount, transaction.currency)
        record = AuditRecord(
            id=str(uuid.uuid4()),
            entity_type="transaction",
            entity_id=transaction.id,
            action=action,
            amount=transaction.amount,
            currency=transaction.currency,
            formatted_amount=formatted,  # stores "USD 1,234.56" (new format)
            timestamp=datetime.utcnow(),
            performed_by=performed_by or self.performed_by,
        )
        self.db.add(record)
        self.db.commit()
        logger.info(
            "Audit record created: entity=%s id=%s action=%s amount=%s",
            record.entity_type,
            record.entity_id,
            record.action,
            formatted,
        )
        return record

    def log_adjustment(
        self,
        entity_id: str,
        amount: Decimal,
        currency: Currency,
        reason: str,
        performed_by: Optional[str] = None,
    ) -> AuditRecord:
        """Log a manual financial adjustment."""
        formatted = format_currency(amount, currency)
        record = AuditRecord(
            id=str(uuid.uuid4()),
            entity_type="adjustment",
            entity_id=entity_id,
            action=f"adjusted: {reason}",
            amount=amount,
            currency=currency,
            formatted_amount=formatted,
            timestamp=datetime.utcnow(),
            performed_by=performed_by or self.performed_by,
        )
        self.db.add(record)
        self.db.commit()
        return record

    def log_void(
        self,
        transaction: Transaction,
        reason: str,
        performed_by: Optional[str] = None,
    ) -> AuditRecord:
        """Log that a transaction was voided."""
        formatted = format_currency(transaction.amount, transaction.currency)
        record = AuditRecord(
            id=str(uuid.uuid4()),
            entity_type="transaction",
            entity_id=transaction.id,
            action=f"voided: {reason}",
            amount=transaction.amount,
            currency=transaction.currency,
            formatted_amount=formatted,
            timestamp=datetime.utcnow(),
            performed_by=performed_by or self.performed_by,
        )
        self.db.add(record)
        self.db.commit()
        return record

    # ------------------------------------------------------------------
    # Query operations — the methods below are affected by the format change
    # ------------------------------------------------------------------

    def search_audit_trail(
        self,
        query: str,
        from_date: datetime,
        to_date: datetime,
    ) -> List[AuditRecord]:
        """
        Search audit records within a date range.

        Parameters
        ----------
        query:
            Substring matched against ``entity_id``, ``action``, or
            ``formatted_amount``.
        from_date / to_date:
            Inclusive UTC date range.

        Returns
        -------
        List[AuditRecord]
        """
        all_records: List[AuditRecord] = self.db.query(AuditRecord).all()
        results = []
        for record in all_records:
            if not (from_date <= record.timestamp <= to_date):
                continue
            if (
                query.lower() in record.entity_id.lower()
                or query.lower() in record.action.lower()
                or query.lower() in record.formatted_amount.lower()
            ):
                results.append(record)
        return results

    def find_by_amount_string(self, formatted_amount_query: str) -> List[AuditRecord]:
        """
        Find audit records whose ``formatted_amount`` matches a pattern.

        .. warning::
            This method queries ``audit_records`` WHERE ``formatted_amount``
            LIKE ``%query%``.  After the format change in this PR:

            * Existing audit records have ``formatted_amount = "$1,234.56"``
              (old format).
            * New records have ``formatted_amount = "USD 1,234.56"``
              (new format).

            Queries for ``"$1,234.56"`` will find old records but not new ones.
            Queries for ``"USD 1,234.56"`` will find new records but not old ones.
            The mixed dataset causes audit queries to silently return incomplete
            results, breaking compliance reporting.

        Parameters
        ----------
        formatted_amount_query:
            The formatted amount string to search for (partial match).

        Returns
        -------
        List[AuditRecord]
        """
        # Production implementation:
        # return self.db.query(AuditRecord).filter(
        #     AuditRecord.formatted_amount.like(f"%{formatted_amount_query}%")
        # ).all()

        # Stub implementation for demo:
        all_records: List[AuditRecord] = self.db.query(AuditRecord).all()
        return [
            r for r in all_records
            if formatted_amount_query in r.formatted_amount
        ]

    # ------------------------------------------------------------------
    # Compliance and analytics
    # ------------------------------------------------------------------

    def get_compliance_report(
        self,
        from_date: datetime,
        to_date: datetime,
        entity_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Produce a compliance summary for a date range.

        Returns aggregate counts and totals broken down by action type.
        """
        all_records: List[AuditRecord] = self.db.query(AuditRecord).all()
        in_range = [
            r for r in all_records
            if from_date <= r.timestamp <= to_date
            and (entity_type is None or r.entity_type == entity_type)
        ]

        action_counts: Dict[str, int] = {}
        action_totals: Dict[str, Decimal] = {}
        for record in in_range:
            action_counts[record.action] = action_counts.get(record.action, 0) + 1
            if record.amount is not None:
                action_totals[record.action] = (
                    action_totals.get(record.action, Decimal(0)) + record.amount
                )

        return {
            "from_date": format_date(from_date),
            "to_date": format_date(to_date),
            "total_records": len(in_range),
            "action_counts": action_counts,
            "action_totals": {
                k: str(v) for k, v in action_totals.items()
            },
        }

    def get_anomalies(
        self,
        threshold: Decimal,
        currency: Currency,
        from_date: Optional[datetime] = None,
        to_date: Optional[datetime] = None,
    ) -> List[AuditRecord]:
        """
        Return audit records whose ``amount`` exceeds the given threshold.

        Parameters
        ----------
        threshold:
            Minimum amount (inclusive) to flag as anomalous.
        currency:
            Only consider records in this currency.
        from_date / to_date:
            Optional date window.
        """
        all_records: List[AuditRecord] = self.db.query(AuditRecord).all()
        results = []
        for record in all_records:
            if record.amount is None or record.currency != currency:
                continue
            if from_date and record.timestamp < from_date:
                continue
            if to_date and record.timestamp > to_date:
                continue
            if record.amount >= threshold:
                results.append(record)
        logger.info(
            "Anomaly scan found %d records above %s",
            len(results),
            format_currency(threshold, currency),
        )
        return results

    def reconcile_transactions(
        self,
        transactions: List[Transaction],
    ) -> Dict[str, Any]:
        """
        Cross-reference transactions against the audit trail.

        Returns a reconciliation report with matched, unmatched, and
        duplicate entries.
        """
        all_records: List[AuditRecord] = self.db.query(AuditRecord).all()
        audited_ids = {r.entity_id for r in all_records}
        txn_ids = {t.id for t in transactions}

        matched = txn_ids & audited_ids
        unmatched_txns = txn_ids - audited_ids
        orphaned_audits = audited_ids - txn_ids

        return {
            "matched_count": len(matched),
            "unmatched_transaction_ids": list(unmatched_txns),
            "orphaned_audit_ids": list(orphaned_audits),
            "reconciliation_rate": (
                format_number((len(matched) / len(txn_ids) * 100) if txn_ids else 0.0)
                + "%"
            ),
        }

    def export_for_regulators(
        self,
        from_date: datetime,
        to_date: datetime,
        output_path: str,
    ) -> int:
        """
        Export the audit trail to a pipe-delimited flat file for regulators.

        Returns the number of records written.
        """
        all_records: List[AuditRecord] = self.db.query(AuditRecord).all()
        in_range = [
            r for r in all_records
            if from_date <= r.timestamp <= to_date
        ]

        lines = [
            "id|entity_type|entity_id|action|formatted_amount|timestamp|performed_by"
        ]
        for record in in_range:
            lines.append(
                "|".join([
                    record.id,
                    record.entity_type,
                    record.entity_id,
                    record.action,
                    record.formatted_amount,
                    format_datetime(record.timestamp),
                    record.performed_by,
                ])
            )

        with open(output_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))

        logger.info(
            "Exported %d audit records to %s for regulatory review.",
            len(in_range),
            output_path,
        )
        return len(in_range)

    def get_user_transaction_history(
        self,
        user_id: str,
        limit: int = 100,
    ) -> List[AuditRecord]:
        """
        Return recent audit records associated with a specific user.

        Parameters
        ----------
        user_id:
            The customer or system actor whose history to retrieve.
        limit:
            Maximum number of records to return (most recent first).
        """
        all_records: List[AuditRecord] = self.db.query(AuditRecord).all()
        user_records = [
            r for r in all_records
            if r.performed_by == user_id or r.entity_id.startswith(user_id)
        ]
        user_records.sort(key=lambda r: r.timestamp, reverse=True)
        return user_records[:limit]

    def get_high_value_transactions(
        self,
        min_amount: Decimal,
        currency: Currency,
    ) -> List[AuditRecord]:
        """
        Return all audit records where the amount is at or above ``min_amount``.

        Parameters
        ----------
        min_amount:
            Lower bound for the amount filter.
        currency:
            Currency to match.
        """
        all_records: List[AuditRecord] = self.db.query(AuditRecord).all()
        results = [
            r for r in all_records
            if r.currency == currency
            and r.amount is not None
            and r.amount >= min_amount
        ]
        logger.debug(
            "High-value query (>= %s) returned %d records.",
            format_currency(min_amount, currency),
            len(results),
        )
        return results

    def flag_suspicious(
        self,
        transaction: Transaction,
        reason: str,
        performed_by: Optional[str] = None,
    ) -> AuditRecord:
        """
        Flag a transaction as suspicious and create an audit record.

        Parameters
        ----------
        transaction:
            The transaction to flag.
        reason:
            Description of the suspicion.
        performed_by:
            Actor raising the flag.
        """
        formatted = format_currency(transaction.amount, transaction.currency)
        record = AuditRecord(
            id=str(uuid.uuid4()),
            entity_type="transaction",
            entity_id=transaction.id,
            action=f"flagged_suspicious: {reason}",
            amount=transaction.amount,
            currency=transaction.currency,
            formatted_amount=formatted,
            timestamp=datetime.utcnow(),
            performed_by=performed_by or self.performed_by,
        )
        self.db.add(record)
        self.db.commit()
        logger.warning(
            "Transaction %s flagged as suspicious by %s: %s",
            transaction.id,
            performed_by or self.performed_by,
            reason,
        )
        return record

    def bulk_import_historical(
        self,
        records: List[Dict[str, Any]],
    ) -> int:
        """
        Import a batch of historical audit records (e.g. from a data migration).

        Each dict must contain the fields of :class:`~reporting.models.AuditRecord`.
        Returns the number of records successfully imported.
        """
        imported = 0
        for raw in records:
            try:
                record = AuditRecord(
                    id=raw.get("id", str(uuid.uuid4())),
                    entity_type=raw["entity_type"],
                    entity_id=raw["entity_id"],
                    action=raw["action"],
                    amount=Decimal(str(raw["amount"])) if raw.get("amount") else None,
                    currency=Currency(raw["currency"]) if raw.get("currency") else None,
                    formatted_amount=raw.get("formatted_amount", ""),
                    timestamp=raw.get("timestamp", datetime.utcnow()),
                    performed_by=raw.get("performed_by", "migration"),
                )
                self.db.add(record)
                imported += 1
            except (KeyError, ValueError) as exc:
                logger.error("Failed to import audit record: %s — %s", raw, exc)
        self.db.commit()
        logger.info("Bulk import: %d records imported.", imported)
        return imported
