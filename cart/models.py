"""
Cart domain models — data classes, enums, and exceptions for the cart service.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import List, Optional


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class DiscountType(str, Enum):
    """Supported discount mechanisms."""

    PERCENTAGE = "PERCENTAGE"
    """Reduce item prices by a percentage."""

    FLAT = "FLAT"
    """Reduce the order total by a fixed monetary amount."""

    BUY_X_GET_Y = "BUY_X_GET_Y"
    """Buy X units and receive Y additional units for free."""

    BULK_VOLUME = "BULK_VOLUME"
    """Tiered discount that scales with total order quantity."""


class CartStatus(str, Enum):
    """Lifecycle states for a shopping cart."""

    ACTIVE = "ACTIVE"
    """Cart is open and can be modified."""

    CHECKED_OUT = "CHECKED_OUT"
    """Cart has been converted to an order."""

    ABANDONED = "ABANDONED"
    """Cart was left inactive and marked as abandoned."""

    EXPIRED = "EXPIRED"
    """Cart exceeded its TTL and is no longer usable."""


# ---------------------------------------------------------------------------
# Domain dataclasses
# ---------------------------------------------------------------------------

@dataclass
class BulkDiscount:
    """Represents a bulk or volume discount rule that can be applied to a cart."""

    code: str
    """Unique discount code string (e.g. 'BULK20')."""

    discount_type: DiscountType
    """The mechanism by which the discount is applied."""

    discount_pct: float
    """Percentage discount value (0–100). Used by PERCENTAGE and BULK_VOLUME types."""

    min_quantity: int
    """Minimum total item quantity required for the discount to be valid."""

    max_uses_per_order: int
    """Maximum number of times this discount can be applied within a single order."""

    valid_until: datetime
    """Expiration timestamp after which the discount cannot be used."""

    stackable: bool
    """Whether this discount may be combined with other active discounts."""

    description: str
    """Human-readable description shown to customers."""

    flat_amount: Decimal = field(default=Decimal("0.00"))
    """Fixed monetary reduction applied when discount_type is FLAT."""

    buy_x_quantity: int = field(default=0)
    """Number of units that must be purchased in BUY_X_GET_Y promotions."""

    get_y_quantity: int = field(default=0)
    """Number of free units awarded in BUY_X_GET_Y promotions."""

    eligible_skus: List[str] = field(default_factory=list)
    """
    Optional whitelist of SKUs this discount applies to.
    An empty list means the discount applies to all items.
    """

    volume_tiers: List[dict] = field(default_factory=list)
    """
    Ordered list of tier dicts for BULK_VOLUME discounts.
    Each tier: {"min_qty": int, "max_qty": int | None, "pct": float}
    """

    created_at: datetime = field(default_factory=datetime.utcnow)
    """Timestamp when this discount rule was created."""


@dataclass
class CartItem:
    """A single line item within a shopping cart."""

    product_id: str
    """Unique identifier of the product."""

    sku: str
    """Stock-keeping unit code."""

    name: str
    """Display name of the product."""

    quantity: int
    """Number of units of this product in the cart."""

    unit_price: Decimal
    """Price per individual unit before any discounts."""

    line_total: Decimal
    """Computed total for this line (quantity * unit_price, before discounts)."""

    applied_discount: Optional[BulkDiscount] = field(default=None)
    """Discount rule attached to this item, if any has been applied."""

    metadata: dict = field(default_factory=dict)
    """Arbitrary key-value pairs for extensibility (e.g. gift-wrap flags)."""

    added_at: datetime = field(default_factory=datetime.utcnow)
    """Timestamp when this item was added to the cart."""


@dataclass
class Cart:
    """A customer shopping cart containing line items and optional discount information."""

    id: str
    """Unique cart identifier."""

    customer_id: str
    """Identifier of the customer who owns this cart."""

    status: CartStatus
    """Current lifecycle status of the cart."""

    items: List[CartItem]
    """Ordered list of items currently in the cart."""

    created_at: datetime
    """Timestamp when the cart was created."""

    updated_at: datetime
    """Timestamp of the last modification to the cart."""

    coupon_code: Optional[str] = field(default=None)
    """Discount code applied to the cart, if any."""

    session_id: Optional[str] = field(default=None)
    """Anonymous session identifier (present before customer login)."""

    notes: Optional[str] = field(default=None)
    """Optional customer-provided order notes."""

    @classmethod
    def create(cls, customer_id: str, session_id: Optional[str] = None) -> "Cart":
        """Factory method to create a new active cart."""
        now = datetime.utcnow()
        return cls(
            id=str(uuid.uuid4()),
            customer_id=customer_id,
            status=CartStatus.ACTIVE,
            items=[],
            created_at=now,
            updated_at=now,
            session_id=session_id,
        )

    @property
    def total_quantity(self) -> int:
        """Sum of all item quantities in the cart."""
        return sum(item.quantity for item in self.items)

    @property
    def item_count(self) -> int:
        """Number of distinct product lines in the cart."""
        return len(self.items)

    @property
    def subtotal(self) -> Decimal:
        """Gross subtotal (sum of line_total values, without discount deduction)."""
        return sum((item.line_total for item in self.items), Decimal("0.00"))


@dataclass
class DiscountApplication:
    """Audit record capturing when and how a discount was applied to a cart."""

    cart_id: str
    """Identifier of the cart to which the discount was applied."""

    discount: BulkDiscount
    """The discount rule that was applied."""

    applied_at: datetime
    """Timestamp when the discount was applied."""

    items_affected: List[str]
    """List of SKUs whose pricing was influenced by this discount."""

    expected_savings: Decimal
    """Monetary amount the customer is expected to save from this discount."""

    applied_by: Optional[str] = field(default=None)
    """User or system that applied the discount (for audit purposes)."""


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------

class CartNotFoundException(Exception):
    """Raised when a cart cannot be located by its identifier."""

    def __init__(self, cart_id: str) -> None:
        super().__init__(f"Cart not found: {cart_id!r}")
        self.cart_id = cart_id


class DiscountNotFoundException(Exception):
    """Raised when a discount code does not exist in the store."""

    def __init__(self, code: str) -> None:
        super().__init__(f"Discount code not found: {code!r}")
        self.code = code


class DiscountExpiredException(Exception):
    """Raised when a discount code's validity window has passed."""

    def __init__(self, code: str, valid_until: datetime) -> None:
        super().__init__(
            f"Discount {code!r} expired at {valid_until.isoformat()}"
        )
        self.code = code
        self.valid_until = valid_until


class MinQuantityNotMetException(Exception):
    """Raised when a cart's item count falls below a discount's minimum quantity."""

    def __init__(self, code: str, required: int, actual: int) -> None:
        super().__init__(
            f"Discount {code!r} requires at least {required} items; cart has {actual}"
        )
        self.code = code
        self.required = required
        self.actual = actual


class MaxUsesExceededException(Exception):
    """Raised when applying a discount would exceed its per-order usage cap."""

    def __init__(self, code: str, max_uses: int) -> None:
        super().__init__(
            f"Discount {code!r} cannot be used more than {max_uses} time(s) per order"
        )
        self.code = code
        self.max_uses = max_uses
