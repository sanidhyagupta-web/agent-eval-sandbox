"""
Pricing engine: tiered, dynamic, promotional, and bundle pricing logic.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

from .models import (
    BulkPricingRule,
    CartItem,
    CustomerTier,
    Discount,
    DiscountType,
    PricePoint,
    PricingStrategy,
    Product,
    PromotionRule,
)

logger = logging.getLogger(__name__)

_TWO_PLACES = Decimal("0.01")


def _quantize(value: Decimal) -> Decimal:
    """Round a Decimal to two decimal places using ROUND_HALF_UP."""
    return value.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------------------
# PricingEngine
# ---------------------------------------------------------------------------


class PricingEngine:
    """Central pricing orchestrator.

    Handles tier-based discounts, promotional codes, bundle rules, and
    dynamic stock/demand pricing.

    Args:
        price_repository: Any object with ``get_price_points(product_id)``
            returning ``List[PricePoint]`` and ``get_bulk_rules(product_id)``
            returning ``Optional[BulkPricingRule]``.
        discount_repository: Any object with ``get_discount(code: str)``
            returning ``Optional[Discount]`` and
            ``increment_used_count(discount_id: str)``.
        config: Optional engine-level configuration overrides.
    """

    def __init__(
        self,
        price_repository: Any,
        discount_repository: Any,
        config: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.price_repository = price_repository
        self.discount_repository = discount_repository
        self.config = config or {}
        self._tier_pricing = TierPricing(price_repository)

    # ------------------------------------------------------------------
    # calculate_unit_price
    # ------------------------------------------------------------------

    def calculate_unit_price(
        self,
        product: Product,
        quantity: int,
        customer_tier: CustomerTier,
    ) -> Decimal:
        """Return the effective unit price after tier and quantity adjustments.

        Tier discount schedule:
          - WHOLESALE:    qty >= 10 → 12 % off;  qty >= 50  → 18 % off
          - DISTRIBUTOR:  qty >= 25 → 22 % off;  qty >= 100 → 30 % off
          - ENTERPRISE:   always    → 35 % off
          - RETAIL:       no automatic tier discount

        Any matching :class:`PricePoint` override from the repository is
        applied *instead of* (not in addition to) the automatic schedule.

        Args:
            product: The product to price.
            quantity: Number of units being ordered.
            customer_tier: The buyer's tier.

        Returns:
            Quantized unit price as a :class:`Decimal`.
        """
        # First, check for an explicit price-point override
        override = self._tier_pricing.get_price_for_tier(
            product.id, customer_tier, quantity
        )
        if override is not None:
            return _quantize(override)

        base = product.base_price
        discount_rate = Decimal("0")

        if customer_tier == CustomerTier.WHOLESALE:
            if quantity >= 50:
                discount_rate = Decimal("0.18")
            elif quantity >= 10:
                discount_rate = Decimal("0.12")

        elif customer_tier == CustomerTier.DISTRIBUTOR:
            if quantity >= 100:
                discount_rate = Decimal("0.30")
            elif quantity >= 25:
                discount_rate = Decimal("0.22")

        elif customer_tier == CustomerTier.ENTERPRISE:
            discount_rate = Decimal("0.35")

        unit_price = base * (Decimal("1") - discount_rate)
        return _quantize(unit_price)

    # ------------------------------------------------------------------
    # apply_promotional_price
    # ------------------------------------------------------------------

    def apply_promotional_price(
        self,
        product: Product,
        promo_codes: List[str],
        cart_total: Decimal,
    ) -> Tuple[Decimal, List[str]]:
        """Validate and apply promotional codes to ``product.base_price``.

        Rules:
          1. A code is valid when: not expired, used_count < max_uses (or
             max_uses == 0 meaning unlimited), and cart_total >=
             min_order_value.
          2. Among valid codes, stackable ones are all applied (sorted by
             descending value); non-stackable ones: only the best single
             discount is applied.
          3. Stackable and non-stackable sets are combined: the best
             non-stackable is kept, plus all stackable; the set that gives
             the largest total discount wins if there is a conflict.

        Args:
            product: Product whose price will be discounted.
            promo_codes: List of raw coupon code strings.
            cart_total: Current order subtotal (used for min_order_value check).

        Returns:
            Tuple of (final_unit_price, list_of_applied_codes).
        """
        now = datetime.now(tz=timezone.utc)
        valid_stackable: List[Discount] = []
        valid_non_stackable: List[Discount] = []

        for code in promo_codes:
            discount = self.discount_repository.get_discount(code)
            if discount is None:
                logger.debug("Promo code %r not found.", code)
                continue
            # Check expiry
            if discount.valid_until < now:
                logger.debug("Promo code %r expired at %s.", code, discount.valid_until)
                continue
            # Check usage limit
            if discount.max_uses > 0 and discount.used_count >= discount.max_uses:
                logger.debug("Promo code %r exhausted (%d/%d).", code, discount.used_count, discount.max_uses)
                continue
            # Check minimum order
            if cart_total < discount.min_order_value:
                logger.debug(
                    "Cart total %s below minimum %s for code %r.",
                    cart_total, discount.min_order_value, code,
                )
                continue

            if discount.stackable:
                valid_stackable.append(discount)
            else:
                valid_non_stackable.append(discount)

        # Sort stackable discounts by descending face value
        valid_stackable.sort(key=lambda d: d.value, reverse=True)

        def _compute_discount_amount(discount: Discount, price: Decimal) -> Decimal:
            if discount.type == DiscountType.PERCENTAGE:
                return price * (discount.value / Decimal("100"))
            elif discount.type == DiscountType.FLAT:
                return min(discount.value, price)
            return Decimal("0")

        # Apply all stackable discounts sequentially
        price_after_stackable = product.base_price
        stackable_applied: List[str] = []
        for d in valid_stackable:
            reduction = _compute_discount_amount(d, price_after_stackable)
            price_after_stackable = max(Decimal("0"), price_after_stackable - reduction)
            stackable_applied.append(d.code)

        # Pick best non-stackable
        best_non_stackable: Optional[Discount] = None
        if valid_non_stackable:
            best_non_stackable = max(
                valid_non_stackable,
                key=lambda d: _compute_discount_amount(d, product.base_price),
            )

        # Build two candidate final prices and pick the lower one
        # Candidate A: stackable only
        price_a = price_after_stackable
        codes_a = stackable_applied

        # Candidate B: best non-stackable only
        if best_non_stackable is not None:
            reduction_b = _compute_discount_amount(best_non_stackable, product.base_price)
            price_b = max(Decimal("0"), product.base_price - reduction_b)
            codes_b = [best_non_stackable.code]
        else:
            price_b = product.base_price
            codes_b = []

        if price_a <= price_b:
            final_price = price_a
            applied_codes = codes_a
        else:
            final_price = price_b
            applied_codes = codes_b

        return _quantize(final_price), applied_codes

    # ------------------------------------------------------------------
    # get_bundle_price
    # ------------------------------------------------------------------

    def get_bundle_price(
        self,
        items: List[CartItem],
        bundle_rules: List[PromotionRule],
    ) -> Decimal:
        """Calculate the total cart price after evaluating bundle promotion rules.

        Rules are evaluated in the order supplied.  When two rules conflict
        (both apply to the same items), the one giving the higher discount
        value wins.  Each rule supports ``action_type`` of either
        ``"PERCENTAGE_OFF"`` or ``"FLAT_OFF"``.

        Args:
            items: Line items currently in the cart.
            bundle_rules: Ordered list of :class:`PromotionRule` objects.

        Returns:
            Quantized total price after the best-discount rule is applied.
        """
        # Compute raw subtotal
        subtotal = sum(
            item.product.base_price * item.quantity for item in items
        )

        # Evaluate each applicable rule
        best_discount = Decimal("0")
        for rule in bundle_rules:
            # Evaluate condition against the cart
            applicable = self._evaluate_rule_condition(rule, items, subtotal)
            if not applicable:
                continue

            if rule.action_type == "PERCENTAGE_OFF":
                discount_amount = subtotal * (rule.action_value / Decimal("100"))
            elif rule.action_type == "FLAT_OFF":
                discount_amount = rule.action_value
            else:
                logger.warning("Unknown bundle action_type %r; skipping.", rule.action_type)
                continue

            discount_amount = min(discount_amount, subtotal)
            if discount_amount > best_discount:
                best_discount = discount_amount

        return _quantize(subtotal - best_discount)

    def _evaluate_rule_condition(
        self,
        rule: PromotionRule,
        items: List[CartItem],
        cart_total: Decimal,
    ) -> bool:
        """Return True if the rule's condition is satisfied by the current cart."""
        field = rule.condition_field
        operator = rule.condition_operator
        threshold = rule.condition_value

        if field == "cart_total":
            actual: Any = float(cart_total)
        elif field == "item_count":
            actual = sum(item.quantity for item in items)
        elif field == "category":
            # condition_value should be a category string; operator should be "=="
            actual = {item.product.category for item in items}
        else:
            logger.debug("Unknown condition_field %r; rule skipped.", field)
            return False

        if operator == ">":
            return actual > threshold
        elif operator == ">=":
            return actual >= threshold
        elif operator == "<":
            return actual < threshold
        elif operator == "<=":
            return actual <= threshold
        elif operator == "==":
            if isinstance(actual, set):
                return str(threshold) in actual
            return actual == threshold
        elif operator == "in":
            return actual in threshold
        return False

    # ------------------------------------------------------------------
    # calculate_dynamic_price
    # ------------------------------------------------------------------

    def calculate_dynamic_price(
        self,
        product: Product,
        demand_score: float,
        stock_level: int,
    ) -> Decimal:
        """Compute a dynamically adjusted price based on demand and stock.

        Stock surcharges:
          - stock < 10:      +10 %
          - 10 <= stock <= 30: +5 %
          - stock > 200:     -5 %

        Demand adjustments (applied after stock adjustment):
          - demand_score > 0.85: +8 %
          - demand_score < 0.20: -10 %

        The result is clamped to ``[cost_price * 1.05, base_price * 2.0]``.

        Args:
            product: Product to price.
            demand_score: Float in ``[0.0, 1.0]``; higher == more demand.
            stock_level: Current on-hand stock quantity.

        Returns:
            Dynamically adjusted and clamped unit price.
        """
        price = product.base_price

        # Stock-level adjustment
        if stock_level < 10:
            price *= Decimal("1.10")
        elif stock_level <= 30:
            price *= Decimal("1.05")
        elif stock_level > 200:
            price *= Decimal("0.95")

        # Demand-score adjustment
        if demand_score > 0.85:
            price *= Decimal("1.08")
        elif demand_score < 0.20:
            price *= Decimal("0.90")

        # Clamp to valid range
        lower_bound = product.cost_price * Decimal("1.05")
        upper_bound = product.base_price * Decimal("2.0")
        price = max(lower_bound, min(price, upper_bound))

        return _quantize(price)

    # ------------------------------------------------------------------
    # get_margin
    # ------------------------------------------------------------------

    def get_margin(self, product: Product, sale_price: Decimal) -> float:
        """Return gross margin as a percentage.

        Args:
            product: Product with a known cost_price.
            sale_price: The price the product was or will be sold at.

        Returns:
            Margin percentage (e.g. 25.0 for 25 %).  Returns 0.0 if
            ``sale_price`` is zero or negative to avoid division by zero.
        """
        if sale_price <= Decimal("0"):
            return 0.0
        margin = (sale_price - product.cost_price) / sale_price * Decimal("100")
        return float(margin)

    # ------------------------------------------------------------------
    # validate_pricing_rules
    # ------------------------------------------------------------------

    def validate_pricing_rules(self, rules: List[PromotionRule]) -> List[str]:
        """Check a list of promotion rules for logical conflicts or errors.

        Checks performed:
          - Duplicate rule names.
          - Negative or zero action_value (discounts must be positive).
          - Unknown action_type strings.
          - Percentage values > 100.
          - Rules with identical conditions (potential conflicts).

        Args:
            rules: Rules to validate.

        Returns:
            A list of human-readable error/conflict descriptions.  An empty
            list means no issues were found.
        """
        errors: List[str] = []
        seen_names: Dict[str, int] = {}
        condition_fingerprints: Dict[str, str] = {}

        for idx, rule in enumerate(rules):
            # Check duplicate names
            if rule.name in seen_names:
                errors.append(
                    f"Rule '{rule.name}' (index {idx}) duplicates rule at index "
                    f"{seen_names[rule.name]}."
                )
            else:
                seen_names[rule.name] = idx

            # Check action_value is positive
            if rule.action_value <= Decimal("0"):
                errors.append(
                    f"Rule '{rule.name}': action_value {rule.action_value} must be > 0."
                )

            # Check known action types
            known_action_types = {"PERCENTAGE_OFF", "FLAT_OFF"}
            if rule.action_type not in known_action_types:
                errors.append(
                    f"Rule '{rule.name}': unknown action_type '{rule.action_type}'. "
                    f"Expected one of {sorted(known_action_types)}."
                )

            # Check percentage does not exceed 100
            if rule.action_type == "PERCENTAGE_OFF" and rule.action_value > Decimal("100"):
                errors.append(
                    f"Rule '{rule.name}': PERCENTAGE_OFF value {rule.action_value} "
                    f"exceeds 100 %."
                )

            # Detect identical conditions (conflicts)
            fingerprint = (
                f"{rule.condition_field}:{rule.condition_operator}:{rule.condition_value}"
            )
            if fingerprint in condition_fingerprints:
                errors.append(
                    f"Rule '{rule.name}' has the same condition as rule "
                    f"'{condition_fingerprints[fingerprint]}' — possible conflict."
                )
            else:
                condition_fingerprints[fingerprint] = rule.name

        return errors


# ---------------------------------------------------------------------------
# TierPricing
# ---------------------------------------------------------------------------


class TierPricing:
    """Utility class for tier-based and volume-discount price lookups.

    Args:
        price_repository: Provides ``get_price_points(product_id)`` and
            ``get_order_history_value(customer_id)``.
    """

    def __init__(self, price_repository: Any) -> None:
        self.price_repository = price_repository

    def get_price_for_tier(
        self,
        product_id: str,
        tier: CustomerTier,
        quantity: int,
    ) -> Optional[Decimal]:
        """Look up a negotiated PricePoint for the given tier and quantity.

        Selects the price point with the highest ``min_quantity`` that does
        not exceed ``quantity``, with matching tier and a current effective
        date.

        Args:
            product_id: Product to look up.
            tier: Customer tier.
            quantity: Requested order quantity.

        Returns:
            Overriding unit price or ``None`` if no applicable price point
            exists.
        """
        today = datetime.now(tz=timezone.utc).date()
        price_points: List[PricePoint] = self.price_repository.get_price_points(product_id)

        applicable = [
            pp for pp in price_points
            if pp.tier == tier
            and pp.min_quantity <= quantity
            and pp.effective_from <= today
            and (pp.effective_until is None or pp.effective_until >= today)
        ]

        if not applicable:
            return None

        # Best match: highest min_quantity threshold (most specific)
        best = max(applicable, key=lambda pp: pp.min_quantity)
        return best.unit_price

    def get_volume_discount_rate(
        self,
        quantity: int,
        breaks: List[Tuple[int, Decimal]],
    ) -> Decimal:
        """Return the applicable volume discount rate for a given quantity.

        ``breaks`` is a list of ``(min_quantity, discount_rate)`` tuples
        sorted in ascending order of min_quantity, e.g.:
        ``[(10, Decimal('0.05')), (50, Decimal('0.12')), (100, Decimal('0.20'))]``

        The method applies a step-wise (waterfall) lookup: the last break
        whose ``min_quantity <= quantity`` wins.

        Args:
            quantity: Number of units ordered.
            breaks: Sorted list of quantity-break tuples.

        Returns:
            Discount rate as a fraction (0.0 if quantity is below all breaks).
        """
        applicable_rate = Decimal("0")
        for min_qty, rate in sorted(breaks, key=lambda b: b[0]):
            if quantity >= min_qty:
                applicable_rate = rate
        return applicable_rate

    def apply_loyalty_discount(
        self,
        base_price: Decimal,
        customer_id: str,
        order_history_value: Decimal,
    ) -> Decimal:
        """Apply an incremental loyalty discount based on lifetime order value.

        Loyalty tiers:
          - lifetime spend > $100 000 → additional 12 % off
          - lifetime spend > $50 000  → additional  7 % off
          - lifetime spend > $10 000  → additional  3 % off
          - otherwise                 → no additional discount

        Args:
            base_price: Price before loyalty discount.
            customer_id: Customer identifier (for logging).
            order_history_value: Total lifetime spend of the customer.

        Returns:
            Price after loyalty discount, quantized to two decimal places.
        """
        if order_history_value > Decimal("100000"):
            loyalty_rate = Decimal("0.12")
        elif order_history_value > Decimal("50000"):
            loyalty_rate = Decimal("0.07")
        elif order_history_value > Decimal("10000"):
            loyalty_rate = Decimal("0.03")
        else:
            loyalty_rate = Decimal("0")

        if loyalty_rate > Decimal("0"):
            logger.debug(
                "Applying %.0f%% loyalty discount for customer %s.",
                float(loyalty_rate * 100),
                customer_id,
            )

        discounted = base_price * (Decimal("1") - loyalty_rate)
        return _quantize(discounted)


# ---------------------------------------------------------------------------
# BulkDiscountCalculator
# ---------------------------------------------------------------------------


class BulkDiscountCalculator:
    """Calculator for bulk-quantity and BOGO (buy-X-get-Y) discounts."""

    # Category-specific discount schedule:
    # { category: [(min_qty, rate_fraction), ...] }
    _CATEGORY_SCHEDULES: Dict[str, List[Tuple[int, float]]] = {
        "ELECTRONICS": [(5, 0.05), (20, 0.10)],
        "CLOTHING": [(10, 0.08), (30, 0.15)],
        "BOOKS": [(5, 0.10), (15, 0.20)],
    }
    _DEFAULT_SCHEDULE: List[Tuple[int, float]] = [(10, 0.05), (30, 0.10)]

    def get_bulk_discount(self, quantity: int, category: str) -> float:
        """Return the bulk discount rate (as a fraction) for the given category.

        Category schedules:
          - ELECTRONICS: 5 % at 5+, 10 % at 20+
          - CLOTHING:    8 % at 10+, 15 % at 30+
          - BOOKS:       10 % at 5+,  20 % at 15+
          - Default:     5 % at 10+,  10 % at 30+

        Args:
            quantity: Number of units ordered.
            category: Product category string (case-sensitive).

        Returns:
            Discount rate as a fraction (e.g. 0.10 for 10 %).
        """
        schedule = self._CATEGORY_SCHEDULES.get(category, self._DEFAULT_SCHEDULE)
        applicable_rate = 0.0
        for min_qty, rate in sorted(schedule, key=lambda x: x[0]):
            if quantity >= min_qty:
                applicable_rate = rate
        return applicable_rate

    def stack_discounts(
        self,
        discounts: List[Tuple[str, float]],
        original_price: Decimal,
        ceiling_pct: float = 40.0,
    ) -> Decimal:
        """Apply multiple discounts multiplicatively and enforce a ceiling.

        Each discount is applied to the *running* price (compounding), not to
        the original price.  After all discounts are applied the total
        percentage reduction is compared to ``ceiling_pct``; if it exceeds
        the ceiling, the final price is clamped so that the total reduction
        equals exactly ``ceiling_pct``.

        Args:
            discounts: List of ``(label, rate_fraction)`` tuples.
            original_price: Starting price before any discounts.
            ceiling_pct: Maximum total percentage reduction allowed (0–100).

        Returns:
            Final price after discounts and ceiling enforcement.
        """
        running_price = original_price
        for _label, rate in discounts:
            running_price *= Decimal(str(1.0 - rate))

        # Enforce ceiling
        max_reduction = Decimal(str(ceiling_pct / 100.0)) * original_price
        min_allowed_price = original_price - max_reduction
        if running_price < min_allowed_price:
            running_price = min_allowed_price

        return _quantize(running_price)

    def calculate_buy_x_get_y(
        self,
        items: List[CartItem],
        rule_buy: int,
        rule_get: int,
    ) -> Decimal:
        """Calculate the total discount amount for a buy-X-get-Y promotion.

        For every group of ``rule_buy + rule_get`` units, the ``rule_get``
        cheapest units in that group are discounted 100 % (i.e. given free).
        The calculation is per-line-item and across mixed items in the cart
        sorted by ascending unit price (cheapest items are the free ones).

        Args:
            items: Cart line items.
            rule_buy: Number of units the customer must buy.
            rule_get: Number of units the customer gets for free.

        Returns:
            Total discount amount as a :class:`Decimal`.
        """
        if rule_buy <= 0 or rule_get <= 0:
            return Decimal("0")

        # Expand all items into individual unit prices sorted cheapest first
        unit_prices: List[Decimal] = []
        for item in items:
            unit_prices.extend([item.product.base_price] * item.quantity)
        unit_prices.sort()

        group_size = rule_buy + rule_get
        total_discount = Decimal("0")
        idx = 0
        while idx + group_size <= len(unit_prices):
            # Within a group, the rule_get cheapest units are free.
            # Since the list is sorted ascending, the first rule_get are cheapest.
            group = unit_prices[idx: idx + group_size]
            for free_price in group[:rule_get]:
                total_discount += free_price
            idx += group_size

        return _quantize(total_discount)


# ---------------------------------------------------------------------------
# PromotionalPricingEngine
# ---------------------------------------------------------------------------


class PromotionalPricingEngine:
    """Handles coupon codes, seasonal discounts, and flash sales.

    Args:
        discount_repository: Provides ``get_discount(code)`` and
            ``increment_used_count(discount_id)``.
    """

    def __init__(self, discount_repository: Any) -> None:
        self.discount_repository = discount_repository

    def apply_coupon_code(
        self,
        cart_total: Decimal,
        coupon_code: str,
        customer_id: str,
    ) -> Tuple[Decimal, str]:
        """Validate and apply a coupon code to the cart total.

        Validation checks:
          1. Code exists.
          2. Not expired (``valid_until`` in the future).
          3. Usage limit not exceeded (``max_uses == 0`` means unlimited).
          4. Cart total meets ``min_order_value``.

        On success, ``used_count`` is incremented via the repository.

        Args:
            cart_total: Current order subtotal before discount.
            coupon_code: Raw coupon string provided by the customer.
            customer_id: Customer identifier (for audit purposes).

        Returns:
            Tuple of ``(discount_amount, message)``.  ``discount_amount`` is
            zero if the coupon is invalid; ``message`` explains the outcome.
        """
        discount = self.discount_repository.get_discount(coupon_code)
        if discount is None:
            return Decimal("0"), f"Coupon code '{coupon_code}' does not exist."

        now = datetime.now(tz=timezone.utc)
        if discount.valid_until < now:
            return Decimal("0"), f"Coupon '{coupon_code}' expired on {discount.valid_until.date()}."

        if discount.max_uses > 0 and discount.used_count >= discount.max_uses:
            return (
                Decimal("0"),
                f"Coupon '{coupon_code}' has reached its maximum use limit ({discount.max_uses}).",
            )

        if cart_total < discount.min_order_value:
            return (
                Decimal("0"),
                f"Cart total {cart_total} is below the minimum order value "
                f"{discount.min_order_value} required for coupon '{coupon_code}'.",
            )

        # Calculate discount amount
        if discount.type == DiscountType.PERCENTAGE:
            discount_amount = _quantize(cart_total * discount.value / Decimal("100"))
        elif discount.type == DiscountType.FLAT:
            discount_amount = _quantize(min(discount.value, cart_total))
        else:
            return Decimal("0"), f"Unsupported discount type {discount.type} for coupon '{coupon_code}'."

        # Increment usage counter
        self.discount_repository.increment_used_count(discount.id)
        logger.info(
            "Coupon '%s' applied for customer %s: discount amount = %s.",
            coupon_code, customer_id, discount_amount,
        )

        return discount_amount, f"Coupon '{coupon_code}' applied successfully. Discount: {discount_amount}."

    def calculate_seasonal_discount(
        self,
        product: Product,
        current_date: "date",
    ) -> float:
        """Return the seasonal discount rate for the given date.

        Seasonal schedule:
          - Nov 15 – Nov 30: 15 % off
          - Dec  1 – Dec 26: 10 % off
          - Jan  1 – Jan 15: 20 % off
          - All other dates:  0 % off

        Args:
            product: Product (reserved for future category-specific overrides).
            current_date: The date to evaluate.

        Returns:
            Discount rate as a float fraction (e.g. 0.15 for 15 %).
        """
        month = current_date.month
        day = current_date.day

        if month == 11 and 15 <= day <= 30:
            return 0.15
        elif month == 12 and 1 <= day <= 26:
            return 0.10
        elif month == 1 and 1 <= day <= 15:
            return 0.20
        return 0.0

    def get_flash_sale_price(
        self,
        product: Product,
        sale_start: datetime,
        sale_end: datetime,
        discount_pct: float,
    ) -> Optional[Decimal]:
        """Return the flash-sale price if the sale is currently active.

        Args:
            product: Product to discount.
            sale_start: Datetime when the flash sale begins (UTC-aware).
            sale_end: Datetime when the flash sale ends (UTC-aware).
            discount_pct: Discount percentage (e.g. 25.0 for 25 % off).

        Returns:
            Discounted price if the current UTC time is within
            ``[sale_start, sale_end]``; otherwise ``None``.
        """
        now = datetime.now(tz=timezone.utc)

        # Ensure comparison works regardless of tzinfo on the inputs
        if sale_start.tzinfo is None:
            sale_start = sale_start.replace(tzinfo=timezone.utc)
        if sale_end.tzinfo is None:
            sale_end = sale_end.replace(tzinfo=timezone.utc)

        if not (sale_start <= now <= sale_end):
            return None

        rate = Decimal(str(discount_pct)) / Decimal("100")
        sale_price = product.base_price * (Decimal("1") - rate)
        # Ensure we never sell below cost
        sale_price = max(sale_price, product.cost_price * Decimal("1.01"))
        return _quantize(sale_price)
