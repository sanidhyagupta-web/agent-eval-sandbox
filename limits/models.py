"""
Models for the spending limits service.

Contains enums, dataclasses, and exceptions used throughout the
spending limit enforcement system.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Optional


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class AccountTier(str, Enum):
    """Account tiers that determine spending limit thresholds."""

    BASIC = "BASIC"
    STANDARD = "STANDARD"
    PREMIUM = "PREMIUM"
    BUSINESS = "BUSINESS"


class LimitWindowType(str, Enum):
    """Time windows over which spending limits are evaluated."""

    DAILY = "DAILY"
    WEEKLY = "WEEKLY"
    MONTHLY = "MONTHLY"
    PER_TRANSACTION = "PER_TRANSACTION"


# ---------------------------------------------------------------------------
# Tier limit constants
# ---------------------------------------------------------------------------


TIER_LIMITS: dict[AccountTier, "LimitConfig"] = {}  # populated after LimitConfig is defined


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class LimitConfig:
    """Spending limit configuration for a given account tier."""

    tier: AccountTier
    daily_limit: Decimal
    weekly_limit: Decimal
    monthly_limit: Decimal
    per_txn_limit: Decimal

    def __post_init__(self) -> None:
        # Ensure all monetary values are Decimal instances
        self.daily_limit = Decimal(str(self.daily_limit))
        self.weekly_limit = Decimal(str(self.weekly_limit))
        self.monthly_limit = Decimal(str(self.monthly_limit))
        self.per_txn_limit = Decimal(str(self.per_txn_limit))


@dataclass
class Transaction:
    """Represents a single financial transaction."""

    id: str
    account_id: str
    amount: Decimal
    currency: str
    timestamp: datetime
    status: str
    category: str

    def __post_init__(self) -> None:
        self.amount = Decimal(str(self.amount))

    @staticmethod
    def new(
        account_id: str,
        amount: Decimal,
        currency: str = "USD",
        status: str = "completed",
        category: str = "general",
        timestamp: Optional[datetime] = None,
    ) -> "Transaction":
        """Factory method to create a Transaction with a generated ID."""
        return Transaction(
            id=str(uuid.uuid4()),
            account_id=account_id,
            amount=Decimal(str(amount)),
            currency=currency,
            timestamp=timestamp or datetime.utcnow(),
            status=status,
            category=category,
        )


@dataclass
class LimitCheckResult:
    """Result of a spending limit check."""

    allowed: bool
    limit_type: Optional[str]
    limit_value: Optional[Decimal]
    current_usage: Optional[Decimal]
    remaining: Optional[Decimal]
    message: str

    def __post_init__(self) -> None:
        if self.limit_value is not None:
            self.limit_value = Decimal(str(self.limit_value))
        if self.current_usage is not None:
            self.current_usage = Decimal(str(self.current_usage))
        if self.remaining is not None:
            self.remaining = Decimal(str(self.remaining))

    @staticmethod
    def allow(
        limit_type: str,
        limit_value: Decimal,
        current_usage: Decimal,
        remaining: Decimal,
    ) -> "LimitCheckResult":
        """Convenience constructor for an allowed result."""
        return LimitCheckResult(
            allowed=True,
            limit_type=limit_type,
            limit_value=limit_value,
            current_usage=current_usage,
            remaining=remaining,
            message="Transaction allowed.",
        )

    @staticmethod
    def deny(
        limit_type: str,
        limit_value: Decimal,
        current_usage: Decimal,
        remaining: Decimal,
        message: str,
    ) -> "LimitCheckResult":
        """Convenience constructor for a denied result."""
        return LimitCheckResult(
            allowed=False,
            limit_type=limit_type,
            limit_value=limit_value,
            current_usage=current_usage,
            remaining=remaining,
            message=message,
        )


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class LimitExceededException(Exception):
    """Raised when a transaction would exceed a spending limit."""

    def __init__(
        self,
        limit_type: str,
        limit_value: Decimal,
        current_usage: Decimal,
        requested: Decimal,
    ) -> None:
        self.limit_type = limit_type
        self.limit_value = Decimal(str(limit_value))
        self.current_usage = Decimal(str(current_usage))
        self.requested = Decimal(str(requested))
        super().__init__(
            f"Limit exceeded: {limit_type} limit of {limit_value} would be breached. "
            f"Current usage: {current_usage}, Requested: {requested}."
        )


class AccountNotFoundException(Exception):
    """Raised when the specified account cannot be found."""

    def __init__(self, account_id: str) -> None:
        self.account_id = account_id
        super().__init__(f"Account not found: {account_id}")


# ---------------------------------------------------------------------------
# Populate TIER_LIMITS after class definitions
# ---------------------------------------------------------------------------

TIER_LIMITS[AccountTier.BASIC] = LimitConfig(
    tier=AccountTier.BASIC,
    daily_limit=Decimal("500"),
    weekly_limit=Decimal("2000"),
    monthly_limit=Decimal("5000"),
    per_txn_limit=Decimal("250"),
)

TIER_LIMITS[AccountTier.STANDARD] = LimitConfig(
    tier=AccountTier.STANDARD,
    daily_limit=Decimal("2000"),
    weekly_limit=Decimal("8000"),
    monthly_limit=Decimal("20000"),
    per_txn_limit=Decimal("1000"),
)

TIER_LIMITS[AccountTier.PREMIUM] = LimitConfig(
    tier=AccountTier.PREMIUM,
    daily_limit=Decimal("10000"),
    weekly_limit=Decimal("40000"),
    monthly_limit=Decimal("100000"),
    per_txn_limit=Decimal("5000"),
)

TIER_LIMITS[AccountTier.BUSINESS] = LimitConfig(
    tier=AccountTier.BUSINESS,
    daily_limit=Decimal("50000"),
    weekly_limit=Decimal("200000"),
    monthly_limit=Decimal("500000"),
    per_txn_limit=Decimal("25000"),
)
