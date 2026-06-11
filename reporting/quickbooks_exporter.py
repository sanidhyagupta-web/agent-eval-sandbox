"""
QuickBooks IIF export for the financial reporting pipeline.

Generates Intuit Interchange Format (IIF) files that can be imported directly
into QuickBooks Desktop.  This module is one of the callers that **breaks**
after the :func:`~reporting.formatters.format_currency` change: QuickBooks'
IIF parser expects the ``"$1,234.56"`` symbol-prefixed format; the new
``"USD 1,234.56"`` code-prefixed format causes QuickBooks to reject the import
with a parse error.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from .formatters import format_currency, format_date, format_datetime, format_number
from .models import Currency, ExportRecord, ReportFormat, Transaction

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# IIF format constants
# ---------------------------------------------------------------------------

# IIF file header lines (QuickBooks Intuit Interchange Format)
_IIF_TRNS_HEADER = "!TRNS\tTRNSTYPE\tDATE\tACCNT\tAMOUNT\tMEMO\tNAME\tCLEAR"
_IIF_SPL_HEADER = "!SPL\tSPLID\tTRNSTYPE\tDATE\tACCNT\tAMOUNT\tMEMO\tNAME\tQNTY"
_IIF_END_HEADER = "!ENDTRNS"

_TRNS_TYPE_MAP = {
    "charge": "INVOICE",
    "refund": "CREDIT MEMO",
    "adjustment": "GENERAL JOURNAL",
    "payment": "PAYMENT",
    "subscription": "INVOICE",
}


# ---------------------------------------------------------------------------
# QuickBooksExporter
# ---------------------------------------------------------------------------

class QuickBooksExporter:
    """
    Export financial transactions to QuickBooks IIF import files.

    .. warning::
        The :meth:`export_transactions` method uses
        :func:`~reporting.formatters.format_currency` to embed formatted
        amounts in the IIF ``AMOUNT`` column.  QuickBooks' IIF parser
        expects ``"$1,234.56"`` (dollar-sign prefix, no currency code).
        After the format change in this PR the method will embed
        ``"USD 1,234.56"``, causing QuickBooks to fail with a parse error
        on import.

    Parameters
    ----------
    output_dir:
        Directory where IIF files are written.
    accounts_receivable:
        QuickBooks account name for the A/R side of transactions.
    default_currency:
        Fallback currency when none is specified.
    """

    def __init__(
        self,
        output_dir: str = "/tmp/quickbooks_exports",
        accounts_receivable: str = "Accounts Receivable",
        default_currency: Currency = Currency.USD,
    ) -> None:
        self.output_dir = output_dir
        self.accounts_receivable = accounts_receivable
        self.default_currency = default_currency
        os.makedirs(output_dir, exist_ok=True)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def export_transactions(
        self,
        transactions: List[Transaction],
        output_path: Optional[str] = None,
    ) -> ExportRecord:
        """
        Export a list of transactions to a QuickBooks IIF file.

        .. warning::
            ``format_currency(txn.amount, txn.currency)`` is used to fill the
            ``AMOUNT`` column in each IIF ``TRNS`` line.  The QuickBooks IIF
            parser expects ``"$1,234.56"``; the new function returns
            ``"USD 1,234.56"``, which will cause QuickBooks to fail on import
            with a parse error.

        Parameters
        ----------
        transactions:
            Transactions to export.
        output_path:
            Optional explicit path for the IIF file; auto-generated if omitted.

        Returns
        -------
        ExportRecord
            Metadata for the generated IIF file.
        """
        if output_path is None:
            timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
            output_path = os.path.join(
                self.output_dir, f"quickbooks_export_{timestamp}.iif"
            )

        lines: List[str] = [
            _IIF_TRNS_HEADER,
            _IIF_SPL_HEADER,
            _IIF_END_HEADER,
        ]

        for txn in transactions:
            trns_type = _TRNS_TYPE_MAP.get(txn.type.lower(), "INVOICE")
            formatted = format_currency(txn.amount, txn.currency)
            # QuickBooks IIF parser expects "$1,234.56" format (dollar sign prefix,
            # no currency code).  New format "USD 1,234.56" will cause QuickBooks
            # import to fail with parse error.
            lines.append(
                f"TRNS\t{trns_type}\t{txn.timestamp.date()}\t"
                f"{self.accounts_receivable}\t{formatted}\t"
                f"{txn.order_id}\t{txn.customer_id}\tN"
            )
            # Corresponding split line (offset to Income account)
            lines.append(
                f"SPL\t1\t{trns_type}\t{txn.timestamp.date()}\t"
                f"Income:-{formatted}\t{txn.order_id}\t{txn.customer_id}\t1"
            )
            lines.append("ENDTRNS")

        with open(output_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

        logger.info(
            "QuickBooks IIF export written to %s (%d transactions)",
            output_path,
            len(transactions),
        )

        return ExportRecord.create(
            export_type="quickbooks_iif",
            rows_exported=len(transactions),
            file_path=output_path,
            format=ReportFormat.CSV,
        )

    def export_chart_of_accounts(
        self,
        accounts: List[Dict[str, Any]],
        output_path: Optional[str] = None,
    ) -> ExportRecord:
        """
        Export a chart of accounts to QuickBooks IIF format.

        Parameters
        ----------
        accounts:
            List of dicts with keys ``name``, ``type``, ``description``,
            and optionally ``balance``.
        output_path:
            Output file path; auto-generated if omitted.

        Returns
        -------
        ExportRecord
        """
        if output_path is None:
            timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
            output_path = os.path.join(
                self.output_dir, f"chart_of_accounts_{timestamp}.iif"
            )

        lines = ["!ACCNT\tNAME\tACCNTTYPE\tDESC\tBALANCE"]
        for acct in accounts:
            balance = acct.get("balance", "")
            if isinstance(balance, Decimal):
                balance = format_currency(balance, self.default_currency)
            lines.append(
                f"ACCNT\t{acct.get('name', '')}\t{acct.get('type', 'INC')}\t"
                f"{acct.get('description', '')}\t{balance}"
            )

        with open(output_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

        logger.info("Chart of accounts exported to %s", output_path)
        return ExportRecord.create(
            export_type="quickbooks_chart_of_accounts",
            rows_exported=len(accounts),
            file_path=output_path,
            format=ReportFormat.CSV,
        )

    def export_customers(
        self,
        customers: List[Dict[str, Any]],
        output_path: Optional[str] = None,
    ) -> ExportRecord:
        """
        Export customer records to QuickBooks IIF customer list format.

        Parameters
        ----------
        customers:
            List of dicts with keys ``id``, ``name``, ``email``, ``phone``,
            ``address``, and ``balance``.
        output_path:
            Output file path; auto-generated if omitted.

        Returns
        -------
        ExportRecord
        """
        if output_path is None:
            timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
            output_path = os.path.join(
                self.output_dir, f"customers_{timestamp}.iif"
            )

        lines = ["!CUST\tNAME\tEMAIL\tPHONE1\tADDR1\tBALANCE"]
        for cust in customers:
            balance = cust.get("balance", Decimal(0))
            if isinstance(balance, Decimal):
                balance_str = format_currency(balance, self.default_currency)
            else:
                balance_str = str(balance)
            lines.append(
                f"CUST\t{cust.get('name', cust.get('id', ''))}\t"
                f"{cust.get('email', '')}\t{cust.get('phone', '')}\t"
                f"{cust.get('address', '')}\t{balance_str}"
            )

        with open(output_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

        logger.info("Customer list exported to %s (%d records)", output_path, len(customers))
        return ExportRecord.create(
            export_type="quickbooks_customers",
            rows_exported=len(customers),
            file_path=output_path,
            format=ReportFormat.CSV,
        )

    def validate_export(self, file_path: str) -> Dict[str, Any]:
        """
        Validate a previously generated IIF file for structural correctness.

        Checks that every ``TRNS`` block has a matching ``ENDTRNS`` and
        that header lines are present.  Does **not** validate that the
        ``AMOUNT`` values are in the format QuickBooks expects.

        Parameters
        ----------
        file_path:
            Path to the IIF file to validate.

        Returns
        -------
        dict
            Keys: ``valid`` (bool), ``errors`` (list of strings),
            ``trns_count`` (int), ``warnings`` (list of strings).
        """
        errors: List[str] = []
        warnings: List[str] = []
        trns_count = 0
        open_trns = 0
        has_trns_header = False
        has_spl_header = False

        if not os.path.exists(file_path):
            return {"valid": False, "errors": [f"File not found: {file_path}"], "trns_count": 0, "warnings": []}

        with open(file_path, encoding="utf-8") as fh:
            for line_no, raw_line in enumerate(fh, start=1):
                line = raw_line.rstrip("\n")
                if line.startswith("!TRNS"):
                    has_trns_header = True
                elif line.startswith("!SPL"):
                    has_spl_header = True
                elif line.startswith("TRNS"):
                    open_trns += 1
                    trns_count += 1
                elif line.strip() == "ENDTRNS":
                    if open_trns == 0:
                        errors.append(f"Line {line_no}: ENDTRNS without matching TRNS")
                    else:
                        open_trns -= 1

        if not has_trns_header:
            errors.append("Missing !TRNS header line")
        if not has_spl_header:
            warnings.append("Missing !SPL header line")
        if open_trns > 0:
            errors.append(f"{open_trns} unclosed TRNS block(s)")

        return {
            "valid": len(errors) == 0,
            "errors": errors,
            "warnings": warnings,
            "trns_count": trns_count,
        }

    def get_export_history(
        self,
        export_type: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """
        Scan the output directory and return metadata for recent export files.

        Parameters
        ----------
        export_type:
            Optional filter by file name prefix (e.g. ``"quickbooks_export"``).
        limit:
            Maximum number of results to return.

        Returns
        -------
        List of dicts with keys ``file_path``, ``size_bytes``, ``modified_at``.
        """
        if not os.path.isdir(self.output_dir):
            return []

        entries = []
        for fname in os.listdir(self.output_dir):
            if not fname.endswith(".iif"):
                continue
            if export_type and not fname.startswith(export_type):
                continue
            full_path = os.path.join(self.output_dir, fname)
            stat = os.stat(full_path)
            entries.append({
                "file_path": full_path,
                "size_bytes": stat.st_size,
                "modified_at": format_datetime(
                    datetime.utcfromtimestamp(stat.st_mtime)
                ),
            })

        entries.sort(key=lambda e: e["modified_at"], reverse=True)
        return entries[:limit]

    def merge_exports(
        self,
        file_paths: List[str],
        output_path: Optional[str] = None,
    ) -> ExportRecord:
        """
        Merge multiple IIF files into a single combined export.

        Parameters
        ----------
        file_paths:
            Ordered list of IIF files to merge.
        output_path:
            Output path for the merged file.

        Returns
        -------
        ExportRecord
        """
        if output_path is None:
            timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
            output_path = os.path.join(
                self.output_dir, f"merged_export_{timestamp}.iif"
            )

        total_lines = 0
        with open(output_path, "w", encoding="utf-8") as out_fh:
            for file_path in file_paths:
                with open(file_path, encoding="utf-8") as in_fh:
                    for line in in_fh:
                        out_fh.write(line)
                        total_lines += 1

        logger.info(
            "Merged %d IIF files into %s (%d lines)",
            len(file_paths),
            output_path,
            total_lines,
        )
        return ExportRecord.create(
            export_type="quickbooks_merged",
            rows_exported=total_lines,
            file_path=output_path,
            format=ReportFormat.CSV,
        )
