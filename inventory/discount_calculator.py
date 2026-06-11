"""
DiscountCalculator: standalone discount computation utilities.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

from .models import CartItem, Discount, DiscountType

logger = logging.getLogger(__name__)

_TWO_PLACES = Decimal("0.01")


def _quantize(value: Decimal) -> Decimal:
    """Round a Decimal to two decimal places using ROUND_HALF_UP."""
    return value.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)


class DiscountCalculator:
    """Collection of discount computation methods used across the checkout flow.

    Each method is deliberately stateless so that it can be called from any
    context (API handler, background job, etc.) without side effects.

    Args:
        discount_repository: Optional repository used by methods that need to
            look up or persist discount records (e.g. ``apply_coupon``).
    """

    def __init__(self, discount_repository: Any = None) -> None:
        self.discount_repository = discount_repository

    # ------------------------------------------------------------------
    # calculate_volume_discount
    # ------------------------------------------------------------------

    def calculate_volume_discount(
        self,
        unit_price: Decimal,
        quantity: int,
        tier_breaks: List[Tuple[int, float]],
    ) -> Decimal:
        """Return the total discounted line-item price for a volume purchase.

        ``tier_breaks`` is a list of ``(min_quantity, discount_fraction)``
        tuples.  The highest applicable tier is used (step-wise / waterfall).

        Example:
            ``tier_breaks = [(10, 0.05), (50, 0.12), (100, 0.20)]``
            A purchase of 60 units would use the 12 % tier.

        Args:
            unit_price: Base unit price before any volume discount.
            quantity: Number of units ordered.
            tier_breaks: Sorted or unsorted list of break points.

        Returns:
            Total price for the line item after applying the volume discount.
        """
        applicable_rate = 0.0
        for min_qty, rate in sorted(tier_breaks, key=lambda t: t[0]):
            if quantity >= min_qty:
                applicable_rate = rate

        discounted_unit = unit_price * Decimal(str(1.0 - applicable_rate))
        total = discounted_unit * quantity
        return _quantize(total)

    # ------------------------------------------------------------------
    # apply_coupon
    # ------------------------------------------------------------------

    def apply_coupon(
        self,
        subtotal: Decimal,
        coupon: Discount,
        customer_id: str,
    ) -> Tuple[Decimal, bool, str]:
        """Apply a pre-fetched coupon to a cart subtotal.

        Validates expiry, usage limit, and minimum order value.  Does NOT
        increment ``used_count`` — the caller is responsible for persisting
        that change.

        Args:
            subtotal: Cart subtotal before discount.
            coupon: A :class:`Discount` object (already fetched from the repo).
            customer_id: Used for audit logging.

        Returns:
            Tuple of ``(discount_amount, success, message)``.
        """
        now = datetime.now(tz=timezone.utc)

        # Expiry check
        if coupon.valid_until < now:
            msg = f"Coupon '{coupon.code}' expired on {coupon.valid_until.date()}."
            logger.debug(msg)
            return Decimal("0"), False, msg

        # Usage limit check
        if coupon.max_uses > 0 and coupon.used_count >= coupon.max_uses:
            msg = (
                f"Coupon '{coupon.code}' has been used {coupon.used_count} / "
                f"{coupon.max_uses} times."
            )
            logger.debug(msg)
            return Decimal("0"), False, msg

        # Minimum order check
        if subtotal < coupon.min_order_value:
            msg = (
                f"Subtotal {subtotal} is below the minimum order value "
                f"{coupon.min_order_value} for coupon '{coupon.code}'."
            )
            logger.debug(msg)
            return Decimal("0"), False, msg

        # Compute discount amount
        if coupon.type == DiscountType.PERCENTAGE:
            amount = _quantize(subtotal * coupon.value / Decimal("100"))
        elif coupon.type == DiscountType.FLAT:
            amount = _quantize(min(coupon.value, subtotal))
        elif coupon.type == DiscountType.BUY_X_GET_Y:
            # BUY_X_GET_Y handled separately; treat as zero here
            amount = Decimal("0")
        else:
            msg = f"Unsupported coupon type '{coupon.type}' for code '{coupon.code}'."
            return Decimal("0"), False, msg

        logger.info(
            "Coupon '%s' applied to customer %s: -$%s",
            coupon.code, customer_id, amount,
        )
        return amount, True, f"Coupon '{coupon.code}' applied: -{amount}."

    # ------------------------------------------------------------------
    # calculate_loyalty_discount
    # ------------------------------------------------------------------

    def calculate_loyalty_discount(
        self,
        customer_id: str,
        base_total: Decimal,
        membership_months: int,
    ) -> Decimal:
        """Return the loyalty discount amount based on membership duration.

        Loyalty tiers:
          - 6–11 months:  2 %
          - 12–23 months: 4 %
          - 24–35 months: 6 %
          - 36+ months:   8 %
          - < 6 months:   0 %

        The resulting discount is capped at $50.00.

        Args:
            customer_id: For logging purposes.
            base_total: Cart total before the loyalty discount.
            membership_months: How long the customer has been a member.

        Returns:
            Loyalty discount amount, capped at $50.00.
        """
        if membership_months >= 36:
            rate = Decimal("0.08")
        elif membership_months >= 24:
            rate = Decimal("0.06")
        elif membership_months >= 12:
            rate = Decimal("0.04")
        elif membership_months >= 6:
            rate = Decimal("0.02")
        else:
            rate = Decimal("0")

        if rate == Decimal("0"):
            logger.debug(
                "Customer %s has %d months membership — no loyalty discount.",
                customer_id, membership_months,
            )
            return Decimal("0")

        discount_amount = _quantize(base_total * rate)
        capped_amount = min(discount_amount, Decimal("50.00"))

        logger.debug(
            "Loyalty discount for customer %s (%d months): %.0f%% = $%s (cap $50).",
            customer_id, membership_months, float(rate * 100), capped_amount,
        )
        return capped_amount

    # ------------------------------------------------------------------
    # get_seasonal_discount_amount
    # ------------------------------------------------------------------

    def get_seasonal_discount_amount(
        self,
        subtotal: Decimal,
        discount_pct: float,
    ) -> Decimal:
        """Apply a seasonal discount percentage to a subtotal.

        Args:
            subtotal: Cart subtotal before seasonal discount.
            discount_pct: Discount as a percentage (e.g. 15.0 for 15 %).

        Returns:
            Discount amount (not the final price).
        """
        if discount_pct <= 0.0:
            return Decimal("0")

        rate = Decimal(str(discount_pct)) / Decimal("100")
        amount = _quantize(subtotal * rate)
        logger.debug("Seasonal discount (%.1f%%) on %s = %s.", discount_pct, subtotal, amount)
        return amount

    # ------------------------------------------------------------------
    # apply_first_time_buyer_discount
    # ------------------------------------------------------------------

    def apply_first_time_buyer_discount(
        self,
        subtotal: Decimal,
        is_first_order: bool,
    ) -> Decimal:
        """Apply a first-time buyer incentive.

        New customers receive 10 % off their first order, with a maximum
        discount of $20.00.

        Args:
            subtotal: Cart subtotal before first-order discount.
            is_first_order: True if this is the customer's first purchase.

        Returns:
            Discount amount (zero if not the first order).
        """
        if not is_first_order:
            return Decimal("0")

        raw_discount = _quantize(subtotal * Decimal("0.10"))
        discount_amount = min(raw_discount, Decimal("20.00"))
        logger.debug("First-time buyer discount applied: $%s.", discount_amount)
        return discount_amount

    # ------------------------------------------------------------------
    # calculate_bundle_savings
    # ------------------------------------------------------------------

    def calculate_bundle_savings(
        self,
        items: List[CartItem],
        bundle_rules: List[dict],
    ) -> Decimal:
        """Calculate total savings from bundle promotion rules.

        Each rule in ``bundle_rules`` is a plain dict with keys:
          - ``"min_items"``:     minimum total quantity to trigger the rule
          - ``"min_categories"``: minimum number of distinct categories
          - ``"discount_type"``: ``"percentage"`` or ``"flat"``
          - ``"discount_value"``: numeric discount value

        All matching rules contribute their discounts (additive).

        Args:
            items: Cart line items.
            bundle_rules: List of rule dicts.

        Returns:
            Total bundle savings amount.
        """
        subtotal = sum(
            item.product.base_price * item.quantity for item in items
        )
        total_quantity = sum(item.quantity for item in items)
        categories = {item.product.category for item in items}
        total_savings = Decimal("0")

        for rule in bundle_rules:
            min_items = rule.get("min_items", 0)
            min_categories = rule.get("min_categories", 0)
            discount_type = rule.get("discount_type", "percentage")
            discount_value = Decimal(str(rule.get("discount_value", 0)))

            if total_quantity < min_items:
                continue
            if len(categories) < min_categories:
                continue

            if discount_type == "percentage":
                saving = _quantize(subtotal * discount_value / Decimal("100"))
            elif discount_type == "flat":
                saving = _quantize(min(discount_value, subtotal))
            else:
                logger.warning("Unknown bundle discount_type '%s'; skipping.", discount_type)
                continue

            total_savings += saving

        return _quantize(total_savings)

    # ------------------------------------------------------------------
    # combine_discounts
    # ------------------------------------------------------------------

    def combine_discounts(
        self,
        discounts: List[Decimal],
        strategy: str = "additive",
    ) -> Decimal:
        """Combine a list of discount amounts using the specified strategy.

        Strategies:
          - ``"additive"``:      sum all discounts.
          - ``"best"``:          keep only the largest single discount.
          - ``"multiplicative"``: compound discounts (applied to a virtual
            $1.00 base so the result is a total discount fraction scaled back
            to the sum of inputs for compatibility).

        For ``"multiplicative"``, the method treats the list of discounts as
        fractions of a unit price.  The total combined discount returned is
        calculated as follows: each discount is converted to a rate by dividing
        by their sum (so they sum to 1.0 conceptually), then compounded.
        In practice this means the method returns the result of compounding the
        fractional reductions.

        Note: callers typically pass monetary discount amounts; for
        ``"multiplicative"`` the amounts are treated as rates relative to their
        total, which produces a conservative combined discount.

        Args:
            discounts: List of discount amounts (as :class:`Decimal`).
            strategy: One of ``"additive"``, ``"best"``, ``"multiplicative"``.

        Returns:
            Combined discount amount.
        """
        if not discounts:
            return Decimal("0")

        if strategy == "additive":
            return _quantize(sum(discounts, Decimal("0")))

        elif strategy == "best":
            return _quantize(max(discounts))

        elif strategy == "multiplicative":
            # Compound: treat each element as a fractional discount rate.
            # We compute the combined discount on a virtual base equal to
            # the sum of all discounts, then compound them multiplicatively.
            base = sum(discounts, Decimal("0"))
            if base == Decimal("0"):
                return Decimal("0")
            running = base
            for d in discounts:
                rate = d / base  # fraction of base
                running *= (Decimal("1") - rate)
            combined = base - running
            return _quantize(combined)

        else:
            logger.warning("Unknown combine_discounts strategy '%s'; defaulting to additive.", strategy)
            return _quantize(sum(discounts, Decimal("0")))

    # ------------------------------------------------------------------
    # validate_discount_eligibility
    # ------------------------------------------------------------------

    def validate_discount_eligibility(
        self,
        discount: Discount,
        cart_total: Decimal,
        customer_id: str,
    ) -> Tuple[bool, str]:
        """Check whether a discount is eligible for the current cart and customer.

        Validation checks (in order):
          1. Discount is not expired.
          2. Usage limit has not been reached.
          3. Cart total meets the minimum order value.

        Args:
            discount: The :class:`Discount` to validate.
            cart_total: Current order subtotal.
            customer_id: Customer identifier (for audit logging).

        Returns:
            Tuple of ``(is_eligible, reason)``.  ``reason`` is an empty
            string when eligible.
        """
        now = datetime.now(tz=timezone.utc)

        if discount.valid_until < now:
            return (
                False,
                f"Discount '{discount.code}' expired on {discount.valid_until.date()}.",
            )

        if discount.max_uses > 0 and discount.used_count >= discount.max_uses:
            return (
                False,
                f"Discount '{discount.code}' has reached its maximum use limit "
                f"({discount.max_uses}).",
            )

        if cart_total < discount.min_order_value:
            return (
                False,
                f"Cart total {cart_total} does not meet the minimum order value "
                f"{discount.min_order_value} for discount '{discount.code}'.",
            )

        logger.debug(
            "Discount '%s' is eligible for customer %s (cart total: %s).",
            discount.code, customer_id, cart_total,
        )
        return True, ""
