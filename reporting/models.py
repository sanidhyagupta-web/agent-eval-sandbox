"""
Data models for the financial reporting pipeline.

Defines enumerations, transaction records, audit records, scheduling, and export records
used throughout the reporting system.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import List, Optional


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------

class ReportFormat(str, Enum):
    """Supported output formats for generated reports."""
    PDF = "pdf"
    CSV = "csv"
    EXCEL = "excel"
    JSON = "json"


class ReportStatus(str, Enum):
    """Lifecycle states for a report generation job."""
    PENDING = "pending"
    RUNNING = "running"
    COMPLETE = "complete"
    FAILED = "failed"


class Currency(str, Enum):
    """ISO 4217 currency codes supported by the platform."""
    USD = "USD"
    EUR = "EUR"
    GBP = "GBP"
    CAD = "CAD"
    AUD = "AUD"
    JPY = "JPY"


# ---------------------------------------------------------------------------
# Core data classes
# ---------------------------------------------------------------------------

@dataclass
class Transaction:
    """
    Represents a single financial transaction processed by the platform.

    Attributes
    ----------
    id:
        Unique identifier for the transaction (UUID string).
    order_id:
        Reference to the originating order.
    amount:
        Monetary value of the transaction (stored as Decimal for precision).
    currency:
        ISO 4217 currency of the amount.
    timestamp:
        UTC datetime when the transaction was recorded.
    type:
        Transaction type, e.g. ``"charge"``, ``"refund"``, ``"adjustment"``.
    status:
        Current status, e.g. ``"success"``, ``"pending"``, ``"failed"``.
    customer_id:
        Identifier of the customer associated with the transaction.
    region:
        Geographic region code, e.g. ``"US-WEST"``, ``"EU-CENTRAL"``.
    """

    id: str
    order_id: str
    amount: Decimal
    currency: Currency
    timestamp: datetime
    type: str
    status: str
    customer_id: str
    region: str

    @classmethod
    def create(
        cls,
        order_id: str,
        amount: Decimal,
        currency: Currency,
        type: str,
        status: str,
        customer_id: str,
        region: str,
        timestamp: Optional[datetime] = None,
    ) -> "Transaction":
        """Factory helper that auto-generates an ``id`` and timestamps."""
        return cls(
            id=str(uuid.uuid4()),
            order_id=order_id,
            amount=amount,
            currency=currency,
            timestamp=timestamp or datetime.utcnow(),
            type=type,
            status=status,
            customer_id=customer_id,
            region=region,
        )


@dataclass
class AuditRecord:
    """
    Immutable record written to the audit trail whenever a financial action occurs.

    ``formatted_amount`` stores the human-readable representation of the monetary
    value at the time of recording; it is used for compliance queries.

    Attributes
    ----------
    id:
        Unique identifier for this audit entry.
    entity_type:
        Category of the audited object, e.g. ``"transaction"``, ``"invoice"``.
    entity_id:
        Identifier of the specific entity that was acted upon.
    action:
        Description of the action performed, e.g. ``"created"``, ``"voided"``.
    amount:
        Numeric amount if applicable; ``None`` for non-monetary actions.
    currency:
        Currency of ``amount``; ``None`` when ``amount`` is ``None``.
    formatted_amount:
        Pre-formatted string representation stored for fast textual queries.
    timestamp:
        UTC datetime the action was performed.
    performed_by:
        Identifier (user ID or system name) of who/what performed the action.
    """

    id: str
    entity_type: str
    entity_id: str
    action: str
    amount: Optional[Decimal]
    currency: Optional[Currency]
    formatted_amount: str
    timestamp: datetime
    performed_by: str

    @classmethod
    def create(
        cls,
        entity_type: str,
        entity_id: str,
        action: str,
        formatted_amount: str,
        performed_by: str,
        amount: Optional[Decimal] = None,
        currency: Optional[Currency] = None,
        timestamp: Optional[datetime] = None,
    ) -> "AuditRecord":
        return cls(
            id=str(uuid.uuid4()),
            entity_type=entity_type,
            entity_id=entity_id,
            action=action,
            amount=amount,
            currency=currency,
            formatted_amount=formatted_amount,
            timestamp=timestamp or datetime.utcnow(),
            performed_by=performed_by,
        )


@dataclass
class ReportSchedule:
    """
    Configuration for a scheduled report generation job.

    Attributes
    ----------
    id:
        Unique schedule identifier.
    report_type:
        Logical name of the report to run, e.g. ``"daily_transactions"``.
    cron_expression:
        Standard cron string controlling when the job fires.
    next_run:
        Pre-computed datetime of the next scheduled execution.
    timezone:
        IANA timezone name used to interpret the cron expression.
    format:
        Desired output format for the generated report.
    recipients:
        List of e-mail addresses to deliver the report to.
    currency:
        Default currency to use when rendering monetary values.
    """

    id: str
    report_type: str
    cron_expression: str
    next_run: datetime
    timezone: str
    format: ReportFormat
    recipients: List[str]
    currency: Currency

    @classmethod
    def create(
        cls,
        report_type: str,
        cron_expression: str,
        next_run: datetime,
        recipients: List[str],
        timezone: str = "UTC",
        format: ReportFormat = ReportFormat.PDF,
        currency: Currency = Currency.USD,
    ) -> "ReportSchedule":
        return cls(
            id=str(uuid.uuid4()),
            report_type=report_type,
            cron_expression=cron_expression,
            next_run=next_run,
            timezone=timezone,
            format=format,
            recipients=recipients,
            currency=currency,
        )


@dataclass
class ExportRecord:
    """
    Metadata recorded after a data export completes successfully.

    Attributes
    ----------
    id:
        Unique export run identifier.
    export_type:
        Target system or format, e.g. ``"quickbooks"``, ``"csv"``.
    rows_exported:
        Number of data rows written to the export file.
    file_path:
        Absolute or relative path to the generated export file.
    created_at:
        UTC datetime when the export was completed.
    format:
        File format of the export.
    """

    id: str
    export_type: str
    rows_exported: int
    file_path: str
    created_at: datetime
    format: ReportFormat

    @classmethod
    def create(
        cls,
        export_type: str,
        rows_exported: int,
        file_path: str,
        format: ReportFormat = ReportFormat.CSV,
        created_at: Optional[datetime] = None,
    ) -> "ExportRecord":
        return cls(
            id=str(uuid.uuid4()),
            export_type=export_type,
            rows_exported=rows_exported,
            file_path=file_path,
            created_at=created_at or datetime.utcnow(),
            format=format,
        )
