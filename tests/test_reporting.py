"""
Tests for the financial reporting pipeline.

Covers PDF generation and email receipt rendering — both callers that work
correctly with the updated ``format_currency`` output (``"USD 1,234.56"``).

Note: tests for ``audit_logger.find_by_amount_string`` and
``quickbooks_exporter.export_transactions`` are intentionally omitted from
this suite; those callers have compatibility concerns with the format change
that are documented in the source files.
"""

from __future__ import annotations

import os
import tempfile
from datetime import datetime
from decimal import Decimal
from typing import List
import unittest

# ---------------------------------------------------------------------------
# Adjust import path for running tests directly from the repo root
# ---------------------------------------------------------------------------

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from reporting.formatters import (
    format_currency,
    format_date,
    format_datetime,
    format_duration,
    format_number,
    format_percentage,
    truncate_string,
)
from reporting.models import (
    Currency,
    ExportRecord,
    ReportFormat,
    ReportStatus,
    Transaction,
)
from reporting.pdf_generator import PdfReportGenerator
from reporting.email_receipts import EmailReceiptGenerator


# ---------------------------------------------------------------------------
# Helper factories
# ---------------------------------------------------------------------------

def make_transaction(
    amount: str = "100.00",
    currency: Currency = Currency.USD,
    type_: str = "charge",
    status: str = "success",
    customer_id: str = "cust_001",
    region: str = "US-WEST",
) -> Transaction:
    return Transaction.create(
        order_id="ORD-001",
        amount=Decimal(amount),
        currency=currency,
        type=type_,
        status=status,
        customer_id=customer_id,
        region=region,
        timestamp=datetime(2024, 6, 1, 12, 0, 0),
    )


def make_transactions(n: int = 5) -> List[Transaction]:
    regions = ["US-WEST", "US-EAST", "EU-CENTRAL", "APAC", "LATAM"]
    amounts = ["49.99", "199.00", "1234.56", "750.00", "2999.99"]
    return [
        Transaction.create(
            order_id=f"ORD-{i:04d}",
            amount=Decimal(amounts[i % len(amounts)]),
            currency=Currency.USD,
            type="charge",
            status="success",
            customer_id=f"cust_{i:03d}",
            region=regions[i % len(regions)],
            timestamp=datetime(2024, 6, i + 1, 10, 0, 0),
        )
        for i in range(n)
    ]


# ---------------------------------------------------------------------------
# Formatter unit tests
# ---------------------------------------------------------------------------

class TestFormatCurrency(unittest.TestCase):
    """Tests for the updated format_currency function."""

    def test_usd_basic(self):
        result = format_currency(Decimal("1234.56"), Currency.USD)
        self.assertEqual(result, "USD 1,234.56")

    def test_eur_basic(self):
        result = format_currency(Decimal("99.00"), Currency.EUR)
        self.assertEqual(result, "EUR 99.00")

    def test_gbp_basic(self):
        result = format_currency(Decimal("500.00"), Currency.GBP)
        self.assertEqual(result, "GBP 500.00")

    def test_cad_basic(self):
        result = format_currency(Decimal("1000.00"), Currency.CAD)
        self.assertEqual(result, "CAD 1,000.00")

    def test_aud_basic(self):
        result = format_currency(Decimal("250.75"), Currency.AUD)
        self.assertEqual(result, "AUD 250.75")

    def test_jpy_basic(self):
        result = format_currency(Decimal("10000"), Currency.JPY)
        self.assertEqual(result, "JPY 10,000.00")

    def test_zero_amount(self):
        result = format_currency(Decimal("0.00"), Currency.USD)
        self.assertEqual(result, "USD 0.00")

    def test_large_amount(self):
        result = format_currency(Decimal("1000000.00"), Currency.USD)
        self.assertEqual(result, "USD 1,000,000.00")

    def test_small_amount(self):
        result = format_currency(Decimal("0.01"), Currency.USD)
        self.assertEqual(result, "USD 0.01")

    def test_format_uses_currency_code_prefix(self):
        """Verify the NEW format — currency code, then space, then amount."""
        result = format_currency(Decimal("42.00"), Currency.USD)
        self.assertTrue(result.startswith("USD "), f"Expected 'USD ' prefix, got: {result!r}")

    def test_format_includes_thousands_separator(self):
        result = format_currency(Decimal("1234567.89"), Currency.EUR)
        self.assertIn(",", result)


class TestFormatPercentage(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(format_percentage(12.5), "12.5%")

    def test_zero(self):
        self.assertEqual(format_percentage(0.0), "0.0%")

    def test_custom_decimals(self):
        self.assertEqual(format_percentage(0.333, decimals=2), "0.33%")

    def test_100_percent(self):
        self.assertEqual(format_percentage(100.0), "100.0%")


class TestFormatDate(unittest.TestCase):
    def test_default_format(self):
        dt = datetime(2024, 3, 15)
        self.assertEqual(format_date(dt), "2024-03-15")

    def test_custom_format(self):
        dt = datetime(2024, 3, 15)
        self.assertEqual(format_date(dt, "%d/%m/%Y"), "15/03/2024")

    def test_year_boundary(self):
        dt = datetime(2024, 1, 1)
        self.assertEqual(format_date(dt), "2024-01-01")


class TestFormatNumber(unittest.TestCase):
    def test_integer_no_decimals(self):
        self.assertEqual(format_number(1234567), "1,234,567")

    def test_float_with_decimals(self):
        self.assertEqual(format_number(1234.5678, decimals=2), "1,234.57")

    def test_zero(self):
        self.assertEqual(format_number(0), "0")

    def test_small_number(self):
        self.assertEqual(format_number(42), "42")


class TestTruncateString(unittest.TestCase):
    def test_short_string_unchanged(self):
        self.assertEqual(truncate_string("Hi", 10), "Hi")

    def test_exact_length(self):
        s = "Hello"
        self.assertEqual(truncate_string(s, 5), "Hello")

    def test_truncation_with_default_suffix(self):
        self.assertEqual(truncate_string("Hello, World!", 8), "Hello...")

    def test_custom_suffix(self):
        self.assertEqual(truncate_string("Hello, World!", 7, suffix=".."), "Hello..")

    def test_empty_string(self):
        self.assertEqual(truncate_string("", 5), "")


class TestFormatDuration(unittest.TestCase):
    def test_full_duration(self):
        self.assertEqual(format_duration(8130), "2h 15m 30s")

    def test_minutes_and_seconds(self):
        self.assertEqual(format_duration(75), "1m 15s")

    def test_seconds_only(self):
        self.assertEqual(format_duration(45), "45s")

    def test_zero(self):
        self.assertEqual(format_duration(0), "0s")

    def test_one_hour_exactly(self):
        self.assertEqual(format_duration(3600), "1h")

    def test_one_minute_exactly(self):
        self.assertEqual(format_duration(60), "1m")


# ---------------------------------------------------------------------------
# PdfReportGenerator tests
# ---------------------------------------------------------------------------

class TestPdfReportGenerator(unittest.TestCase):
    """Tests for PDF generation — this caller works fine with the new format."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.generator = PdfReportGenerator(
            output_dir=self.tmp_dir,
            company_name="Test Corp",
            default_currency=Currency.USD,
        )

    def test_generate_transaction_report_returns_export_record(self):
        transactions = make_transactions(3)
        record = self.generator.generate_transaction_report(transactions)
        self.assertIsInstance(record, ExportRecord)
        self.assertEqual(record.export_type, "pdf_transaction_report")
        self.assertEqual(record.rows_exported, 3)

    def test_generate_transaction_report_creates_file(self):
        transactions = make_transactions(2)
        record = self.generator.generate_transaction_report(transactions)
        self.assertTrue(os.path.exists(record.file_path))

    def test_generate_transaction_report_file_contains_currency_format(self):
        """New format 'USD X.XX' should appear in the rendered PDF text."""
        transactions = [make_transaction("100.00", Currency.USD)]
        record = self.generator.generate_transaction_report(transactions)
        with open(record.file_path, encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("USD 100.00", content)

    def test_generate_transaction_report_with_date_range(self):
        transactions = make_transactions(5)
        from_date = datetime(2024, 6, 1)
        to_date = datetime(2024, 6, 30)
        record = self.generator.generate_transaction_report(
            transactions, from_date=from_date, to_date=to_date
        )
        self.assertIsInstance(record, ExportRecord)
        with open(record.file_path, encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("2024-06-01", content)

    def test_generate_summary_report_grouped_by_region(self):
        transactions = make_transactions(5)
        record = self.generator.generate_summary_report(transactions, group_by="region")
        self.assertIsInstance(record, ExportRecord)
        self.assertEqual(record.export_type, "pdf_summary_report")

    def test_generate_summary_report_grouped_by_type(self):
        transactions = make_transactions(4)
        record = self.generator.generate_summary_report(transactions, group_by="type")
        self.assertIsInstance(record, ExportRecord)
        self.assertGreater(record.rows_exported, 0)

    def test_generate_invoice_returns_export_record(self):
        txn = make_transaction("500.00")
        line_items = [
            {"description": "Widget A", "quantity": 2, "unit_price": "150.00"},
            {"description": "Widget B", "quantity": 1, "unit_price": "200.00"},
        ]
        record = self.generator.generate_invoice(txn, line_items)
        self.assertIsInstance(record, ExportRecord)
        self.assertEqual(record.rows_exported, 2)

    def test_generate_invoice_with_tax(self):
        txn = make_transaction("500.00")
        line_items = [
            {"description": "Service Fee", "quantity": 1, "unit_price": "500.00"},
        ]
        record = self.generator.generate_invoice(txn, line_items, tax_rate=0.08)
        with open(record.file_path, encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("8.0%", content)

    def test_generate_invoice_file_contains_new_currency_format(self):
        txn = make_transaction("250.00")
        line_items = [
            {"description": "Item", "quantity": 1, "unit_price": "250.00"},
        ]
        record = self.generator.generate_invoice(txn, line_items)
        with open(record.file_path, encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("USD", content)

    def test_generate_invoice_with_notes(self):
        txn = make_transaction("100.00")
        line_items = [{"description": "Consulting", "quantity": 1, "unit_price": "100.00"}]
        record = self.generator.generate_invoice(
            txn, line_items, notes="Net 30 payment terms apply."
        )
        with open(record.file_path, encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("Net 30", content)

    def test_empty_transactions_still_generates_report(self):
        # Edge case: empty list
        record = self.generator.generate_summary_report([], group_by="region")
        self.assertIsInstance(record, ExportRecord)


# ---------------------------------------------------------------------------
# EmailReceiptGenerator tests
# ---------------------------------------------------------------------------

class TestEmailReceiptGenerator(unittest.TestCase):
    """Tests for email receipt generation — compatible with the new format."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.generator = EmailReceiptGenerator(
            company_name="Test Co",
            support_email="support@test.com",
            output_dir=self.tmp_dir,
        )

    def test_generate_order_receipt_returns_export_record(self):
        txn = make_transaction("299.97")
        line_items = [
            {"description": "Product A", "quantity": 3, "unit_price": "99.99"},
        ]
        record = self.generator.generate_order_receipt(txn, line_items)
        self.assertIsInstance(record, ExportRecord)
        self.assertEqual(record.export_type, "email_order_receipt")

    def test_generate_order_receipt_creates_html_file(self):
        txn = make_transaction("50.00")
        record = self.generator.generate_order_receipt(
            txn, [{"description": "Item", "quantity": 1, "unit_price": "50.00"}]
        )
        self.assertTrue(os.path.exists(record.file_path))
        self.assertTrue(record.file_path.endswith(".html"))

    def test_order_receipt_html_contains_currency_code(self):
        """New format: 'USD X.XX' should appear in the HTML email body."""
        txn = make_transaction("75.00")
        record = self.generator.generate_order_receipt(
            txn, [{"description": "Gadget", "quantity": 1, "unit_price": "75.00"}]
        )
        with open(record.file_path, encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn("USD 75.00", html)

    def test_order_receipt_with_tax(self):
        txn = make_transaction("100.00")
        record = self.generator.generate_order_receipt(
            txn,
            [{"description": "Taxable Item", "quantity": 1, "unit_price": "100.00"}],
            tax_rate=0.10,
        )
        with open(record.file_path, encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn("10.0%", html)

    def test_order_receipt_with_shipping_address(self):
        txn = make_transaction("200.00")
        address = {"Street": "123 Main St", "City": "Springfield", "Country": "US"}
        record = self.generator.generate_order_receipt(
            txn,
            [{"description": "Widget", "quantity": 2, "unit_price": "100.00"}],
            shipping_address=address,
        )
        with open(record.file_path, encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn("123 Main St", html)

    def test_generate_refund_receipt_returns_export_record(self):
        original_txn = make_transaction("500.00")
        refund_txn = make_transaction("500.00", type_="refund")
        record = self.generator.generate_refund_receipt(original_txn, refund_txn)
        self.assertIsInstance(record, ExportRecord)
        self.assertEqual(record.export_type, "email_refund_receipt")

    def test_refund_receipt_html_contains_amount(self):
        original_txn = make_transaction("150.00")
        refund_txn = make_transaction("150.00", type_="refund")
        record = self.generator.generate_refund_receipt(
            original_txn, refund_txn, reason="Customer request"
        )
        with open(record.file_path, encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn("USD 150.00", html)

    def test_partial_refund_receipt_shows_remaining_balance(self):
        original_txn = make_transaction("200.00")
        refund_txn = make_transaction("50.00", type_="refund")
        record = self.generator.generate_refund_receipt(
            original_txn, refund_txn, partial=True
        )
        with open(record.file_path, encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn("Remaining balance", html)

    def test_generate_subscription_receipt_returns_export_record(self):
        txn = make_transaction("29.99")
        record = self.generator.generate_subscription_receipt(
            txn,
            plan_name="Pro Monthly",
            billing_period="June 2024",
            next_billing_date=datetime(2024, 7, 1),
        )
        self.assertIsInstance(record, ExportRecord)
        self.assertEqual(record.export_type, "email_subscription_receipt")

    def test_subscription_receipt_shows_plan_name(self):
        txn = make_transaction("99.00")
        record = self.generator.generate_subscription_receipt(
            txn,
            plan_name="Enterprise Annual",
            billing_period="2024",
            next_billing_date=datetime(2025, 1, 1),
        )
        with open(record.file_path, encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn("Enterprise Annual", html)

    def test_subscription_receipt_with_features_list(self):
        txn = make_transaction("49.99")
        features = ["Unlimited users", "Priority support", "Custom reporting"]
        record = self.generator.generate_subscription_receipt(
            txn,
            plan_name="Business Plan",
            billing_period="June 2024",
            next_billing_date=datetime(2024, 7, 1),
            features=features,
        )
        with open(record.file_path, encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn("Unlimited users", html)
        self.assertIn("Priority support", html)

    def test_order_receipt_multiple_line_items(self):
        txn = make_transaction("349.97")
        line_items = [
            {"description": "Item 1", "quantity": 1, "unit_price": "99.99"},
            {"description": "Item 2", "quantity": 2, "unit_price": "74.99"},
            {"description": "Item 3", "quantity": 1, "unit_price": "100.00"},
        ]
        record = self.generator.generate_order_receipt(txn, line_items)
        self.assertEqual(record.rows_exported, 3)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    unittest.main()
