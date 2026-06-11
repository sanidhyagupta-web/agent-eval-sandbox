"""
Inventory domain models: dataclasses and enums for the inventory pricing system.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import List, Optional, Tuple


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------

class DiscountType(Enum):
    """Types of discounts that can be applied to an order."""
    PERCENTAGE = "percentage"
    FLAT = "flat"
    BUY_X_GET_Y = "buy_x_get_y"
    TIERED_BUNDLE = "tiered_bundle"


class CustomerTier(Enum):
    """Customer tiers that affect pricing and discount eligibility."""
    RETAIL = "retail"
    WHOLESALE = "wholesale"
    DISTRIBUTOR = "distributor"
    ENTERPRISE = "enterprise"


class PricingStrategy(Enum):
    """Strategy used to determine the selling price of a product."""
    STATIC = "static"
    DYNAMIC = "dynamic"
    COST_PLUS = "cost_plus"
    COMPETITIVE = "competitive"


# ---------------------------------------------------------------------------
# Core product model
# ---------------------------------------------------------------------------

@dataclass
class Product:
    """Represents a single product in the inventory catalogue.

    Attributes:
        id: Unique product identifier (UUID or surrogate key).
        sku: Stock-keeping unit code (human-readable, must be unique).
        name: Display name of the product.
        base_price: Standard retail price before any discounts.
        cost_price: Landed cost used for margin calculations.
        category: Broad category string (e.g. "ELECTRONICS", "CLOTHING").
        weight_kg: Shipping weight in kilograms.
        is_active: Whether the product is available for purchase.
        tax_rate: Applicable tax rate as a fraction (0.08 == 8 %).
    """

    id: str
    sku: str
    name: str
    base_price: Decimal
    cost_price: Decimal
    category: str
    weight_kg: float
    is_active: bool
    tax_rate: float


# ---------------------------------------------------------------------------
# Price-point model
# ---------------------------------------------------------------------------

@dataclass
class PricePoint:
    """A price override for a specific customer tier and minimum quantity.

    Allows a repository to store negotiated or promotional prices that
    supersede the product's ``base_price`` for qualifying orders.

    Attributes:
        tier: The customer tier this price point targets.
        min_quantity: Minimum order quantity required to unlock this price.
        unit_price: Negotiated unit price that overrides the base price.
        effective_from: Date from which this price point is active.
        effective_until: Optional expiry date (``None`` = no expiry).
    """

    tier: CustomerTier
    min_quantity: int
    unit_price: Decimal
    effective_from: date
    effective_until: Optional[date] = None


# ---------------------------------------------------------------------------
# Bulk pricing rule
# ---------------------------------------------------------------------------

@dataclass
class BulkPricingRule:
    """Step-wise quantity break pricing rule for a specific product.

    Attributes:
        product_id: The product this rule applies to.
        breaks: Sorted list of ``(min_quantity, discount_rate)`` tuples where
                ``discount_rate`` is a fraction (0.10 == 10 % off).
        max_discount_pct: Hard ceiling for total discount as a percentage.
    """

    product_id: str
    breaks: List[Tuple[int, Decimal]]
    max_discount_pct: float


# ---------------------------------------------------------------------------
# Discount / coupon model
# ---------------------------------------------------------------------------

@dataclass
class Discount:
    """A coupon or promotional discount that can be applied at checkout.

    Attributes:
        id: Unique discount identifier.
        code: Human-readable code customers enter at checkout.
        type: How the discount is computed (see :class:`DiscountType`).
        value: Numeric discount value (percentage or flat currency amount).
        min_order_value: Minimum cart subtotal required to redeem.
        max_uses: Maximum number of redemptions allowed (0 = unlimited).
        used_count: How many times this discount has been used so far.
        valid_until: Expiry datetime after which the code is invalid.
        stackable: Whether this discount can be combined with others.
    """

    id: str
    code: str
    type: DiscountType
    value: Decimal
    min_order_value: Decimal
    max_uses: int
    used_count: int
    valid_until: datetime
    stackable: bool


# ---------------------------------------------------------------------------
# Promotion rule
# ---------------------------------------------------------------------------

@dataclass
class PromotionRule:
    """A configurable rule that triggers a promotional discount.

    Rules follow a simple condition → action pattern evaluated against
    cart or product attributes at runtime.

    Attributes:
        name: Human-readable rule name (must be unique per rule set).
        condition_field: Attribute to evaluate (e.g. ``"cart_total"``).
        condition_operator: Comparison operator (``">"``, ``"<"``, ``"=="``, ``"in"``).
        condition_value: The right-hand operand for the comparison.
        action_type: What happens when the condition is met
                     (``"PERCENTAGE_OFF"``, ``"FLAT_OFF"``).
        action_value: Magnitude of the discount action.
    """

    name: str
    condition_field: str
    condition_operator: str
    condition_value: float
    action_type: str
    action_value: Decimal


# ---------------------------------------------------------------------------
# Cart item
# ---------------------------------------------------------------------------

@dataclass
class CartItem:
    """A single line in a shopping cart.

    Attributes:
        product: The product being purchased.
        quantity: Number of units requested.
        applied_discount: An optional discount already linked to this item.
    """

    product: Product
    quantity: int
    applied_discount: Optional[Discount] = None
