"""
catalog/models.py

Data models for product catalog, pricing rules, cached prices, and cart items.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Optional


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------

class CustomerTier(str, Enum):
    """Customer tiers that drive tiered pricing discounts."""

    RETAIL = "RETAIL"
    SILVER = "SILVER"
    GOLD = "GOLD"
    WHOLESALE = "WHOLESALE"
    DISTRIBUTOR = "DISTRIBUTOR"


class ProductCategory(str, Enum):
    """High-level product categories used for tax and shipping rules."""

    ELECTRONICS = "ELECTRONICS"
    APPAREL = "APPAREL"
    FOOD = "FOOD"
    BOOKS = "BOOKS"
    HARDWARE = "HARDWARE"


# ---------------------------------------------------------------------------
# Tier discount look-up table
# ---------------------------------------------------------------------------

#: Maps each :class:`CustomerTier` to its default discount percentage.
#: A value of ``0.10`` means 10 % off ``base_price``.
TIER_DISCOUNTS: dict[CustomerTier, float] = {
    CustomerTier.RETAIL: 0.0,
    CustomerTier.SILVER: 0.05,
    CustomerTier.GOLD: 0.10,
    CustomerTier.WHOLESALE: 0.20,
    CustomerTier.DISTRIBUTOR: 0.30,
}


# ---------------------------------------------------------------------------
# Core domain models
# ---------------------------------------------------------------------------

@dataclass
class Product:
    """A single product in the catalog.

    Attributes:
        id: Internal UUID / surrogate key.
        sku: Human-readable Stock Keeping Unit string.
        name: Display name shown to customers.
        base_price: List price before any discounts; stored as :class:`~decimal.Decimal`
            so monetary arithmetic is exact.
        category: Broad category used for taxation and shipping rules.
        active: Whether the product is currently available for purchase.
        weight_kg: Physical weight in kilograms; used for shipping cost estimates.
    """

    id: str
    sku: str
    name: str
    base_price: Decimal
    category: ProductCategory
    active: bool = True
    weight_kg: float = 0.0

    def __post_init__(self) -> None:
        if not isinstance(self.base_price, Decimal):
            self.base_price = Decimal(str(self.base_price))
        if self.base_price < Decimal("0"):
            raise ValueError(f"base_price must be non-negative; got {self.base_price}")
        if self.weight_kg < 0:
            raise ValueError(f"weight_kg must be non-negative; got {self.weight_kg}")


@dataclass
class PricingRule:
    """A pricing rule that applies a discount for a specific :class:`CustomerTier`.

    Attributes:
        tier: The customer tier this rule applies to.
        discount_pct: Fractional discount (0.0–1.0).  E.g. ``0.15`` means 15 % off.
        min_quantity: Minimum order quantity required to activate this rule.
        max_discount_amount: Hard cap on the discount amount per line.  ``None`` means
            no cap.
    """

    tier: CustomerTier
    discount_pct: float
    min_quantity: int = 1
    max_discount_amount: Optional[Decimal] = None

    def __post_init__(self) -> None:
        if not (0.0 <= self.discount_pct <= 1.0):
            raise ValueError(
                f"discount_pct must be between 0.0 and 1.0; got {self.discount_pct}"
            )
        if self.min_quantity < 1:
            raise ValueError(
                f"min_quantity must be >= 1; got {self.min_quantity}"
            )
        if self.max_discount_amount is not None and not isinstance(
            self.max_discount_amount, Decimal
        ):
            self.max_discount_amount = Decimal(str(self.max_discount_amount))

    def apply(self, unit_price: Decimal, quantity: int) -> Decimal:
        """Return the discounted unit price for *quantity* units.

        If *quantity* is below :attr:`min_quantity` the discount is not applied
        and *unit_price* is returned unchanged.
        """
        if quantity < self.min_quantity:
            return unit_price
        discount_amount = unit_price * Decimal(str(self.discount_pct))
        if self.max_discount_amount is not None:
            discount_amount = min(discount_amount, self.max_discount_amount)
        return (unit_price - discount_amount).quantize(Decimal("0.01"))


@dataclass
class CachedPrice:
    """A snapshot of a computed price stored in the cache layer.

    Attributes:
        product_id: Identifier of the product whose price is cached.
        price: The final, tier-adjusted price at the time of caching.
        tier: The :class:`CustomerTier` that was used when the price was computed.
        computed_at: Wall-clock timestamp when the price was calculated.
        expires_at: Wall-clock timestamp after which this cached value is stale.
    """

    product_id: str
    price: Decimal
    tier: CustomerTier
    computed_at: datetime
    expires_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.price, Decimal):
            self.price = Decimal(str(self.price))
        if self.expires_at <= self.computed_at:
            raise ValueError("expires_at must be strictly after computed_at")

    @property
    def is_expired(self) -> bool:
        """Return ``True`` if the cached entry has passed its expiry time."""
        return datetime.utcnow() >= self.expires_at

    def to_dict(self) -> dict:
        """Serialize to a plain dictionary suitable for JSON encoding."""
        return {
            "product_id": self.product_id,
            "price": str(self.price),
            "tier": self.tier.value,
            "computed_at": self.computed_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "CachedPrice":
        """Deserialize from a dictionary produced by :meth:`to_dict`."""
        return cls(
            product_id=data["product_id"],
            price=Decimal(data["price"]),
            tier=CustomerTier(data["tier"]),
            computed_at=datetime.fromisoformat(data["computed_at"]),
            expires_at=datetime.fromisoformat(data["expires_at"]),
        )


@dataclass
class CartItem:
    """A single line item inside a shopping cart.

    Attributes:
        product: The full :class:`Product` being purchased.
        quantity: Number of units requested.
        tier: The :class:`CustomerTier` of the customer placing the order; drives
            which pricing rules are evaluated.
    """

    product: Product
    quantity: int
    tier: CustomerTier

    def __post_init__(self) -> None:
        if self.quantity < 1:
            raise ValueError(f"quantity must be >= 1; got {self.quantity}")

    @property
    def subtotal(self) -> Decimal:
        """Convenience: base subtotal *without* any discounts applied."""
        return (self.product.base_price * self.quantity).quantize(Decimal("0.01"))


# ---------------------------------------------------------------------------
# Convenience helpers
# ---------------------------------------------------------------------------

def get_tier_discount(tier: CustomerTier) -> float:
    """Return the default discount fraction for *tier* from :data:`TIER_DISCOUNTS`."""
    return TIER_DISCOUNTS.get(tier, 0.0)


def tier_from_string(value: str) -> CustomerTier:
    """Parse a case-insensitive string into a :class:`CustomerTier`.

    Raises:
        ValueError: if *value* does not correspond to any known tier.
    """
    try:
        return CustomerTier(value.upper())
    except ValueError:
        valid = [t.value for t in CustomerTier]
        raise ValueError(f"Unknown tier {value!r}. Valid tiers: {valid}")
