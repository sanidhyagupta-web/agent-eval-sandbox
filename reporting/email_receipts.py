"""
Email receipt generator for the financial reporting pipeline.

Produces HTML email bodies for order confirmations, refund notifications, and
subscription billing notices.  Monetary amounts are formatted with
:func:`~reporting.formatters.format_currency`; the new ``"USD 1,234.56"``
output is used purely for display inside the HTML, so this caller is fully
compatible with the changed function.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from .formatters import (
    format_currency,
    format_date,
    format_datetime,
    format_percentage,
    truncate_string,
)
from .models import Currency, ExportRecord, ReportFormat, Transaction

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Shared HTML fragments
# ---------------------------------------------------------------------------

_HTML_HEAD = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1.0"/>
  <title>{title}</title>
  <style>
    body {{ font-family: Arial, sans-serif; color: #333; max-width: 600px; margin: 0 auto; padding: 20px; }}
    .header {{ background-color: #2c3e50; color: white; padding: 20px; text-align: center; border-radius: 4px 4px 0 0; }}
    .body {{ background-color: #fff; padding: 20px; border: 1px solid #ddd; }}
    .footer {{ background-color: #ecf0f1; padding: 10px; text-align: center; font-size: 12px; color: #888; border-radius: 0 0 4px 4px; }}
    table {{ width: 100%; border-collapse: collapse; margin: 10px 0; }}
    th {{ background-color: #2c3e50; color: white; padding: 8px; text-align: left; }}
    td {{ padding: 8px; border-bottom: 1px solid #ddd; }}
    .amount {{ text-align: right; font-weight: bold; }}
    .total-row {{ background-color: #f8f9fa; font-weight: bold; }}
    .highlight {{ color: #27ae60; }}
    .warning {{ color: #e74c3c; }}
  </style>
</head>
<body>
"""

_HTML_TAIL = """\
</body>
</html>
"""


def _html_header(company: str, subtitle: str) -> str:
    return f'<div class="header"><h1>{company}</h1><p>{subtitle}</p></div>\n'


def _html_footer(support_email: str) -> str:
    return (
        f'<div class="footer">'
        f"Questions? Contact us at <a href=\"mailto:{support_email}\">{support_email}</a>. "
        f"Generated {format_datetime(datetime.utcnow())} UTC."
        f"</div>\n"
    )


# ---------------------------------------------------------------------------
# EmailReceiptGenerator
# ---------------------------------------------------------------------------

class EmailReceiptGenerator:
    """
    Build HTML email receipt documents for customer-facing notifications.

    Parameters
    ----------
    company_name:
        Name displayed in email headers and footers.
    support_email:
        Support address shown in the email footer.
    output_dir:
        Directory where rendered HTML files are saved (for testing / archiving).
    """

    def __init__(
        self,
        company_name: str = "Acme Corp",
        support_email: str = "support@example.com",
        output_dir: str = "/tmp/email_receipts",
    ) -> None:
        self.company_name = company_name
        self.support_email = support_email
        self.output_dir = output_dir
        os.makedirs(output_dir, exist_ok=True)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def generate_order_receipt(
        self,
        transaction: Transaction,
        line_items: List[Dict[str, Any]],
        shipping_address: Optional[Dict[str, str]] = None,
        tax_rate: float = 0.0,
    ) -> ExportRecord:
        """
        Generate an HTML order confirmation receipt.

        The receipt lists each line item with its formatted unit price and
        subtotal, then shows tax and a grand total — all formatted with
        :func:`~reporting.formatters.format_currency`.  The output strings
        (e.g. ``"USD 49.99"``) are placed directly in HTML table cells for
        display; no parsing occurs.

        Parameters
        ----------
        transaction:
            The confirmed transaction.
        line_items:
            List of dicts with keys ``description``, ``quantity``, ``unit_price``.
        shipping_address:
            Optional dict with address fields for display.
        tax_rate:
            Tax percentage as a fraction (e.g. ``0.08`` for 8 %).

        Returns
        -------
        ExportRecord
        """
        currency = transaction.currency
        subtotal = Decimal(0)

        line_rows = []
        for item in line_items:
            qty = item.get("quantity", 1)
            unit_price = Decimal(str(item.get("unit_price", "0")))
            item_total = unit_price * qty
            subtotal += item_total
            line_rows.append(
                f"<tr>"
                f"<td>{truncate_string(item.get('description', ''), 60)}</td>"
                f"<td>{qty}</td>"
                f'<td class="amount">{format_currency(unit_price, currency)}</td>'
                f'<td class="amount">{format_currency(item_total, currency)}</td>'
                f"</tr>"
            )

        tax_amount = subtotal * Decimal(str(tax_rate))
        total = subtotal + tax_amount

        address_block = ""
        if shipping_address:
            addr_lines = "<br/>".join(
                f"{k}: {v}" for k, v in shipping_address.items()
            )
            address_block = f"<p><strong>Ship to:</strong><br/>{addr_lines}</p>"

        html = (
            _HTML_HEAD.format(title="Order Confirmation")
            + _html_header(self.company_name, "Order Confirmation")
            + '<div class="body">'
            + f"<p>Thank you for your order, <strong>{transaction.customer_id}</strong>!</p>"
            + f"<p>Order ID: <strong>{transaction.order_id}</strong> &nbsp; | &nbsp; "
            + f"Date: {format_date(transaction.timestamp)}</p>"
            + address_block
            + "<table><thead><tr>"
            + "<th>Item</th><th>Qty</th><th>Unit Price</th><th>Subtotal</th>"
            + "</tr></thead><tbody>"
            + "\n".join(line_rows)
            + "</tbody><tfoot>"
            + f'<tr class="total-row"><td colspan="3">Subtotal</td>'
            + f'<td class="amount">{format_currency(subtotal, currency)}</td></tr>'
        )
        if tax_rate:
            html += (
                f'<tr><td colspan="3">Tax ({format_percentage(tax_rate * 100)})</td>'
                f'<td class="amount">{format_currency(tax_amount, currency)}</td></tr>'
            )
        html += (
            f'<tr class="total-row"><td colspan="3"><strong>Total</strong></td>'
            f'<td class="amount"><strong>{format_currency(total, currency)}</strong></td></tr>'
            + "</tfoot></table>"
            + "</div>"
            + _html_footer(self.support_email)
            + _HTML_TAIL
        )

        file_path = self._write_file(f"order_receipt_{transaction.order_id}", html)
        logger.info("Order receipt written to %s", file_path)
        return ExportRecord.create(
            export_type="email_order_receipt",
            rows_exported=len(line_items),
            file_path=file_path,
            format=ReportFormat.PDF,
        )

    def generate_refund_receipt(
        self,
        original_transaction: Transaction,
        refund_transaction: Transaction,
        reason: str = "",
        partial: bool = False,
    ) -> ExportRecord:
        """
        Generate an HTML refund confirmation receipt.

        Displays the original charge and the refund amount side-by-side, both
        formatted with :func:`~reporting.formatters.format_currency`.  The
        ``"USD 1,234.56"`` format is shown in the email body for informational
        purposes only.

        Parameters
        ----------
        original_transaction:
            The transaction that was refunded.
        refund_transaction:
            The refund transaction itself.
        reason:
            Human-readable reason for the refund.
        partial:
            Whether this is a partial refund.

        Returns
        -------
        ExportRecord
        """
        currency = refund_transaction.currency
        refund_label = "Partial Refund" if partial else "Full Refund"

        html = (
            _HTML_HEAD.format(title="Refund Confirmation")
            + _html_header(self.company_name, f"{refund_label} Confirmation")
            + '<div class="body">'
            + f"<p>Dear <strong>{original_transaction.customer_id}</strong>,</p>"
            + f"<p>We have processed your {refund_label.lower()} as follows:</p>"
            + "<table><thead><tr><th>Description</th><th>Amount</th></tr></thead><tbody>"
            + f"<tr><td>Original charge (Order {original_transaction.order_id})</td>"
            + f'<td class="amount">{format_currency(original_transaction.amount, currency)}</td></tr>'
            + f"<tr><td><strong>{refund_label}</strong></td>"
            + f'<td class="amount highlight"><strong>{format_currency(refund_transaction.amount, currency)}</strong></td></tr>'
        )

        if partial:
            remaining = original_transaction.amount - refund_transaction.amount
            html += (
                f"<tr><td>Remaining balance</td>"
                f'<td class="amount">{format_currency(remaining, currency)}</td></tr>'
            )

        html += (
            "</tbody></table>"
            + (f"<p><strong>Reason:</strong> {reason}</p>" if reason else "")
            + f"<p>The refund of <strong>{format_currency(refund_transaction.amount, currency)}</strong> "
            + "will appear on your original payment method within 5–10 business days.</p>"
            + "</div>"
            + _html_footer(self.support_email)
            + _HTML_TAIL
        )

        file_path = self._write_file(
            f"refund_receipt_{refund_transaction.order_id}", html
        )
        logger.info("Refund receipt written to %s", file_path)
        return ExportRecord.create(
            export_type="email_refund_receipt",
            rows_exported=1,
            file_path=file_path,
            format=ReportFormat.PDF,
        )

    def generate_subscription_receipt(
        self,
        transaction: Transaction,
        plan_name: str,
        billing_period: str,
        next_billing_date: datetime,
        features: Optional[List[str]] = None,
    ) -> ExportRecord:
        """
        Generate an HTML subscription billing receipt.

        Shows the plan name, billing period, charged amount (formatted), and
        the next billing date.  As with other callers, formatted amounts are
        display-only and the new ``"USD X.XX"`` format presents no issues.

        Parameters
        ----------
        transaction:
            The subscription charge transaction.
        plan_name:
            Human-readable plan name, e.g. ``"Professional Monthly"``.
        billing_period:
            Text describing the period covered, e.g. ``"June 1 – June 30, 2024"``.
        next_billing_date:
            Date of the next automatic charge.
        features:
            Optional list of plan features to highlight.

        Returns
        -------
        ExportRecord
        """
        currency = transaction.currency
        feature_rows = ""
        if features:
            feature_rows = (
                "<ul>" + "".join(f"<li>{f}</li>" for f in features) + "</ul>"
            )

        html = (
            _HTML_HEAD.format(title="Subscription Receipt")
            + _html_header(self.company_name, "Subscription Renewal Receipt")
            + '<div class="body">'
            + f"<p>Dear <strong>{transaction.customer_id}</strong>,</p>"
            + f"<p>Your <strong>{plan_name}</strong> subscription has been renewed.</p>"
            + "<table><thead><tr><th>Detail</th><th>Value</th></tr></thead><tbody>"
            + f"<tr><td>Plan</td><td>{plan_name}</td></tr>"
            + f"<tr><td>Billing Period</td><td>{billing_period}</td></tr>"
            + f"<tr><td>Amount Charged</td>"
            + f'<td class="amount"><strong>{format_currency(transaction.amount, currency)}</strong></td></tr>'
            + f"<tr><td>Next Billing Date</td><td>{format_date(next_billing_date)}</td></tr>"
            + "</tbody></table>"
        )

        if feature_rows:
            html += f"<p><strong>Your plan includes:</strong></p>{feature_rows}"

        html += (
            f"<p>To manage your subscription visit your account settings or contact "
            f"<a href=\"mailto:{self.support_email}\">{self.support_email}</a>.</p>"
            + "</div>"
            + _html_footer(self.support_email)
            + _HTML_TAIL
        )

        file_path = self._write_file(
            f"subscription_receipt_{transaction.order_id}", html
        )
        logger.info("Subscription receipt written to %s", file_path)
        return ExportRecord.create(
            export_type="email_subscription_receipt",
            rows_exported=1,
            file_path=file_path,
            format=ReportFormat.PDF,
        )

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _write_file(self, name: str, content: str) -> str:
        timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
        file_path = os.path.join(self.output_dir, f"{name}_{timestamp}.html")
        with open(file_path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return file_path
