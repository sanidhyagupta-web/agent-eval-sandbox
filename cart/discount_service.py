"""
Discount service — loads, validates, and calculates bulk discount amounts.

This is pre-existing code that handles discount management independently
of the cart service.
"""
from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from typing import List, Optional, Protocol, Tuple

from .models import (
    BulkDiscount,
    Cart,
    CartItem,
    DiscountApplication,
    DiscountExpiredException,
    DiscountNotFoundException,
    DiscountType,
    MaxUsesExceededException,
    MinQuantityNotMetException,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Storage protocols
# ---------------------------------------------------------------------------

class DiscountStore(Protocol):
    """Abstract read/write interface for discount persistence."""

    def get(self, code: str) -> Optional[BulkDiscount]:
        """Return the discount with *code* or ``None`` if absent."""
        ...

    def save(self, discount: BulkDiscount) -> None:
        """Persist a discount rule."""
        ...

    def list_active(self, as_of: Optional[datetime] = None) -> List[BulkDiscount]:
        """Return all discounts that are valid at *as_of* (defaults to now)."""
        ...


class UsageStore(Protocol):
    """Tracks how many times each discount has been used per order."""

    def get_usage_count(self, discount_code: str, cart_id: str) -> int:
        """Return the number of times *discount_code* has been used in *cart_id*."""
        ...

    def record_usage(self, discount_code: str, cart_id: str) -> None:
        """Increment the usage counter for *discount_code* in *cart_id*."""
        ...


# ---------------------------------------------------------------------------
# DiscountService
# ---------------------------------------------------------------------------

class DiscountService:
    """
    Manages the full lifecycle of bulk discount codes:
    loading, validation, amount calculation, and usage recording.
    """

    def __init__(
        self,
        discount_store: DiscountStore,
        cart_store: object,  # CartStore — avoid circular import
        usage_store: Optional[UsageStore] = None,
    ) -> None:
        self._discount_store = discount_store
        self._cart_store = cart_store
        self._usage_store = usage_store
        self._logger = logging.getLogger(self.__class__.__name__)

    # ------------------------------------------------------------------
    # Core CRUD helpers
    # ------------------------------------------------------------------

    def get_discount(self, code: str) -> BulkDiscount:
        """
        Load a discount by its code.

        Raises:
            DiscountNotFoundException: if no discount with *code* exists.
        """
        discount = self._discount_store.get(code)
        if discount is None:
            raise DiscountNotFoundException(code)
        self._logger.debug("Loaded discount %r (type=%s)", code, discount.discount_type)
        return discount

    def create_discount(self, discount: BulkDiscount) -> BulkDiscount:
        """Persist a new discount rule and return it."""
        self._discount_store.save(discount)
        self._logger.info("Created discount %r", discount.code)
        return discount

    def deactivate_discount(self, code: str) -> None:
        """
        Expire a discount immediately by setting its *valid_until* to now.

        Raises:
            DiscountNotFoundException: if no discount with *code* exists.
        """
        discount = self.get_discount(code)
        discount.valid_until = datetime.utcnow()
        self._discount_store.save(discount)
        self._logger.info("Deactivated discount %r", code)

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def validate_discount(
        self,
        discount: BulkDiscount,
        cart: Cart,
    ) -> Tuple[bool, str]:
        """
        Validate whether *discount* can be applied to *cart*.

        Returns:
            A ``(is_valid, reason)`` tuple.  When *is_valid* is ``False``,
            *reason* contains a human-readable explanation.

        Checks performed (in order):
        1. Expiry — ``valid_until`` must be in the future.
        2. Minimum quantity — total cart quantity >= ``min_quantity``.
        3. Per-order usage cap — current usage < ``max_uses_per_order``.
        """
        # 1. Expiry check
        if datetime.utcnow() > discount.valid_until:
            reason = (
                f"Discount {discount.code!r} expired at "
                f"{discount.valid_until.isoformat()}"
            )
            self._logger.warning(reason)
            return False, reason

        # 2. Minimum quantity check
        total_qty = cart.total_quantity
        if total_qty < discount.min_quantity:
            reason = (
                f"Minimum quantity of {discount.min_quantity} not met "
                f"(cart has {total_qty} items)"
            )
            self._logger.debug(reason)
            return False, reason

        # 3. Per-order usage cap
        if self._usage_store is not None:
            current_uses = self._usage_store.get_usage_count(discount.code, cart.id)
            if current_uses >= discount.max_uses_per_order:
                reason = (
                    f"Discount {discount.code!r} already used {current_uses} "
                    f"time(s) in this order (max {discount.max_uses_per_order})"
                )
                self._logger.debug(reason)
                return False, reason

        return True, ""

    def validate_discount_or_raise(
        self,
        discount: BulkDiscount,
        cart: Cart,
    ) -> None:
        """
        Like :meth:`validate_discount` but raises a typed exception on failure.

        Raises:
            DiscountExpiredException: if the discount has expired.
            MinQuantityNotMetException: if the cart quantity is too low.
            MaxUsesExceededException: if the per-order usage cap is reached.
        """
        now = datetime.utcnow()
        if now > discount.valid_until:
            raise DiscountExpiredException(discount.code, discount.valid_until)

        total_qty = cart.total_quantity
        if total_qty < discount.min_quantity:
            raise MinQuantityNotMetException(
                discount.code, discount.min_quantity, total_qty
            )

        if self._usage_store is not None:
            current_uses = self._usage_store.get_usage_count(discount.code, cart.id)
            if current_uses >= discount.max_uses_per_order:
                raise MaxUsesExceededException(discount.code, discount.max_uses_per_order)

    # ------------------------------------------------------------------
    # Amount calculation
    # ------------------------------------------------------------------

    def calculate_discount_amount(
        self,
        discount: BulkDiscount,
        cart: Cart,
    ) -> Decimal:
        """
        Compute the total monetary saving from applying *discount* to *cart*.

        Dispatch:
        - ``PERCENTAGE``  → sum percentage reduction across eligible items.
        - ``FLAT``        → fixed amount, capped at cart subtotal.
        - ``BUY_X_GET_Y`` → free-unit value based on buy/get quantities.
        - ``BULK_VOLUME`` → tiered percentage based on total quantity.

        Returns:
            Decimal saving amount (>= 0), quantized to 2 decimal places.
        """
        dtype = discount.discount_type

        if dtype == DiscountType.PERCENTAGE:
            return self._calc_percentage(discount, cart)
        elif dtype == DiscountType.FLAT:
            return self._calc_flat(discount, cart)
        elif dtype == DiscountType.BUY_X_GET_Y:
            return self._calc_buy_x_get_y(discount, cart)
        elif dtype == DiscountType.BULK_VOLUME:
            return self._calc_bulk_volume(discount, cart)
        else:
            self._logger.error("Unknown discount type: %s", dtype)
            return Decimal("0.00")

    def _calc_percentage(self, discount: BulkDiscount, cart: Cart) -> Decimal:
        """Sum (unit_price * quantity * discount_pct / 100) for eligible items."""
        total = Decimal("0.00")
        pct = Decimal(str(discount.discount_pct)) / Decimal("100")
        for item in cart.items:
            if self._item_is_eligible(item, discount):
                total += item.unit_price * item.quantity * pct
        return total.quantize(Decimal("0.01"))

    def _calc_flat(self, discount: BulkDiscount, cart: Cart) -> Decimal:
        """Return flat_amount capped at cart subtotal."""
        subtotal = sum(
            (item.unit_price * item.quantity for item in cart.items),
            Decimal("0.00"),
        )
        amount = min(discount.flat_amount, subtotal)
        return amount.quantize(Decimal("0.01"))

    def _calc_buy_x_get_y(self, discount: BulkDiscount, cart: Cart) -> Decimal:
        """
        For every *buy_x_quantity* units purchased, *get_y_quantity* units are free.
        Free unit value = cheapest eligible unit_price.
        """
        if discount.buy_x_quantity <= 0:
            return Decimal("0.00")

        eligible_items = [
            item for item in cart.items if self._item_is_eligible(item, discount)
        ]
        if not eligible_items:
            return Decimal("0.00")

        total_eligible_qty = sum(item.quantity for item in eligible_items)
        bundle_size = discount.buy_x_quantity + discount.get_y_quantity
        complete_bundles = total_eligible_qty // bundle_size
        free_units = complete_bundles * discount.get_y_quantity

        # Use the cheapest unit price for free-unit valuation
        cheapest_price = min(item.unit_price for item in eligible_items)
        savings = cheapest_price * free_units
        return savings.quantize(Decimal("0.01"))

    def _calc_bulk_volume(self, discount: BulkDiscount, cart: Cart) -> Decimal:
        """
        Apply the highest matching tier percentage to all eligible items.

        Tiers format: [{"min_qty": int, "max_qty": int|None, "pct": float}, ...]
        Tiers should be ordered from lowest to highest min_qty.
        """
        total_qty = cart.total_quantity
        applicable_pct: Optional[float] = None

        for tier in discount.volume_tiers:
            min_qty = tier.get("min_qty", 0)
            max_qty = tier.get("max_qty")
            if total_qty >= min_qty:
                if max_qty is None or total_qty <= max_qty:
                    applicable_pct = tier.get("pct", discount.discount_pct)

        if applicable_pct is None:
            # Fall back to the top-level discount_pct
            applicable_pct = discount.discount_pct

        pct = Decimal(str(applicable_pct)) / Decimal("100")
        total = Decimal("0.00")
        for item in cart.items:
            if self._item_is_eligible(item, discount):
                total += item.unit_price * item.quantity * pct
        return total.quantize(Decimal("0.01"))

    # ------------------------------------------------------------------
    # Eligibility helpers
    # ------------------------------------------------------------------

    def _item_is_eligible(self, item: CartItem, discount: BulkDiscount) -> bool:
        """
        Return ``True`` if *item* qualifies for *discount*.

        An item is eligible when:
        - ``eligible_skus`` is empty (discount applies to everything), OR
        - The item's SKU appears in ``eligible_skus``.
        """
        if not discount.eligible_skus:
            return True
        return item.sku in discount.eligible_skus

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------

    def list_applicable_discounts(self, cart: Cart) -> List[BulkDiscount]:
        """
        Return every currently-active discount that passes validation for *cart*.

        Only discounts where :meth:`validate_discount` returns ``(True, ...)``
        are included.
        """
        now = datetime.utcnow()
        active_discounts = self._discount_store.list_active(as_of=now)
        applicable: List[BulkDiscount] = []

        for discount in active_discounts:
            valid, _ = self.validate_discount(discount, cart)
            if valid:
                applicable.append(discount)

        self._logger.debug(
            "Found %d applicable discount(s) for cart %r",
            len(applicable),
            cart.id,
        )
        return applicable

    def get_best_discount(self, cart: Cart) -> Optional[BulkDiscount]:
        """
        Return the single discount that provides the largest saving for *cart*,
        or ``None`` if no discounts are applicable.
        """
        candidates = self.list_applicable_discounts(cart)
        if not candidates:
            return None

        return max(
            candidates,
            key=lambda d: self.calculate_discount_amount(d, cart),
        )

    # ------------------------------------------------------------------
    # Usage recording
    # ------------------------------------------------------------------

    def record_discount_usage(self, discount_code: str, cart_id: str) -> None:
        """
        Persist a usage event for audit and cap-enforcement purposes.

        If no *usage_store* was provided at construction time, this is a no-op.
        """
        if self._usage_store is None:
            self._logger.debug(
                "No usage_store configured; skipping usage record for %r / %r",
                discount_code,
                cart_id,
            )
            return

        self._usage_store.record_usage(discount_code, cart_id)
        self._logger.info(
            "Recorded usage of discount %r for cart %r",
            discount_code,
            cart_id,
        )

    def build_discount_application(
        self,
        discount: BulkDiscount,
        cart: Cart,
    ) -> DiscountApplication:
        """
        Construct a :class:`DiscountApplication` audit record for *discount*
        applied to *cart*.
        """
        affected_skus = [
            item.sku
            for item in cart.items
            if self._item_is_eligible(item, discount)
        ]
        savings = self.calculate_discount_amount(discount, cart)
        return DiscountApplication(
            cart_id=cart.id,
            discount=discount,
            applied_at=datetime.utcnow(),
            items_affected=affected_skus,
            expected_savings=savings,
        )

    # ------------------------------------------------------------------
    # Bulk helpers
    # ------------------------------------------------------------------

    def apply_best_available_discount(self, cart: Cart) -> Optional[BulkDiscount]:
        """
        Automatically select and return the most beneficial discount for *cart*.

        This method does NOT mutate the cart; callers should pass the returned
        discount to the cart service's ``apply_bulk_discount`` method.
        """
        return self.get_best_discount(cart)

    def get_discount_summary(self, cart: Cart) -> dict:
        """
        Return a summary dict with discount details for *cart*.

        Useful for surfacing discount info in API responses.
        """
        applicable = self.list_applicable_discounts(cart)
        result: dict = {
            "applicable_count": len(applicable),
            "discounts": [],
        }
        for d in applicable:
            result["discounts"].append(
                {
                    "code": d.code,
                    "type": d.discount_type,
                    "description": d.description,
                    "estimated_savings": str(
                        self.calculate_discount_amount(d, cart)
                    ),
                }
            )
        return result
