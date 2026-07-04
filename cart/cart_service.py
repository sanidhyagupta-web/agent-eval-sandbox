"""
Cart service — manages shopping cart lifecycle and item operations.

The ``apply_bulk_discount`` method is the primary addition in this PR.
All other methods are pre-existing.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Dict, List, Optional, Protocol

from .discount_service import DiscountService
from .models import (
    Cart,
    CartItem,
    CartNotFoundException,
    CartStatus,
    DiscountApplication,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Storage protocol
# ---------------------------------------------------------------------------

class CartStore(Protocol):
    """Abstract persistence interface for carts."""

    def get(self, cart_id: str) -> Optional[Cart]:
        """Return the cart with *cart_id* or ``None`` if not found."""
        ...

    def save(self, cart: Cart) -> None:
        """Persist *cart* (insert or update)."""
        ...

    def delete(self, cart_id: str) -> None:
        """Remove the cart with *cart_id*."""
        ...

    def list_by_customer(self, customer_id: str) -> List[Cart]:
        """Return all carts belonging to *customer_id*."""
        ...


# ---------------------------------------------------------------------------
# CartService
# ---------------------------------------------------------------------------

class CartService:
    """
    Orchestrates cart operations: creating carts, modifying items,
    applying discounts, and transitioning lifecycle states.
    """

    def __init__(
        self,
        cart_store: CartStore,
        discount_service: DiscountService,
    ) -> None:
        self._cart_store = cart_store
        self._discount_service = discount_service
        self._logger = logging.getLogger(self.__class__.__name__)

    # ------------------------------------------------------------------
    # Cart lifecycle
    # ------------------------------------------------------------------

    def create_cart(
        self,
        customer_id: str,
        session_id: Optional[str] = None,
    ) -> Cart:
        """
        Create a new active cart for *customer_id* and persist it.

        Args:
            customer_id: Identifier of the owning customer.
            session_id:  Optional anonymous session token.

        Returns:
            Newly created :class:`Cart`.
        """
        cart = Cart.create(customer_id=customer_id, session_id=session_id)
        self._cart_store.save(cart)
        self._logger.info("Created cart %r for customer %r", cart.id, customer_id)
        return cart

    def get_cart(self, cart_id: str) -> Cart:
        """
        Retrieve a cart by its identifier.

        Raises:
            CartNotFoundException: if no cart with *cart_id* exists.
        """
        cart = self._cart_store.get(cart_id)
        if cart is None:
            raise CartNotFoundException(cart_id)
        return cart

    def checkout_cart(self, cart_id: str) -> Cart:
        """
        Transition a cart to ``CHECKED_OUT`` status.

        Raises:
            CartNotFoundException: if the cart does not exist.
            ValueError: if the cart is not in ``ACTIVE`` status.
        """
        cart = self.get_cart(cart_id)
        if cart.status != CartStatus.ACTIVE:
            raise ValueError(
                f"Cannot check out cart {cart_id!r}: status is {cart.status}"
            )
        cart.status = CartStatus.CHECKED_OUT
        cart.updated_at = datetime.utcnow()
        self._cart_store.save(cart)
        self._logger.info("Cart %r checked out", cart_id)
        return cart

    def abandon_cart(self, cart_id: str) -> None:
        """
        Mark a cart as ``ABANDONED``.

        Raises:
            CartNotFoundException: if the cart does not exist.
        """
        cart = self.get_cart(cart_id)
        cart.status = CartStatus.ABANDONED
        cart.updated_at = datetime.utcnow()
        self._cart_store.save(cart)
        self._logger.info("Cart %r marked as abandoned", cart_id)

    def expire_cart(self, cart_id: str) -> None:
        """
        Mark a cart as ``EXPIRED`` (called by TTL enforcement jobs).

        Raises:
            CartNotFoundException: if the cart does not exist.
        """
        cart = self.get_cart(cart_id)
        cart.status = CartStatus.EXPIRED
        cart.updated_at = datetime.utcnow()
        self._cart_store.save(cart)
        self._logger.info("Cart %r expired", cart_id)

    # ------------------------------------------------------------------
    # Item operations
    # ------------------------------------------------------------------

    def add_item(
        self,
        cart_id: str,
        product_id: str,
        quantity: int,
        unit_price: Decimal,
        sku: str = "",
        name: str = "",
    ) -> Cart:
        """
        Add a new item to the cart, or increment quantity if it already exists.

        Line total is recalculated as ``quantity * unit_price``.

        Raises:
            CartNotFoundException: if the cart does not exist.
            ValueError: if *quantity* is not positive.
        """
        if quantity <= 0:
            raise ValueError(f"Quantity must be positive, got {quantity}")

        cart = self.get_cart(cart_id)
        self._assert_cart_is_active(cart)

        # Check if the item already exists
        existing = self._find_item(cart, product_id)
        if existing is not None:
            existing.quantity += quantity
            existing.line_total = existing.quantity * existing.unit_price
        else:
            line_total = Decimal(str(quantity)) * unit_price
            item = CartItem(
                product_id=product_id,
                sku=sku or product_id,
                name=name,
                quantity=quantity,
                unit_price=unit_price,
                line_total=line_total,
            )
            cart.items.append(item)

        cart.updated_at = datetime.utcnow()
        self._cart_store.save(cart)
        self._logger.debug(
            "Added product %r (qty=%d) to cart %r", product_id, quantity, cart_id
        )
        return cart

    def remove_item(self, cart_id: str, product_id: str) -> Cart:
        """
        Remove a product line from the cart entirely.

        Raises:
            CartNotFoundException: if the cart does not exist.
            ValueError: if *product_id* is not present in the cart.
        """
        cart = self.get_cart(cart_id)
        self._assert_cart_is_active(cart)

        original_count = len(cart.items)
        cart.items = [i for i in cart.items if i.product_id != product_id]

        if len(cart.items) == original_count:
            raise ValueError(
                f"Product {product_id!r} not found in cart {cart_id!r}"
            )

        cart.updated_at = datetime.utcnow()
        self._cart_store.save(cart)
        self._logger.debug(
            "Removed product %r from cart %r", product_id, cart_id
        )
        return cart

    def update_quantity(
        self,
        cart_id: str,
        product_id: str,
        new_qty: int,
    ) -> Cart:
        """
        Update the quantity of an existing cart item.

        Line total is recalculated as ``new_qty * item.unit_price``.

        Raises:
            CartNotFoundException: if the cart does not exist.
            ValueError: if *product_id* is not in the cart or *new_qty* <= 0.
        """
        if new_qty <= 0:
            raise ValueError(f"new_qty must be positive, got {new_qty}")

        cart = self.get_cart(cart_id)
        self._assert_cart_is_active(cart)

        item = self._find_item(cart, product_id)
        if item is None:
            raise ValueError(
                f"Product {product_id!r} not found in cart {cart_id!r}"
            )

        item.quantity = new_qty
        item.line_total = new_qty * item.unit_price

        cart.updated_at = datetime.utcnow()
        self._cart_store.save(cart)
        self._logger.debug(
            "Updated product %r quantity to %d in cart %r",
            product_id,
            new_qty,
            cart_id,
        )
        return cart

    # ------------------------------------------------------------------
    # Discount operations
    # ------------------------------------------------------------------

    def apply_bulk_discount(self, cart_id: str, discount_code: str) -> Cart:
        """
        Apply a bulk discount code to a cart.

        Marks each eligible item with the applied discount object and records
        the coupon code on the cart.  Discount amount deduction from the order
        total is the responsibility of the total calculator.

        Args:
            cart_id:       Identifier of the cart to update.
            discount_code: The discount code string to look up and apply.

        Returns:
            The updated :class:`Cart` with items marked and coupon code set.

        Raises:
            CartNotFoundException: if the cart does not exist.
            DiscountNotFoundException: if *discount_code* does not exist.
            ValueError: if the discount fails validation for this cart.
        """
        cart = self._cart_store.get(cart_id)
        if not cart:
            raise CartNotFoundException(cart_id)

        self._assert_cart_is_active(cart)

        discount = self._discount_service.get_discount(discount_code)
        valid, reason = self._discount_service.validate_discount(discount, cart)
        if not valid:
            raise ValueError(f"Discount not applicable: {reason}")

        # Mark each eligible item with the applied discount
        for item in cart.items:
            if self._discount_service._item_is_eligible(item, discount):
                item.applied_discount = discount  # ← stores discount on the item

        cart.coupon_code = discount_code
        cart.updated_at = datetime.utcnow()
        self._cart_store.save(cart)
        self._discount_service.record_discount_usage(discount_code, cart_id)
        return cart

    def apply_coupon_code(self, cart_id: str, coupon_code: str) -> Cart:
        """
        Apply a generic coupon code string to the cart.

        This is a lightweight alias for :meth:`apply_bulk_discount` that allows
        callers to use a uniform API surface for all code types.
        """
        return self.apply_bulk_discount(cart_id, coupon_code)

    def remove_discount(self, cart_id: str) -> Cart:
        """
        Remove any applied discount or coupon code from the cart.

        Clears ``applied_discount`` on all items and sets ``coupon_code`` to
        ``None``.

        Raises:
            CartNotFoundException: if the cart does not exist.
        """
        cart = self.get_cart(cart_id)
        self._assert_cart_is_active(cart)

        for item in cart.items:
            item.applied_discount = None

        cart.coupon_code = None
        cart.updated_at = datetime.utcnow()
        self._cart_store.save(cart)
        self._logger.info("Removed discount from cart %r", cart_id)
        return cart

    # ------------------------------------------------------------------
    # Cart merging
    # ------------------------------------------------------------------

    def merge_carts(self, source_cart_id: str, target_cart_id: str) -> Cart:
        """
        Merge all items from *source_cart* into *target_cart*.

        Items that already exist in the target cart have their quantities
        incremented.  The source cart is abandoned after merging.

        Args:
            source_cart_id: Cart whose items should be merged into the target.
            target_cart_id: Cart that receives the merged items.

        Returns:
            The updated target :class:`Cart`.

        Raises:
            CartNotFoundException: if either cart does not exist.
        """
        source = self.get_cart(source_cart_id)
        target = self.get_cart(target_cart_id)

        for source_item in source.items:
            target_item = self._find_item(target, source_item.product_id)
            if target_item is not None:
                target_item.quantity += source_item.quantity
                target_item.line_total = (
                    target_item.quantity * target_item.unit_price
                )
            else:
                target.items.append(
                    CartItem(
                        product_id=source_item.product_id,
                        sku=source_item.sku,
                        name=source_item.name,
                        quantity=source_item.quantity,
                        unit_price=source_item.unit_price,
                        line_total=source_item.line_total,
                    )
                )

        target.updated_at = datetime.utcnow()
        self._cart_store.save(target)

        # Abandon the source cart
        source.status = CartStatus.ABANDONED
        source.updated_at = datetime.utcnow()
        self._cart_store.save(source)

        self._logger.info(
            "Merged cart %r into %r; source abandoned",
            source_cart_id,
            target_cart_id,
        )
        return target

    # ------------------------------------------------------------------
    # Summary / reporting
    # ------------------------------------------------------------------

    def get_cart_summary(self, cart_id: str) -> Dict:
        """
        Return a serialisable summary dict for display in API responses.

        Includes item count, subtotal, applied coupon, and applicable discounts.

        Raises:
            CartNotFoundException: if the cart does not exist.
        """
        cart = self.get_cart(cart_id)
        subtotal = sum(
            item.unit_price * item.quantity for item in cart.items
        )
        applicable_discounts = self._discount_service.list_applicable_discounts(
            cart
        )

        return {
            "cart_id": cart.id,
            "customer_id": cart.customer_id,
            "status": cart.status,
            "item_count": cart.item_count,
            "total_quantity": cart.total_quantity,
            "subtotal": str(subtotal),
            "coupon_code": cart.coupon_code,
            "applicable_discounts": [d.code for d in applicable_discounts],
            "created_at": cart.created_at.isoformat(),
            "updated_at": cart.updated_at.isoformat(),
        }

    def get_item_details(self, cart_id: str) -> List[Dict]:
        """
        Return a list of item detail dicts for the cart.

        Raises:
            CartNotFoundException: if the cart does not exist.
        """
        cart = self.get_cart(cart_id)
        result = []
        for item in cart.items:
            result.append(
                {
                    "product_id": item.product_id,
                    "sku": item.sku,
                    "name": item.name,
                    "quantity": item.quantity,
                    "unit_price": str(item.unit_price),
                    "line_total": str(item.line_total),
                    "applied_discount": (
                        item.applied_discount.code
                        if item.applied_discount
                        else None
                    ),
                }
            )
        return result

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _find_item(self, cart: Cart, product_id: str) -> Optional[CartItem]:
        """Return the :class:`CartItem` for *product_id*, or ``None``."""
        for item in cart.items:
            if item.product_id == product_id:
                return item
        return None

    def _assert_cart_is_active(self, cart: Cart) -> None:
        """
        Raise ``ValueError`` if *cart* is not in ``ACTIVE`` status.

        Used as a guard in mutating operations.
        """
        if cart.status != CartStatus.ACTIVE:
            raise ValueError(
                f"Cart {cart.id!r} cannot be modified: status is {cart.status}"
            )
