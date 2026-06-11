"""
Payment models: enums, dataclasses, and custom exceptions for the payment gateway system.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Optional


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------

class PaymentStatus(Enum):
    """Lifecycle states for a payment transaction."""
    PENDING = "pending"
    AUTHORIZED = "authorized"
    CAPTURED = "captured"
    FAILED = "failed"
    REFUNDED = "refunded"
    VOIDED = "voided"


class GatewayType(Enum):
    """Supported payment gateway providers."""
    STRIPE = "stripe"
    PAYPAL = "paypal"
    BANK_TRANSFER = "bank_transfer"


class Currency(Enum):
    """Supported ISO 4217 currencies."""
    USD = "USD"
    EUR = "EUR"
    GBP = "GBP"
    CAD = "CAD"
    AUD = "AUD"


class CardBrand(Enum):
    """Credit/debit card brand identifiers."""
    VISA = "visa"
    MASTERCARD = "mastercard"
    AMEX = "amex"
    DISCOVER = "discover"
    JCB = "jcb"


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------

@dataclass
class PaymentMethod:
    """Tokenised representation of a payment instrument.

    Raw card numbers must never be stored; use the gateway-issued *token*
    instead.
    """
    type: str                        # e.g. "card", "bank_account"
    last4: str                       # last four digits of card / account
    expiry_month: int
    expiry_year: int
    brand: CardBrand
    token: str                       # gateway-specific payment method token
    billing_zip: Optional[str] = None

    def is_expired(self, reference: Optional[datetime] = None) -> bool:
        """Return True if the card has passed its expiry date."""
        now = reference or datetime.utcnow()
        return (self.expiry_year, self.expiry_month) < (now.year, now.month)

    def masked_display(self) -> str:
        """Human-readable card summary suitable for logging."""
        return f"{self.brand.value.title()} ****{self.last4} {self.expiry_month:02d}/{self.expiry_year}"


@dataclass
class PaymentResult:
    """Outcome of a charge, void, or authorise operation."""
    transaction_id: str
    gateway: GatewayType
    status: PaymentStatus
    amount_cents: int
    currency: Currency
    metadata: Dict[str, Any]
    created_at: datetime
    idempotency_key: str

    # Optional fields populated by specific gateways
    authorization_code: Optional[str] = None
    network_transaction_id: Optional[str] = None
    risk_score: Optional[float] = None

    @property
    def amount_decimal(self) -> Decimal:
        """Return the charge amount as a human-readable decimal."""
        return Decimal(self.amount_cents) / Decimal(100)

    def is_successful(self) -> bool:
        return self.status in (PaymentStatus.AUTHORIZED, PaymentStatus.CAPTURED)


@dataclass
class RefundResult:
    """Outcome of a refund request."""
    refund_id: str
    transaction_id: str
    amount_cents: int
    status: PaymentStatus
    reason: Optional[str]
    created_at: datetime

    # Optional supplementary data
    gateway_refund_id: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def amount_decimal(self) -> Decimal:
        return Decimal(self.amount_cents) / Decimal(100)

    def is_successful(self) -> bool:
        return self.status == PaymentStatus.REFUNDED


@dataclass
class WebhookEvent:
    """A validated inbound webhook notification from a payment gateway."""
    event_id: str
    event_type: str
    payload: Dict[str, Any]
    gateway: GatewayType
    received_at: datetime
    signature_valid: bool

    # Parsed convenience fields
    related_transaction_id: Optional[str] = None
    related_refund_id: Optional[str] = None

    def is_payment_event(self) -> bool:
        """Return True if the event relates to a charge/capture."""
        return "payment" in self.event_type.lower() or "charge" in self.event_type.lower()

    def is_refund_event(self) -> bool:
        return "refund" in self.event_type.lower()

    def is_dispute_event(self) -> bool:
        return "dispute" in self.event_type.lower() or "chargeback" in self.event_type.lower()

    def to_audit_log_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "gateway": self.gateway.value,
            "received_at": self.received_at.isoformat(),
            "signature_valid": self.signature_valid,
            "transaction_id": self.related_transaction_id,
        }


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------

class PaymentDeclinedException(Exception):
    """Raised when the payment gateway actively declines a charge.

    The *code* field contains a machine-readable decline reason (e.g.
    ``"insufficient_funds"``, ``"card_velocity_exceeded"``).
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def __repr__(self) -> str:
        return f"PaymentDeclinedException(code={self.code!r}, message={self.message!r})"

    def is_retryable(self) -> bool:
        """Return True for transient declines that may succeed on retry."""
        non_retryable = frozenset({
            "insufficient_funds",
            "card_not_supported",
            "expired_card",
            "invalid_card_number",
            "do_not_honor",
            "lost_card",
            "stolen_card",
            "pickup_card",
        })
        return self.code not in non_retryable


class GatewayTimeoutException(Exception):
    """Raised when a gateway does not respond within the configured deadline.

    Callers should treat this as a transient error and may retry or fall back
    to an alternative gateway.
    """

    def __init__(self, gateway: Optional[GatewayType] = None, timeout_seconds: Optional[float] = None) -> None:
        self.gateway = gateway
        self.timeout_seconds = timeout_seconds
        parts = []
        if gateway:
            parts.append(f"gateway={gateway.value}")
        if timeout_seconds is not None:
            parts.append(f"timeout={timeout_seconds}s")
        msg = "Gateway timeout" + (f" ({', '.join(parts)})" if parts else "")
        super().__init__(msg)


class WebhookValidationError(Exception):
    """Raised when a webhook payload cannot be authenticated.

    This can indicate a replay attack, mis-configured secret, or tampering.
    """

    def __init__(self, reason: str = "Webhook signature verification failed") -> None:
        super().__init__(reason)
        self.reason = reason


class DuplicateTransactionError(Exception):
    """Raised when the same idempotency key is submitted more than once.

    The *existing_result* attribute, if present, holds the ``PaymentResult``
    from the first successful processing of this key.
    """

    def __init__(
        self,
        idempotency_key: str,
        existing_result: Optional[PaymentResult] = None,
    ) -> None:
        super().__init__(
            f"Transaction with idempotency key '{idempotency_key}' already processed"
        )
        self.idempotency_key = idempotency_key
        self.existing_result = existing_result


# ---------------------------------------------------------------------------
# Utility helpers
# ---------------------------------------------------------------------------

def generate_idempotency_key() -> str:
    """Generate a fresh RFC 4122 UUID v4 for use as an idempotency key."""
    return str(uuid.uuid4())


def cents_to_decimal(amount_cents: int, currency: Currency = Currency.USD) -> Decimal:
    """Convert an integer cent value to a Decimal amount.

    All supported currencies use two decimal places (i.e. 100 subunits = 1
    major unit).  If you need to support zero-decimal currencies such as JPY,
    extend this helper accordingly.
    """
    return Decimal(amount_cents) / Decimal(100)


def decimal_to_cents(amount: Decimal) -> int:
    """Convert a Decimal currency amount to integer cents (rounded half-up)."""
    return int((amount * 100).to_integral_value())
