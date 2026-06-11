"""
Tests for the spending limits service.

Uses lightweight in-memory stores (dicts of lists) rather than a real
database, so no external dependencies are required.

Boundary cases that are NOT tested here (intentionally omitted):
- amount == remaining allowance exactly
- amount == Decimal('0')
- negative amounts
- amount == per_txn_limit exactly
- daily rollover at midnight
- account with zero transaction history (fresh account)
- None / missing amount
- weekly window crossing a month boundary
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from limits.models import (
    AccountTier,
    LimitCheckResult,
    LimitWindowType,
    TIER_LIMITS,
    Transaction,
)
from limits.service import LimitCalculator, SpendingLimitService


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _make_stores(
    account_id: str,
    tier: AccountTier,
    existing_transactions: list[Transaction] | None = None,
) -> tuple[dict, dict]:
    """Return (transaction_store, account_store) pre-populated for one account."""
    transaction_store = {account_id: existing_transactions or []}
    account_store = {account_id: {"tier": tier}}
    return transaction_store, account_store


def _txn(
    account_id: str,
    amount: Decimal,
    days_ago: int = 0,
    hour: int = 12,
) -> Transaction:
    """Create a completed transaction for today minus *days_ago* days."""
    today = date.today()
    ts = datetime(
        today.year,
        today.month,
        today.day,
        hour,
        0,
        0,
        tzinfo=timezone.utc,
    ) - timedelta(days=days_ago)
    return Transaction.new(
        account_id=account_id,
        amount=amount,
        currency="USD",
        status="completed",
        category="test",
        timestamp=ts,
    )


def _make_service(
    account_id: str,
    tier: AccountTier,
    existing_transactions: list[Transaction] | None = None,
) -> SpendingLimitService:
    ts, accs = _make_stores(account_id, tier, existing_transactions)
    return SpendingLimitService(transaction_store=ts, account_store=accs)


# ---------------------------------------------------------------------------
# Daily limit tests — BASIC tier (daily=$500)
# ---------------------------------------------------------------------------


class TestBasicDailyLimits:
    """BASIC tier daily limit enforcement ($500/day)."""

    def test_basic_daily_well_under(self):
        """BASIC account: used $200 today, requesting $100 — should be allowed."""
        account_id = "acct-basic-001"
        existing = [_txn(account_id, Decimal("200"))]
        service = _make_service(account_id, AccountTier.BASIC, existing)

        result = service.check_limit(account_id, Decimal("100"))

        assert result.allowed is True, f"Expected allowed but got: {result.message}"
        assert result.current_usage == Decimal("200")
        assert result.remaining == Decimal("300")

    def test_basic_daily_clearly_over(self):
        """BASIC account: used $450 today, requesting $100 — $550 > $500 limit."""
        account_id = "acct-basic-002"
        existing = [_txn(account_id, Decimal("450"))]
        service = _make_service(account_id, AccountTier.BASIC, existing)

        result = service.check_limit(account_id, Decimal("100"))

        assert result.allowed is False
        assert result.limit_type == LimitWindowType.DAILY.value
        assert result.limit_value == Decimal("500")


# ---------------------------------------------------------------------------
# Daily limit tests — STANDARD tier (daily=$2000)
# ---------------------------------------------------------------------------


class TestStandardDailyLimits:
    """STANDARD tier daily limit enforcement ($2000/day)."""

    def test_standard_daily_well_under(self):
        """STANDARD account: used $500, requesting $200 — well under $2000 limit."""
        account_id = "acct-std-001"
        existing = [_txn(account_id, Decimal("500"))]
        service = _make_service(account_id, AccountTier.STANDARD, existing)

        result = service.check_limit(account_id, Decimal("200"))

        assert result.allowed is True, f"Expected allowed but got: {result.message}"

    def test_standard_daily_clearly_over(self):
        """STANDARD account: used $1900, requesting $200 — $2100 > $2000 limit."""
        account_id = "acct-std-002"
        existing = [_txn(account_id, Decimal("1900"))]
        service = _make_service(account_id, AccountTier.STANDARD, existing)

        result = service.check_limit(account_id, Decimal("200"))

        assert result.allowed is False
        assert result.limit_type == LimitWindowType.DAILY.value
        assert result.limit_value == Decimal("2000")


# ---------------------------------------------------------------------------
# Per-transaction limit tests
# ---------------------------------------------------------------------------


class TestPerTransactionLimits:
    """Per-transaction limit enforcement."""

    def test_per_transaction_too_large(self):
        """BASIC single transaction of $300 — exceeds per_txn limit of $250."""
        account_id = "acct-basic-ptxn-001"
        service = _make_service(account_id, AccountTier.BASIC)

        result = service.check_limit(account_id, Decimal("300"))

        assert result.allowed is False
        assert result.limit_type == LimitWindowType.PER_TRANSACTION.value
        assert result.limit_value == Decimal("250")

    def test_per_transaction_ok(self):
        """BASIC single transaction of $200 — within per_txn limit of $250."""
        account_id = "acct-basic-ptxn-002"
        service = _make_service(account_id, AccountTier.BASIC)

        result = service.check_limit(account_id, Decimal("200"))

        assert result.allowed is True, f"Expected allowed but got: {result.message}"


# ---------------------------------------------------------------------------
# Weekly limit tests — BASIC tier (weekly=$2000)
# ---------------------------------------------------------------------------


class TestWeeklyLimits:
    """Weekly spending limit enforcement."""

    def test_weekly_well_under(self):
        """BASIC account: used $500 this week, requesting $200 — well under $2000."""
        account_id = "acct-basic-wk-001"
        # Spread over the past 6 days to stay in the rolling window
        existing = [
            _txn(account_id, Decimal("100"), days_ago=0),
            _txn(account_id, Decimal("100"), days_ago=1),
            _txn(account_id, Decimal("100"), days_ago=2),
            _txn(account_id, Decimal("100"), days_ago=3),
            _txn(account_id, Decimal("100"), days_ago=4),
        ]
        service = _make_service(account_id, AccountTier.BASIC, existing)

        weekly_usage = service.get_weekly_usage(account_id)
        assert weekly_usage == Decimal("500")

        result = service.check_limit(account_id, Decimal("200"))
        assert result.allowed is True, f"Expected allowed but got: {result.message}"

    def test_weekly_over(self):
        """BASIC account: used $1900 this week, requesting $200 — $2100 > $2000."""
        account_id = "acct-basic-wk-002"
        # Single large transaction within the rolling 7-day window
        existing = [_txn(account_id, Decimal("1900"), days_ago=2)]
        service = _make_service(account_id, AccountTier.BASIC, existing)

        result = service.check_limit(account_id, Decimal("200"))

        assert result.allowed is False
        assert result.limit_type == LimitWindowType.WEEKLY.value
        assert result.limit_value == Decimal("2000")


# ---------------------------------------------------------------------------
# Monthly limit tests — BASIC tier (monthly=$5000)
# ---------------------------------------------------------------------------


class TestMonthlyLimits:
    """Monthly spending limit enforcement."""

    def test_monthly_under(self):
        """STANDARD account: used $3000 this month, requesting $200 — under $20000."""
        account_id = "acct-std-mo-001"
        existing = [_txn(account_id, Decimal("3000"), days_ago=5)]
        service = _make_service(account_id, AccountTier.STANDARD, existing)

        result = service.check_limit(account_id, Decimal("200"))

        # Check monthly usage reported correctly
        monthly_usage = service.get_monthly_usage(account_id)
        assert monthly_usage == Decimal("3000")
        assert result.allowed is True, f"Expected allowed but got: {result.message}"

    def test_monthly_over(self):
        """STANDARD account: $19900 spent early in month (>7 days ago), requesting $200 — monthly total $20100 > $20000."""
        account_id = "acct-std-mo-002"
        # Place the transaction 10 days ago so it is outside the rolling 7-day weekly
        # window but still inside the current calendar month.
        # STANDARD: per_txn=$1000, daily=$2000, weekly=$8000, monthly=$20000
        # Days-ago=10 keeps it in the same calendar month as long as today >= 10th.
        today = date.today()
        days_to_use = min(10, today.day - 1) if today.day > 1 else 0
        if days_to_use < 8:
            # Can't reliably place outside weekly window; skip gracefully
            pytest.skip("Not enough days elapsed in current month to place transaction outside weekly window")
        existing = [_txn(account_id, Decimal("19900"), days_ago=days_to_use)]
        service = _make_service(account_id, AccountTier.STANDARD, existing)

        result = service.check_limit(account_id, Decimal("200"))

        assert result.allowed is False
        assert result.limit_type == LimitWindowType.MONTHLY.value
        assert result.limit_value == Decimal("20000")


# ---------------------------------------------------------------------------
# Higher-tier tests
# ---------------------------------------------------------------------------


class TestHigherTierLimits:
    """Tests for PREMIUM and BUSINESS tier accounts."""

    def test_premium_tier_high_limit(self):
        """PREMIUM account: used $8000 daily, requesting $1000 — under $10000 limit."""
        account_id = "acct-prem-001"
        existing = [_txn(account_id, Decimal("8000"))]
        service = _make_service(account_id, AccountTier.PREMIUM, existing)

        result = service.check_limit(account_id, Decimal("1000"))

        assert result.allowed is True, f"Expected allowed but got: {result.message}"
        daily_usage = service.get_daily_usage(account_id)
        assert daily_usage == Decimal("8000")

    def test_business_large_transaction(self):
        """BUSINESS account: single txn of $20000 — within per_txn limit of $25000."""
        account_id = "acct-biz-001"
        service = _make_service(account_id, AccountTier.BUSINESS)

        result = service.check_limit(account_id, Decimal("20000"))

        assert result.allowed is True, f"Expected allowed but got: {result.message}"


# ---------------------------------------------------------------------------
# LimitCalculator unit tests
# ---------------------------------------------------------------------------


class TestLimitCalculator:
    """Unit tests for LimitCalculator static methods."""

    def test_sum_transactions_in_window_basic(self):
        """Only completed transactions within the window should be summed."""
        account_id = "calc-001"
        now = datetime.now(tz=timezone.utc)
        start = now - timedelta(hours=2)
        end = now

        txns = [
            Transaction.new(account_id, Decimal("100"), timestamp=now - timedelta(hours=1)),
            Transaction.new(account_id, Decimal("200"), timestamp=now - timedelta(hours=3)),  # outside
            Transaction(
                id="x",
                account_id=account_id,
                amount=Decimal("50"),
                currency="USD",
                timestamp=now - timedelta(minutes=30),
                status="pending",  # not completed
                category="test",
            ),
        ]

        total = LimitCalculator.sum_transactions_in_window(txns, start, end)
        assert total == Decimal("100")

    def test_calculate_remaining_normal(self):
        remaining = LimitCalculator.calculate_remaining(Decimal("500"), Decimal("200"))
        assert remaining == Decimal("300")

    def test_calculate_remaining_zero_floor(self):
        """Remaining should not go below zero."""
        remaining = LimitCalculator.calculate_remaining(Decimal("500"), Decimal("600"))
        assert remaining == Decimal("0")

    def test_is_within_limit_true(self):
        assert LimitCalculator.is_within_limit(Decimal("100"), Decimal("200"), Decimal("500")) is True

    def test_is_within_limit_false(self):
        assert LimitCalculator.is_within_limit(Decimal("100"), Decimal("450"), Decimal("500")) is False

    def test_project_usage_end_of_period(self):
        """After 10 days at $100/day, project for 30 days → $300."""
        projected = LimitCalculator.project_usage_end_of_period(
            current_usage=Decimal("1000"),
            days_elapsed=10,
            total_days=30,
        )
        assert projected == Decimal("3000")


# ---------------------------------------------------------------------------
# can_transact wrapper tests
# ---------------------------------------------------------------------------


class TestCanTransact:
    """Tests for the can_transact boolean wrapper."""

    def test_can_transact_allowed_returns_true_empty_message(self):
        """Allowed transaction returns (True, '') from can_transact."""
        account_id = "acct-ct-001"
        service = _make_service(account_id, AccountTier.STANDARD)

        allowed, msg = service.can_transact(account_id, Decimal("500"))

        assert allowed is True
        assert msg == ""

    def test_can_transact_denied_returns_false_with_message(self):
        """Denied transaction returns (False, non-empty message) from can_transact."""
        account_id = "acct-ct-002"
        existing = [_txn(account_id, Decimal("490"))]
        service = _make_service(account_id, AccountTier.BASIC, existing)

        allowed, msg = service.can_transact(account_id, Decimal("200"))

        assert allowed is False
        assert len(msg) > 0


# ---------------------------------------------------------------------------
# get_usage_summary tests
# ---------------------------------------------------------------------------


class TestGetUsageSummary:
    """Tests for get_usage_summary."""

    def test_usage_summary_structure(self):
        """Summary dict should contain daily/weekly/monthly/per_transaction keys."""
        account_id = "acct-sum-001"
        existing = [_txn(account_id, Decimal("300"))]
        service = _make_service(account_id, AccountTier.STANDARD, existing)

        summary = service.get_usage_summary(account_id)

        assert "daily" in summary
        assert "weekly" in summary
        assert "monthly" in summary
        assert "per_transaction" in summary
        assert summary["tier"] == AccountTier.STANDARD.value

    def test_usage_summary_daily_values(self):
        """Daily used and remaining should match expected values."""
        account_id = "acct-sum-002"
        existing = [_txn(account_id, Decimal("600"))]
        service = _make_service(account_id, AccountTier.STANDARD, existing)

        summary = service.get_usage_summary(account_id)

        assert summary["daily"]["used"] == Decimal("600")
        assert summary["daily"]["limit"] == Decimal("2000")
        assert summary["daily"]["remaining"] == Decimal("1400")


# ---------------------------------------------------------------------------
# Override tests
# ---------------------------------------------------------------------------


class TestLimitOverrides:
    """Tests for apply_limit_override and list_limit_overrides."""

    def test_override_increases_limit(self):
        """An active override should allow a transaction that would otherwise fail."""
        account_id = "acct-ovr-001"
        existing = [_txn(account_id, Decimal("450"))]
        service = _make_service(account_id, AccountTier.BASIC, existing)

        # Without override, $100 more would be denied (total $550 > $500)
        before = service.check_limit(account_id, Decimal("100"))
        assert before.allowed is False

        # Apply a daily limit override of $600
        expires = datetime.now(tz=timezone.utc) + timedelta(hours=2)
        override_id = service.apply_limit_override(
            account_id=account_id,
            limit_type="daily",
            new_value=Decimal("600"),
            expires_at=expires,
            approved_by="admin@example.com",
        )

        assert override_id is not None
        assert len(override_id) > 0

        after = service.check_limit(account_id, Decimal("100"))
        assert after.allowed is True

    def test_list_overrides_returns_records(self):
        """list_limit_overrides should return the recorded override."""
        account_id = "acct-ovr-002"
        service = _make_service(account_id, AccountTier.BASIC)

        expires = datetime.now(tz=timezone.utc) + timedelta(hours=1)
        override_id = service.apply_limit_override(
            account_id=account_id,
            limit_type="weekly",
            new_value=Decimal("3000"),
            expires_at=expires,
            approved_by="compliance@example.com",
        )

        overrides = service.list_limit_overrides(account_id)

        assert len(overrides) == 1
        assert overrides[0]["override_id"] == override_id
        assert overrides[0]["limit_type"] == "weekly"
        assert overrides[0]["is_active"] is True


# ---------------------------------------------------------------------------
# Tier update tests
# ---------------------------------------------------------------------------


class TestUpdateAccountTier:
    """Tests for update_account_tier."""

    def test_upgrade_tier(self):
        """Upgrading tier should immediately affect limit checks."""
        account_id = "acct-tier-001"
        # BASIC: used $450, requesting $100 → denied
        existing = [_txn(account_id, Decimal("450"))]
        service = _make_service(account_id, AccountTier.BASIC, existing)

        denied = service.check_limit(account_id, Decimal("100"))
        assert denied.allowed is False

        # Upgrade to STANDARD
        success = service.update_account_tier(account_id, AccountTier.STANDARD, date.today())
        assert success is True

        allowed = service.check_limit(account_id, Decimal("100"))
        assert allowed.allowed is True

    def test_update_nonexistent_account_returns_false(self):
        """update_account_tier on missing account returns False."""
        service = SpendingLimitService(transaction_store={}, account_store={})
        result = service.update_account_tier("ghost-account", AccountTier.PREMIUM, date.today())
        assert result is False


# ---------------------------------------------------------------------------
# Tier config sanity checks
# ---------------------------------------------------------------------------


class TestTierLimitsConfig:
    """Sanity-check the TIER_LIMITS constant."""

    @pytest.mark.parametrize(
        "tier,daily,weekly,monthly,per_txn",
        [
            (AccountTier.BASIC, 500, 2000, 5000, 250),
            (AccountTier.STANDARD, 2000, 8000, 20000, 1000),
            (AccountTier.PREMIUM, 10000, 40000, 100000, 5000),
            (AccountTier.BUSINESS, 50000, 200000, 500000, 25000),
        ],
    )
    def test_tier_limits_values(self, tier, daily, weekly, monthly, per_txn):
        config = TIER_LIMITS[tier]
        assert config.daily_limit == Decimal(str(daily))
        assert config.weekly_limit == Decimal(str(weekly))
        assert config.monthly_limit == Decimal(str(monthly))
        assert config.per_txn_limit == Decimal(str(per_txn))
