"""
catalog/pricing_engine.py

Core pricing engine — converts a product's base price into a final price
by applying tier discounts, volume discounts, promotional codes, and taxes.
"""

from __future__ import annotations

import logging
import math
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional, Tuple, TYPE_CHECKING

if TYPE_CHECKING:
    from catalog.models import CustomerTier, Product

from catalog.models import TIER_DISCOUNTS, CustomerTier as _CustomerTier

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Volume discount schedule
# ---------------------------------------------------------------------------

#: (min_quantity, discount_fraction) pairs in ascending order of quantity.
#: The first matching threshold is applied.
VOLUME_DISCOUNT_SCHEDULE: list[Tuple[int, float]] = [
    (500, 0.15),
    (200, 0.10),
    (100, 0.07),
    (50,  0.05),
    (25,  0.03),
    (10,  0.01),
    (1,   0.00),
]

# ---------------------------------------------------------------------------
# Regional tax rates (placeholder data)
# ---------------------------------------------------------------------------

REGIONAL_TAX_RATES: dict[str, Decimal] = {
    "US-CA": Decimal("0.0725"),
    "US-NY": Decimal("0.08"),
    "US-TX": Decimal("0.0625"),
    "US-FL": Decimal("0.06"),
    "EU":    Decimal("0.20"),
    "UK":    Decimal("0.20"),
    "AU":    Decimal("0.10"),
}

DEFAULT_TAX_RATE = Decimal("0.07")


# ---------------------------------------------------------------------------
# PricingEngine
# ---------------------------------------------------------------------------

class PricingEngine:
    """Stateless pricing engine.

    All methods are pure in the sense that they do not read or write to any
    external store.  Any I/O (competitor pricing, promotions) is handled by
    optional injected collaborators.

    Parameters
    ----------
    competitor_price_fetcher:
        Optional callable ``(product_id: str) -> Optional[Decimal]`` that
        retrieves a competitor's current price.  If ``None``, competitor
        comparisons always return ``None``.
    promotion_store:
        Optional object with a ``get_promotion(promo_code: str) -> Optional[dict]``
        method that returns a promotion configuration dict.
    """

    def __init__(
        self,
        competitor_price_fetcher=None,
        promotion_store=None,
    ) -> None:
        self._competitor_price_fetcher = competitor_price_fetcher
        self._promotion_store = promotion_store

    # ------------------------------------------------------------------
    # Primary calculation
    # ------------------------------------------------------------------

    def calculate(
        self,
        product: "Product",
        tier: "CustomerTier",
        quantity: int = 1,
    ) -> Decimal:
        """Return the final per-unit price for *product* given *tier* and *quantity*.

        Applies tier discount first, then volume discount on the tier-discounted
        price.  The result is rounded to two decimal places.

        Parameters
        ----------
        product:
            The product being priced.
        tier:
            Customer tier that determines the percentage discount.
        quantity:
            Number of units — used for the volume discount tier selection.

        Returns
        -------
        Decimal
            Per-unit final price, rounded to 2 decimal places.
        """
        if not product.active:
            raise ValueError(f"Product {product.id} is not active and cannot be priced.")

        base = product.base_price

        # 1. Apply tier discount
        tier_pct = self.get_tier_discount_pct(tier)
        tier_discounted = base * (Decimal("1") - Decimal(str(tier_pct)))

        # 2. Apply volume discount
        volume_discount_amount = self.get_volume_discount(quantity, tier_discounted)
        final = tier_discounted - volume_discount_amount

        return final.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    # ------------------------------------------------------------------
    # Tier discount
    # ------------------------------------------------------------------

    def get_tier_discount_pct(self, tier: "CustomerTier") -> float:
        """Return the discount fraction for *tier* (e.g. ``0.10`` for 10 %)."""
        return TIER_DISCOUNTS.get(tier, 0.0)

    # ------------------------------------------------------------------
    # Volume discount
    # ------------------------------------------------------------------

    def get_volume_discount(self, quantity: int, base_price: Decimal) -> Decimal:
        """Return the per-unit volume discount amount for *quantity* units.

        Looks up *quantity* against :data:`VOLUME_DISCOUNT_SCHEDULE` and
        returns the discount as an absolute Decimal amount (not a fraction).

        Parameters
        ----------
        quantity:
            Number of units ordered.
        base_price:
            The price (typically post-tier) to which the volume fraction is applied.

        Returns
        -------
        Decimal
            Per-unit discount amount, rounded to 4 decimal places.
        """
        pct = 0.0
        for threshold, discount_pct in VOLUME_DISCOUNT_SCHEDULE:
            if quantity >= threshold:
                pct = discount_pct
                break
        return (base_price * Decimal(str(pct))).quantize(Decimal("0.0001"))

    # ------------------------------------------------------------------
    # Promotional codes
    # ------------------------------------------------------------------

    def apply_promotion(
        self,
        product: "Product",
        promo_code: str,
        base_price: Decimal,
    ) -> Tuple[Decimal, str]:
        """Apply a promotional code to *base_price*.

        If no promotion store is configured, or if the code is not found /
        not applicable to this product, the original price is returned.

        Parameters
        ----------
        product:
            The product being priced.
        promo_code:
            The promotional code string supplied by the customer.
        base_price:
            The price before the promotion is applied.

        Returns
        -------
        (Decimal, str)
            Tuple of (adjusted_price, message) where message describes what
            was applied or why the promotion was not applied.
        """
        if self._promotion_store is None:
            return base_price, "No promotion store configured."

        try:
            promo = self._promotion_store.get_promotion(promo_code)
        except Exception:
            logger.warning(
                "Failed to fetch promotion %r for product %s",
                promo_code,
                product.id,
                exc_info=True,
            )
            return base_price, "Promotion lookup failed."

        if promo is None:
            return base_price, f"Promotion code {promo_code!r} not found."

        # Check applicability
        applicable_categories = promo.get("categories")
        if applicable_categories and product.category.value not in applicable_categories:
            return base_price, (
                f"Promotion {promo_code!r} does not apply to category "
                f"{product.category.value}."
            )

        applicable_products = promo.get("product_ids")
        if applicable_products and product.id not in applicable_products:
            return base_price, (
                f"Promotion {promo_code!r} does not apply to product {product.id}."
            )

        discount_type = promo.get("type", "pct")
        if discount_type == "pct":
            pct = Decimal(str(promo.get("value", 0)))
            discounted = base_price * (Decimal("1") - pct / Decimal("100"))
        elif discount_type == "fixed":
            discounted = base_price - Decimal(str(promo.get("value", 0)))
        else:
            return base_price, f"Unknown promotion type: {discount_type!r}"

        discounted = max(discounted, Decimal("0")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        message = (
            f"Promotion {promo_code!r} applied: "
            f"{discount_type} discount of {promo.get('value')}."
        )
        return discounted, message

    # ------------------------------------------------------------------
    # Tax
    # ------------------------------------------------------------------

    def calculate_tax(self, price: Decimal, region: str) -> Decimal:
        """Return the tax amount for *price* in *region*.

        Tax is not applied to *price*; only the tax component is returned.
        Multiply by (1 + rate) to get the tax-inclusive total.

        Parameters
        ----------
        price:
            Pre-tax price.
        region:
            Region code (e.g. ``"US-CA"``, ``"EU"``).  Unknown regions fall
            back to :data:`DEFAULT_TAX_RATE`.

        Returns
        -------
        Decimal
            Tax amount, rounded to 2 decimal places.
        """
        rate = REGIONAL_TAX_RATES.get(region.upper(), DEFAULT_TAX_RATE)
        return (price * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def calculate_tax_inclusive_total(self, price: Decimal, region: str) -> Decimal:
        """Return *price* plus applicable tax for *region*."""
        tax = self.calculate_tax(price, region)
        return (price + tax).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    # ------------------------------------------------------------------
    # Competitor pricing
    # ------------------------------------------------------------------

    def get_competitor_price(self, product_id: str) -> Optional[Decimal]:
        """Return the competitor's current price for *product_id*, if available.

        Returns ``None`` if no fetcher is configured or the lookup fails.

        Parameters
        ----------
        product_id:
            Product identifier to look up in the competitor feed.

        Returns
        -------
        Decimal or None
        """
        if self._competitor_price_fetcher is None:
            return None
        try:
            result = self._competitor_price_fetcher(product_id)
            if result is None:
                return None
            return Decimal(str(result)).quantize(Decimal("0.01"))
        except Exception:
            logger.warning(
                "Failed to fetch competitor price for product %s", product_id, exc_info=True
            )
            return None

    def should_match_competitor(
        self,
        product: "Product",
        our_price: Decimal,
        tier: "CustomerTier",
        margin_floor_pct: float = 0.10,
    ) -> Tuple[bool, Optional[Decimal]]:
        """Evaluate whether to match a competitor's price.

        Returns a tuple of (should_match, match_price).  ``should_match`` is
        ``True`` only when the competitor is cheaper *and* matching would not
        push margin below *margin_floor_pct*.

        Parameters
        ----------
        product:
            The product in question.
        our_price:
            Our current computed price.
        tier:
            Customer tier (informational only here).
        margin_floor_pct:
            Minimum acceptable gross margin fraction.  Defaults to 10 %.

        Returns
        -------
        (bool, Decimal or None)
        """
        competitor_price = self.get_competitor_price(product.id)
        if competitor_price is None or competitor_price >= our_price:
            return False, None

        # Check margin floor
        cost_basis = product.base_price * Decimal(str(1 - margin_floor_pct))
        if competitor_price < cost_basis:
            logger.info(
                "Competitor price %s for product %s is below margin floor; not matching",
                competitor_price,
                product.id,
            )
            return False, None

        return True, competitor_price

    # ------------------------------------------------------------------
    # Utility
    # ------------------------------------------------------------------

    def get_effective_discount_pct(
        self,
        product: "Product",
        tier: "CustomerTier",
        quantity: int,
    ) -> Decimal:
        """Return the combined effective discount percentage for a given combination.

        Combines tier and volume discounts to produce a single percentage
        (0.00–100.00) relative to the base price.
        """
        final = self.calculate(product, tier, quantity)
        if product.base_price == Decimal("0"):
            return Decimal("0.00")
        discount_amount = product.base_price - final
        pct = (discount_amount / product.base_price * Decimal("100")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        return pct

    def estimate_order_value(
        self,
        items: list[Tuple["Product", "CustomerTier", int]],
        region: str = "US-CA",
    ) -> dict:
        """Estimate total order value including tax.

        Parameters
        ----------
        items:
            List of (product, tier, quantity) tuples.
        region:
            Tax region code.

        Returns
        -------
        dict with keys ``subtotal``, ``tax``, ``total``, and ``line_items``.
        """
        subtotal = Decimal("0")
        line_items = []
        for product, tier, quantity in items:
            unit_price = self.calculate(product, tier, quantity)
            line_total = (unit_price * quantity).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            subtotal += line_total
            line_items.append(
                {
                    "product_id": product.id,
                    "sku": product.sku,
                    "quantity": quantity,
                    "unit_price": str(unit_price),
                    "line_total": str(line_total),
                }
            )
        subtotal = subtotal.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        tax = self.calculate_tax(subtotal, region)
        total = (subtotal + tax).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return {
            "subtotal": str(subtotal),
            "tax": str(tax),
            "total": str(total),
            "region": region,
            "line_items": line_items,
        }
