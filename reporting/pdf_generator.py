"""
PDF report generator for the financial reporting pipeline.

Uses :func:`~reporting.formatters.format_currency` to render monetary amounts
inside tables and summary sections.  The new ``"USD 1,234.56"`` format returned
by the updated function is used purely for display; no downstream parsing occurs,
so this caller is fully compatible with the changed function.
"""

from __future__ import annotations

import io
import logging
import os
import textwrap
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from .formatters import (
    format_currency,
    format_date,
    format_datetime,
    format_duration,
    format_number,
    format_percentage,
    truncate_string,
)
from .models import (
    AuditRecord,
    Currency,
    ExportRecord,
    ReportFormat,
    ReportStatus,
    Transaction,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_COLUMN_SEPARATOR = " | "
_LINE_WIDTH = 100


def _header_line(title: str, width: int = _LINE_WIDTH) -> str:
    return title.center(width, "=")


def _section_line(title: str, width: int = _LINE_WIDTH) -> str:
    return f"\n{title}\n{'-' * len(title)}"


def _table_row(*cells: str, col_widths: List[int]) -> str:
    padded = [str(c).ljust(w) for c, w in zip(cells, col_widths)]
    return _COLUMN_SEPARATOR.join(padded)


def _table_header(columns: List[str], col_widths: List[int]) -> str:
    header = _table_row(*columns, col_widths=col_widths)
    divider = "-+-".join("-" * w for w in col_widths)
    return f"{header}\n{divider}"


# ---------------------------------------------------------------------------
# PdfReportGenerator
# ---------------------------------------------------------------------------

class PdfReportGenerator:
    """
    Generate text-based PDF-like financial reports.

    In a production environment this class would use a library such as
    ReportLab or WeasyPrint.  Here we produce structured text output for
    demonstration and testing purposes.

    Parameters
    ----------
    output_dir:
        Directory where generated report files are saved.
    company_name:
        Company name included in report headers.
    default_currency:
        Fallback currency when individual transactions carry no override.
    """

    def __init__(
        self,
        output_dir: str = "/tmp/reports",
        company_name: str = "Acme Corp",
        default_currency: Currency = Currency.USD,
    ) -> None:
        self.output_dir = output_dir
        self.company_name = company_name
        self.default_currency = default_currency
        os.makedirs(output_dir, exist_ok=True)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def generate_transaction_report(
        self,
        transactions: List[Transaction],
        title: str = "Transaction Report",
        from_date: Optional[datetime] = None,
        to_date: Optional[datetime] = None,
    ) -> ExportRecord:
        """
        Render a paginated transaction listing.

        Each row shows the transaction ID, order ID, customer, formatted amount,
        type, and status.  Monetary values are formatted via
        :func:`~reporting.formatters.format_currency`; the resulting strings
        (e.g. ``"USD 1,234.56"``) are display-only.

        Parameters
        ----------
        transactions:
            Ordered list of :class:`~reporting.models.Transaction` objects.
        title:
            Report title printed in the header.
        from_date / to_date:
            Optional date range shown in the sub-header.

        Returns
        -------
        ExportRecord
            Metadata record describing the generated file.
        """
        lines: List[str] = []

        # ---- Header ----
        lines.append(_header_line(self.company_name))
        lines.append(_header_line(title))
        if from_date and to_date:
            lines.append(
                _header_line(
                    f"{format_date(from_date)}  to  {format_date(to_date)}"
                )
            )
        lines.append(f"Generated: {format_datetime(datetime.utcnow())} UTC")
        lines.append("")

        # ---- Summary block ----
        total = sum(t.amount for t in transactions)
        currency = transactions[0].currency if transactions else self.default_currency
        lines.append(_section_line("Summary"))
        lines.append(f"  Total transactions : {format_number(len(transactions))}")
        lines.append(f"  Total amount       : {format_currency(total, currency)}")
        lines.append(
            f"  Average amount     : {format_currency(total / len(transactions) if transactions else Decimal(0), currency)}"
        )
        lines.append("")

        # ---- Table ----
        col_widths = [36, 20, 20, 18, 15, 10]
        columns = ["Transaction ID", "Order ID", "Customer", "Amount", "Type", "Status"]
        lines.append(_section_line("Transactions"))
        lines.append(_table_header(columns, col_widths))

        for txn in transactions:
            formatted_amount = format_currency(txn.amount, txn.currency)
            lines.append(
                _table_row(
                    txn.id,
                    txn.order_id,
                    txn.customer_id,
                    formatted_amount,
                    txn.type,
                    txn.status,
                    col_widths=col_widths,
                )
            )

        lines.append("")
        lines.append(f"  Sub-total: {format_currency(total, currency)}")
        lines.append("")

        # ---- Footer ----
        lines.append("=" * _LINE_WIDTH)
        lines.append("CONFIDENTIAL — FOR INTERNAL USE ONLY")
        lines.append("=" * _LINE_WIDTH)

        content = "\n".join(lines)
        file_path = self._write_file("transaction_report", content)
        logger.info("Transaction report written to %s", file_path)

        return ExportRecord.create(
            export_type="pdf_transaction_report",
            rows_exported=len(transactions),
            file_path=file_path,
            format=ReportFormat.PDF,
        )

    def generate_summary_report(
        self,
        transactions: List[Transaction],
        group_by: str = "region",
    ) -> ExportRecord:
        """
        Render an aggregated summary report grouped by a given attribute.

        Supports grouping by ``"region"``, ``"type"``, ``"currency"``, or
        ``"status"``.  Each group shows count, total, and average, with
        amounts formatted via :func:`~reporting.formatters.format_currency`.

        Parameters
        ----------
        transactions:
            Full list of transactions to aggregate.
        group_by:
            Transaction attribute to group on.

        Returns
        -------
        ExportRecord
            Metadata for the generated file.
        """
        lines: List[str] = []

        lines.append(_header_line(self.company_name))
        lines.append(_header_line(f"Summary Report — Grouped by {group_by.title()}"))
        lines.append(f"Generated: {format_datetime(datetime.utcnow())} UTC")
        lines.append("")

        # Build groups
        groups: Dict[str, List[Transaction]] = {}
        for txn in transactions:
            key = str(getattr(txn, group_by, "unknown"))
            groups.setdefault(key, []).append(txn)

        col_widths = [25, 10, 22, 22]
        columns = [group_by.title(), "Count", "Total", "Average"]
        lines.append(_table_header(columns, col_widths))

        overall_total = Decimal(0)
        for group_key in sorted(groups):
            group_txns = groups[group_key]
            group_total = sum(t.amount for t in group_txns)
            group_avg = group_total / len(group_txns)
            currency = group_txns[0].currency
            overall_total += group_total
            lines.append(
                _table_row(
                    group_key,
                    format_number(len(group_txns)),
                    format_currency(group_total, currency),
                    format_currency(group_avg, currency),
                    col_widths=col_widths,
                )
            )

        lines.append("")
        grand_currency = transactions[0].currency if transactions else self.default_currency
        lines.append(f"  Grand total: {format_currency(overall_total, grand_currency)}")
        lines.append("")

        content = "\n".join(lines)
        file_path = self._write_file("summary_report", content)
        logger.info("Summary report written to %s", file_path)

        return ExportRecord.create(
            export_type="pdf_summary_report",
            rows_exported=len(groups),
            file_path=file_path,
            format=ReportFormat.PDF,
        )

    def generate_invoice(
        self,
        transaction: Transaction,
        line_items: List[Dict[str, Any]],
        tax_rate: float = 0.0,
        notes: str = "",
    ) -> ExportRecord:
        """
        Render a customer-facing invoice PDF for a single transaction.

        Line items each carry a description, quantity, unit price, and subtotal.
        All monetary cells are formatted with :func:`~reporting.formatters.format_currency`,
        so they appear as ``"USD 49.99"`` in the output document.

        Parameters
        ----------
        transaction:
            The transaction this invoice is for.
        line_items:
            List of dicts with keys ``description``, ``quantity``, ``unit_price``.
        tax_rate:
            Optional tax percentage (e.g. ``0.08`` for 8 %).
        notes:
            Free-form notes appended at the bottom of the invoice.

        Returns
        -------
        ExportRecord
        """
        lines: List[str] = []
        currency = transaction.currency

        lines.append(_header_line(self.company_name))
        lines.append(_header_line("INVOICE"))
        lines.append(f"  Invoice #  : {transaction.order_id}")
        lines.append(f"  Date       : {format_date(transaction.timestamp)}")
        lines.append(f"  Customer   : {transaction.customer_id}")
        lines.append(f"  Region     : {transaction.region}")
        lines.append("")

        # Line items table
        col_widths = [40, 8, 18, 18]
        columns = ["Description", "Qty", "Unit Price", "Subtotal"]
        lines.append(_section_line("Line Items"))
        lines.append(_table_header(columns, col_widths))

        subtotal = Decimal(0)
        for item in line_items:
            qty = item.get("quantity", 1)
            unit_price = Decimal(str(item.get("unit_price", "0")))
            item_subtotal = unit_price * qty
            subtotal += item_subtotal
            lines.append(
                _table_row(
                    truncate_string(item.get("description", ""), 40),
                    str(qty),
                    format_currency(unit_price, currency),
                    format_currency(item_subtotal, currency),
                    col_widths=col_widths,
                )
            )

        tax_amount = subtotal * Decimal(str(tax_rate))
        total = subtotal + tax_amount

        lines.append("")
        lines.append(f"{'Subtotal:':>60}  {format_currency(subtotal, currency)}")
        if tax_rate:
            lines.append(
                f"{'Tax (' + format_percentage(tax_rate * 100) + '):':>60}  "
                f"{format_currency(tax_amount, currency)}"
            )
        lines.append(f"{'TOTAL:':>60}  {format_currency(total, currency)}")
        lines.append("")

        if notes:
            lines.append(_section_line("Notes"))
            for note_line in textwrap.wrap(notes, width=_LINE_WIDTH):
                lines.append(f"  {note_line}")
            lines.append("")

        lines.append("=" * _LINE_WIDTH)
        lines.append("Thank you for your business.")
        lines.append("=" * _LINE_WIDTH)

        content = "\n".join(lines)
        file_path = self._write_file(f"invoice_{transaction.order_id}", content)
        logger.info("Invoice written to %s", file_path)

        return ExportRecord.create(
            export_type="pdf_invoice",
            rows_exported=len(line_items),
            file_path=file_path,
            format=ReportFormat.PDF,
        )

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _write_file(self, name: str, content: str) -> str:
        timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
        file_path = os.path.join(self.output_dir, f"{name}_{timestamp}.txt")
        with open(file_path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return file_path

    def _paginate(self, lines: List[str], page_size: int = 60) -> List[List[str]]:
        """Split *lines* into pages of at most *page_size* lines each."""
        return [lines[i : i + page_size] for i in range(0, len(lines), page_size)]
