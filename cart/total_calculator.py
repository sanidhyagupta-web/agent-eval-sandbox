"""
Total calculator — pre-existing pricing and order total computation.

This module was NOT changed in the bulk-discount PR.  It calculates subtotals,
taxes, shipping, and final order totals based on raw item prices.

NOTE: ``calculate_subtotal`` uses ``item.unit_price`` and does NOT inspect
``item.applied_discount``.  The ``apply_bulk_discount`` method in CartService
marks items with a discount object, but ``calculate_order_total`` never
deducts those savings — the coupon_code is recorded on the cart but the
monetary reduction is not reflected in the returned ``total``.
"""
from __future__ import annotations

import logging
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, List, Optional

from .models import Cart, CartItem

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Shipping zone constants
# ---------------------------------------------------------------------------

SHIPPING_ZONES: Dict[str, Dict] = {
    "domestic": {"base_rate": Decimal("5.99"), "per_kg": Decimal("0.50")},
    "international_standard": {
        "base_rate": Decimal("19.99"),
        "per_kg": Decimal("2.50"),
    },
    "international_express": {
        "base_rate": Decimal("39.99"),
        "per_kg": Decimal("4.00"),
    },
    "local": {"base_rate": Decimal("2.99"), "per_kg": Decimal("0.25")},
}

FREE_SHIPPING_THRESHOLD = Decimal("75.00")
WEIGHT_PER_ITEM_KG = Decimal("0.3")  # assumed average weight per unit


# ---------------------------------------------------------------------------
# TotalCalculator
# ---------------------------------------------------------------------------

class TotalCalculator:
    """
    Computes subtotals, taxes, shipping costs, and final order totals.

    All methods treat ``item.unit_price`` as the canonical price and do NOT
    read ``item.applied_discount``.  Discount deduction is expected to be
    handled by the caller before or after invoking these helpers.
    """

    def __init__(self, logger: Optional[logging.Logger] = None) -> None:
        self._logger = logger or logging.getLogger(self.__class__.__name__)

    # ------------------------------------------------------------------
    # Core calculations
    # ------------------------------------------------------------------

    def calculate_subtotal(self, items: List[CartItem]) -> Decimal:
        """
        Calculate cart subtotal.

        Sums ``item.quantity * item.unit_price`` for every item.
        Does NOT check ``item.applied_discount``.
        """
        total = Decimal("0.00")
        for item in items:
            total += item.quantity * item.unit_price  # ← uses unit_price, does NOT check item.applied_discount
        return total

    def calculate_tax(self, subtotal: Decimal, tax_rate: float) -> Decimal:
        """Return the tax amount for *subtotal* at *tax_rate* (e.g. 0.08 = 8%)."""
        return (subtotal * Decimal(str(tax_rate))).quantize(Decimal("0.01"))

    def calculate_shipping(
        self,
        items: List[CartItem],
        shipping_zone: str,
    ) -> Decimal:
        """
        Compute shipping cost for the given items and zone.

        Free shipping is applied when subtotal >= FREE_SHIPPING_THRESHOLD.
        Unknown zones default to the ``domestic`` rate.
        """
        subtotal = self.calculate_subtotal(items)
        if subtotal >= FREE_SHIPPING_THRESHOLD:
            self._logger.debug(
                "Subtotal %s qualifies for free shipping", subtotal
            )
            return Decimal("0.00")

        zone_config = SHIPPING_ZONES.get(
            shipping_zone, SHIPPING_ZONES["domestic"]
        )
        base_rate: Decimal = zone_config["base_rate"]
        per_kg: Decimal = zone_config["per_kg"]

        total_weight = sum(
            WEIGHT_PER_ITEM_KG * item.quantity for item in items
        )
        shipping_cost = base_rate + per_kg * total_weight
        return shipping_cost.quantize(Decimal("0.01"))

    def calculate_order_total(
        self,
        cart: Cart,
        tax_rate: float,
        shipping_zone: str,
    ) -> dict:
        """
        Build a full order total breakdown for *cart*.

        Returns a dict with keys: subtotal, tax, shipping, total, coupon_code.

        Note: discount savings are NOT deducted here — ``apply_bulk_discount``
        marks items but ``calculate_subtotal`` never reads
        ``item.applied_discount``.
        """
        subtotal = self.calculate_subtotal(cart.items)  # ← calls subtotal which ignores applied_discount
        tax = self.calculate_tax(subtotal, tax_rate)
        shipping = self.calculate_shipping(cart.items, shipping_zone)
        return {
            "subtotal": subtotal,
            "tax": tax,
            "shipping": shipping,
            "total": subtotal + tax + shipping,
            "coupon_code": cart.coupon_code,
            # Note: discount savings are NOT deducted here — apply_bulk_discount marks items
            # but calculate_subtotal never reads item.applied_discount
        }

    def get_line_total(self, item: CartItem) -> Decimal:
        """
        Compute the line total for a single item.

        Uses ``unit_price``; also ignores ``applied_discount``.
        """
        return item.quantity * item.unit_price  # also ignores applied_discount

    def apply_promotional_adjustments(
        self,
        base_total: Decimal,
        promotions: List[dict],
    ) -> Decimal:
        """
        Apply a list of explicit promotion dicts to *base_total*.

        Promotions are passed as arguments (different from item-level discounts)
        and are applied in order.  Each promotion dict may contain:

        - ``type``: ``"flat"`` | ``"percentage"`` | ``"cap"``
        - ``amount``: Decimal or float value
        - ``description``: human-readable label

        This handles promotion stacking logic independently of the discount
        system.
        """
        current_total = base_total
        for promo in promotions:
            promo_type = promo.get("type", "")
            amount = Decimal(str(promo.get("amount", "0")))

            if promo_type == "flat":
                current_total = max(Decimal("0.00"), current_total - amount)
            elif promo_type == "percentage":
                reduction = (current_total * amount / Decimal("100")).quantize(
                    Decimal("0.01")
                )
                current_total = max(Decimal("0.00"), current_total - reduction)
            elif promo_type == "cap":
                # Hard cap — if total exceeds the cap, reduce to cap
                current_total = min(current_total, amount)
            else:
                self._logger.warning(
                    "Unknown promotion type %r; skipping", promo_type
                )

        return current_total.quantize(Decimal("0.01"))

    # ------------------------------------------------------------------
    # Additional calculation helpers
    # ------------------------------------------------------------------

    def calculate_item_subtotal(self, item: CartItem) -> Decimal:
        """Return the subtotal for a single :class:`CartItem`."""
        return (item.quantity * item.unit_price).quantize(Decimal("0.01"))

    def calculate_discount_line(
        self,
        subtotal: Decimal,
        discount_amount: Decimal,
    ) -> Decimal:
        """
        Return the effective subtotal after subtracting *discount_amount*.

        Result is clamped to 0 to prevent negative totals.
        """
        return max(Decimal("0.00"), subtotal - discount_amount).quantize(
            Decimal("0.01")
        )

    def calculate_weighted_average_price(
        self, items: List[CartItem]
    ) -> Decimal:
        """
        Return the quantity-weighted average unit price across all items.

        Returns ``Decimal("0.00")`` for an empty list.
        """
        total_qty = sum(item.quantity for item in items)
        if total_qty == 0:
            return Decimal("0.00")
        total_value = sum(item.unit_price * item.quantity for item in items)
        return (total_value / total_qty).quantize(Decimal("0.0001"))

    def calculate_effective_tax_rate(
        self,
        subtotal: Decimal,
        tax_amount: Decimal,
    ) -> float:
        """
        Back-calculate the effective tax rate from a subtotal and tax amount.

        Returns 0.0 if subtotal is zero to avoid division by zero.
        """
        if subtotal == Decimal("0.00"):
            return 0.0
        return float((tax_amount / subtotal).quantize(Decimal("0.0001")))

    def calculate_order_total_with_discount(
        self,
        cart: Cart,
        discount_amount: Decimal,
        tax_rate: float,
        shipping_zone: str,
    ) -> dict:
        """
        Build an order total breakdown that explicitly deducts *discount_amount*.

        This is distinct from :meth:`calculate_order_total` — it accepts a
        pre-computed discount amount as an argument rather than reading
        ``item.applied_discount``, making the deduction explicit.
        """
        subtotal = self.calculate_subtotal(cart.items)
        discounted_subtotal = self.calculate_discount_line(subtotal, discount_amount)
        tax = self.calculate_tax(discounted_subtotal, tax_rate)
        shipping = self.calculate_shipping(cart.items, shipping_zone)
        total = discounted_subtotal + tax + shipping
        return {
            "subtotal": subtotal,
            "discount_amount": discount_amount,
            "discounted_subtotal": discounted_subtotal,
            "tax": tax,
            "shipping": shipping,
            "total": total,
            "coupon_code": cart.coupon_code,
        }

    def calculate_savings_percentage(
        self,
        original_total: Decimal,
        discounted_total: Decimal,
    ) -> float:
        """
        Return the percentage saving between *original_total* and *discounted_total*.

        Returns 0.0 if *original_total* is zero.
        """
        if original_total == Decimal("0.00"):
            return 0.0
        savings = original_total - discounted_total
        return float(
            (savings / original_total * Decimal("100")).quantize(Decimal("0.01"))
        )

    def estimate_order_totals_with_tax_breakdown(
        self,
        cart: Cart,
        tax_rates: Dict[str, float],
        shipping_zone: str,
    ) -> dict:
        """
        Produce a detailed tax breakdown when different item categories have
        different tax rates.

        Args:
            cart:          The cart to calculate totals for.
            tax_rates:     Mapping of category name -> rate (e.g. ``{"food": 0.05}``).
                           Items without a matching category use the ``"default"`` rate.
            shipping_zone: Shipping zone identifier.

        Returns:
            Dict with subtotal, per-category tax amounts, total tax, shipping,
            and grand total.
        """
        subtotal = self.calculate_subtotal(cart.items)
        shipping = self.calculate_shipping(cart.items, shipping_zone)
        default_rate = tax_rates.get("default", 0.0)

        total_tax = Decimal("0.00")
        tax_breakdown: Dict[str, Decimal] = {}

        # Without item-level category metadata we apply the default rate
        for category, rate in tax_rates.items():
            if category == "default":
                continue
            tax_breakdown[category] = Decimal("0.00")

        default_tax = self.calculate_tax(subtotal, default_rate)
        tax_breakdown["default"] = default_tax
        total_tax = default_tax

        return {
            "subtotal": subtotal,
            "tax_breakdown": {k: str(v) for k, v in tax_breakdown.items()},
            "total_tax": total_tax,
            "shipping": shipping,
            "total": subtotal + total_tax + shipping,
            "coupon_code": cart.coupon_code,
        }
