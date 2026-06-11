"""
Spending limit service.

Provides limit checking, usage tracking, override management, and
account tier management for the spending limits system.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from .models import (
    AccountNotFoundException,
    AccountTier,
    LimitCheckResult,
    LimitConfig,
    LimitExceededException,
    LimitWindowType,
    TIER_LIMITS,
    Transaction,
)


# ---------------------------------------------------------------------------
# Helper — normalise a date to a UTC datetime at start-of-day
# ---------------------------------------------------------------------------


def _start_of_day(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=timezone.utc)


def _end_of_day(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, 23, 59, 59, 999999, tzinfo=timezone.utc)


def _make_aware(dt: datetime) -> datetime:
    """Attach UTC timezone info if naive."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


# ---------------------------------------------------------------------------
# LimitCalculator
# ---------------------------------------------------------------------------


class LimitCalculator:
    """Pure-function helpers for computing spending window totals."""

    @staticmethod
    def sum_transactions_in_window(
        transactions: List[Transaction],
        start: datetime,
        end: datetime,
    ) -> Decimal:
        """
        Sum the amounts of all completed transactions whose timestamps
        fall within [start, end] (inclusive).
        """
        start = _make_aware(start)
        end = _make_aware(end)
        total = Decimal("0")
        for txn in transactions:
            ts = _make_aware(txn.timestamp)
            if start <= ts <= end and txn.status == "completed":
                total += txn.amount
        return total

    @staticmethod
    def get_rolling_window(
        reference_dt: datetime,
        window_type: LimitWindowType,
    ) -> Tuple[datetime, datetime]:
        """
        Return (start, end) datetime pair for the given window type,
        anchored at reference_dt.
        """
        reference_dt = _make_aware(reference_dt)
        ref_date = reference_dt.date()

        if window_type == LimitWindowType.DAILY:
            start = _start_of_day(ref_date)
            end = _end_of_day(ref_date)

        elif window_type == LimitWindowType.WEEKLY:
            # Rolling 7-day window ending at end-of reference_date
            end = _end_of_day(ref_date)
            start = _start_of_day(ref_date - timedelta(days=6))

        elif window_type == LimitWindowType.MONTHLY:
            # Calendar month of reference_dt
            start = _start_of_day(ref_date.replace(day=1))
            # Last day of the month
            if ref_date.month == 12:
                last_day = ref_date.replace(day=31)
            else:
                last_day = ref_date.replace(month=ref_date.month + 1, day=1) - timedelta(days=1)
            end = _end_of_day(last_day)

        else:
            # PER_TRANSACTION — window is the whole epoch (not really used)
            start = datetime(1970, 1, 1, tzinfo=timezone.utc)
            end = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc)

        return start, end

    @staticmethod
    def calculate_remaining(limit: Decimal, used: Decimal) -> Decimal:
        """Return how much of the limit is still available (floor at 0)."""
        remaining = limit - used
        return remaining if remaining > Decimal("0") else Decimal("0")

    @staticmethod
    def is_within_limit(amount: Decimal, used: Decimal, limit: Decimal) -> bool:
        """Return True if used + amount does not exceed limit."""
        return (used + amount) <= limit

    @staticmethod
    def project_usage_end_of_period(
        current_usage: Decimal,
        days_elapsed: int,
        total_days: int,
    ) -> Decimal:
        """
        Linear extrapolation of spending to end of period.
        Returns projected total usage assuming constant daily rate.
        """
        if days_elapsed <= 0:
            return current_usage
        daily_rate = current_usage / Decimal(str(days_elapsed))
        return daily_rate * Decimal(str(total_days))


# ---------------------------------------------------------------------------
# SpendingLimitService
# ---------------------------------------------------------------------------


class SpendingLimitService:
    """
    Core service for enforcing per-account spending limits.

    Parameters
    ----------
    transaction_store:
        A mapping-like object where ``transaction_store[account_id]``
        returns a list of :class:`Transaction` objects for that account.
    account_store:
        A mapping-like object where ``account_store[account_id]``
        returns a dict with at least ``{"tier": AccountTier, ...}``.
    config:
        Optional extra configuration dict (reserved for future use).
    """

    def __init__(
        self,
        transaction_store: Any,
        account_store: Any,
        config: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._transactions: Any = transaction_store
        self._accounts: Any = account_store
        self._config: Dict[str, Any] = config or {}
        self._overrides: Dict[str, List[Dict[str, Any]]] = {}
        self._calculator = LimitCalculator()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_account(self, account_id: str) -> Dict[str, Any]:
        try:
            account = self._accounts[account_id]
        except (KeyError, TypeError):
            raise AccountNotFoundException(account_id)
        if account is None:
            raise AccountNotFoundException(account_id)
        return account

    def _get_tier(self, account_id: str) -> AccountTier:
        account = self._get_account(account_id)
        tier = account.get("tier")
        if isinstance(tier, str):
            tier = AccountTier(tier)
        return tier

    def _get_transactions(self, account_id: str) -> List[Transaction]:
        try:
            txns = self._transactions[account_id]
        except (KeyError, TypeError):
            return []
        return txns or []

    def _active_override(
        self, account_id: str, limit_type: str
    ) -> Optional[Dict[str, Any]]:
        """Return the most recent active override for a given limit type."""
        now = datetime.now(tz=timezone.utc)
        overrides = self._overrides.get(account_id, [])
        active = [
            o
            for o in overrides
            if o["limit_type"] == limit_type and _make_aware(o["expires_at"]) > now
        ]
        if not active:
            return None
        # Return most recently applied
        return sorted(active, key=lambda o: o["applied_at"], reverse=True)[0]

    def _effective_limit(
        self, tier_config: LimitConfig, limit_type: str, account_id: str
    ) -> Decimal:
        """Return the effective limit, honouring any active override."""
        override = self._active_override(account_id, limit_type)
        if override:
            return Decimal(str(override["new_value"]))
        mapping = {
            "per_transaction": tier_config.per_txn_limit,
            "daily": tier_config.daily_limit,
            "weekly": tier_config.weekly_limit,
            "monthly": tier_config.monthly_limit,
        }
        return mapping[limit_type]

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def check_limit(
        self, account_id: str, amount: Decimal
    ) -> LimitCheckResult:
        """
        Check whether a transaction of *amount* is permitted for *account_id*.

        Checks are performed in order: per_transaction → daily → weekly → monthly.
        Returns the first failing check, or an allowed result if all pass.
        """
        amount = Decimal(str(amount))
        tier = self._get_tier(account_id)
        tier_config = TIER_LIMITS[tier]

        # --- per-transaction check ---
        per_txn_limit = self._effective_limit(tier_config, "per_transaction", account_id)
        if amount > per_txn_limit:
            return LimitCheckResult.deny(
                limit_type=LimitWindowType.PER_TRANSACTION.value,
                limit_value=per_txn_limit,
                current_usage=Decimal("0"),
                remaining=per_txn_limit,
                message=(
                    f"Transaction amount {amount} exceeds the per-transaction "
                    f"limit of {per_txn_limit} for tier {tier.value}."
                ),
            )

        transactions = self._get_transactions(account_id)
        today = date.today()

        # --- daily check ---
        daily_limit = self._effective_limit(tier_config, "daily", account_id)
        daily_usage = self.get_daily_usage(account_id, today)
        if not LimitCalculator.is_within_limit(amount, daily_usage, daily_limit):
            return LimitCheckResult.deny(
                limit_type=LimitWindowType.DAILY.value,
                limit_value=daily_limit,
                current_usage=daily_usage,
                remaining=LimitCalculator.calculate_remaining(daily_limit, daily_usage),
                message=(
                    f"Transaction of {amount} would exceed the daily limit of "
                    f"{daily_limit}. Current daily usage: {daily_usage}."
                ),
            )

        # --- weekly check ---
        weekly_limit = self._effective_limit(tier_config, "weekly", account_id)
        weekly_usage = self.get_weekly_usage(account_id, today)
        if not LimitCalculator.is_within_limit(amount, weekly_usage, weekly_limit):
            return LimitCheckResult.deny(
                limit_type=LimitWindowType.WEEKLY.value,
                limit_value=weekly_limit,
                current_usage=weekly_usage,
                remaining=LimitCalculator.calculate_remaining(weekly_limit, weekly_usage),
                message=(
                    f"Transaction of {amount} would exceed the weekly limit of "
                    f"{weekly_limit}. Current weekly usage: {weekly_usage}."
                ),
            )

        # --- monthly check ---
        monthly_limit = self._effective_limit(tier_config, "monthly", account_id)
        monthly_usage = self.get_monthly_usage(account_id, today)
        if not LimitCalculator.is_within_limit(amount, monthly_usage, monthly_limit):
            return LimitCheckResult.deny(
                limit_type=LimitWindowType.MONTHLY.value,
                limit_value=monthly_limit,
                current_usage=monthly_usage,
                remaining=LimitCalculator.calculate_remaining(monthly_limit, monthly_usage),
                message=(
                    f"Transaction of {amount} would exceed the monthly limit of "
                    f"{monthly_limit}. Current monthly usage: {monthly_usage}."
                ),
            )

        # All checks passed — return the tightest remaining (daily)
        return LimitCheckResult.allow(
            limit_type=LimitWindowType.DAILY.value,
            limit_value=daily_limit,
            current_usage=daily_usage,
            remaining=LimitCalculator.calculate_remaining(daily_limit, daily_usage),
        )

    def get_daily_usage(
        self, account_id: str, reference_date: Optional[date] = None
    ) -> Decimal:
        """
        Return the total of completed transactions for *account_id* on
        *reference_date* (defaults to today).
        """
        if reference_date is None:
            reference_date = date.today()
        start = _start_of_day(reference_date)
        end = _end_of_day(reference_date)
        transactions = self._get_transactions(account_id)
        return LimitCalculator.sum_transactions_in_window(transactions, start, end)

    def get_weekly_usage(
        self, account_id: str, reference_date: Optional[date] = None
    ) -> Decimal:
        """
        Return the total of completed transactions in the rolling 7-day
        window ending on *reference_date* (defaults to today).
        """
        if reference_date is None:
            reference_date = date.today()
        ref_dt = _start_of_day(reference_date)
        start, end = LimitCalculator.get_rolling_window(ref_dt, LimitWindowType.WEEKLY)
        transactions = self._get_transactions(account_id)
        return LimitCalculator.sum_transactions_in_window(transactions, start, end)

    def get_monthly_usage(
        self, account_id: str, reference_date: Optional[date] = None
    ) -> Decimal:
        """
        Return the total of completed transactions in the calendar month
        containing *reference_date* (defaults to today).
        """
        if reference_date is None:
            reference_date = date.today()
        ref_dt = _start_of_day(reference_date)
        start, end = LimitCalculator.get_rolling_window(ref_dt, LimitWindowType.MONTHLY)
        transactions = self._get_transactions(account_id)
        return LimitCalculator.sum_transactions_in_window(transactions, start, end)

    def can_transact(
        self, account_id: str, amount: Decimal
    ) -> Tuple[bool, str]:
        """
        Simple boolean wrapper around :meth:`check_limit`.

        Returns ``(True, "")`` if the transaction is allowed, or
        ``(False, reason_message)`` if it is denied.
        """
        result = self.check_limit(account_id, amount)
        if result.allowed:
            return True, ""
        return False, result.message

    def apply_limit_override(
        self,
        account_id: str,
        limit_type: str,
        new_value: Decimal,
        expires_at: datetime,
        approved_by: str,
    ) -> str:
        """
        Record a temporary limit override for an account.

        Returns the generated override ID.
        """
        # Validate account exists
        self._get_account(account_id)

        valid_limit_types = {"per_transaction", "daily", "weekly", "monthly"}
        if limit_type not in valid_limit_types:
            raise ValueError(
                f"Invalid limit_type '{limit_type}'. "
                f"Must be one of {sorted(valid_limit_types)}."
            )

        override_id = str(uuid.uuid4())
        override = {
            "override_id": override_id,
            "account_id": account_id,
            "limit_type": limit_type,
            "new_value": Decimal(str(new_value)),
            "expires_at": expires_at,
            "approved_by": approved_by,
            "applied_at": datetime.now(tz=timezone.utc),
        }
        self._overrides.setdefault(account_id, []).append(override)
        return override_id

    def get_usage_summary(self, account_id: str) -> Dict[str, Any]:
        """
        Return a dict summarising current usage and remaining allowances
        for all time windows.
        """
        tier = self._get_tier(account_id)
        tier_config = TIER_LIMITS[tier]
        today = date.today()

        daily_usage = self.get_daily_usage(account_id, today)
        weekly_usage = self.get_weekly_usage(account_id, today)
        monthly_usage = self.get_monthly_usage(account_id, today)

        daily_limit = self._effective_limit(tier_config, "daily", account_id)
        weekly_limit = self._effective_limit(tier_config, "weekly", account_id)
        monthly_limit = self._effective_limit(tier_config, "monthly", account_id)
        per_txn_limit = self._effective_limit(tier_config, "per_transaction", account_id)

        return {
            "account_id": account_id,
            "tier": tier.value,
            "daily": {
                "limit": daily_limit,
                "used": daily_usage,
                "remaining": LimitCalculator.calculate_remaining(daily_limit, daily_usage),
            },
            "weekly": {
                "limit": weekly_limit,
                "used": weekly_usage,
                "remaining": LimitCalculator.calculate_remaining(weekly_limit, weekly_usage),
            },
            "monthly": {
                "limit": monthly_limit,
                "used": monthly_usage,
                "remaining": LimitCalculator.calculate_remaining(monthly_limit, monthly_usage),
            },
            "per_transaction": {
                "limit": per_txn_limit,
            },
        }

    def update_account_tier(
        self,
        account_id: str,
        new_tier: AccountTier,
        effective_date: date,
    ) -> bool:
        """
        Update the tier for an account.

        Returns True on success, False if the account was not found.
        """
        try:
            account = self._get_account(account_id)
        except AccountNotFoundException:
            return False

        account["tier"] = new_tier
        account["tier_effective_date"] = effective_date
        return True

    def list_limit_overrides(self, account_id: str) -> List[Dict[str, Any]]:
        """
        Return all limit overrides (active and expired) for *account_id*.
        """
        # Validate account exists first
        self._get_account(account_id)
        now = datetime.now(tz=timezone.utc)
        overrides = self._overrides.get(account_id, [])
        result = []
        for o in overrides:
            expires = _make_aware(o["expires_at"])
            result.append(
                {
                    "override_id": o["override_id"],
                    "limit_type": o["limit_type"],
                    "new_value": o["new_value"],
                    "expires_at": o["expires_at"],
                    "approved_by": o["approved_by"],
                    "applied_at": o["applied_at"],
                    "is_active": expires > now,
                }
            )
        return result
