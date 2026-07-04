"""
Tests for cart operations and bulk discount validation.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest

from cart.models import (
    BulkDiscount,
    Cart,
    CartItem,
    CartNotFoundException,
    CartStatus,
    DiscountExpiredException,
    DiscountNotFoundException,
    DiscountType,
    MaxUsesExceededException,
    MinQuantityNotMetException,
)
from cart.cart_service import CartService
from cart.discount_service import DiscountService


# ---------------------------------------------------------------------------
# In-memory stores for testing
# ---------------------------------------------------------------------------

class InMemoryCartStore:
    """Simple dict-backed cart store for unit tests."""

    def __init__(self) -> None:
        self._store: Dict[str, Cart] = {}

    def get(self, cart_id: str) -> Optional[Cart]:
        return self._store.get(cart_id)

    def save(self, cart: Cart) -> None:
        self._store[cart_id := cart.id] = cart

    def delete(self, cart_id: str) -> None:
        self._store.pop(cart_id, None)

    def list_by_customer(self, customer_id: str) -> List[Cart]:
        return [c for c in self._store.values() if c.customer_id == customer_id]


class InMemoryDiscountStore:
    """Simple dict-backed discount store for unit tests."""

    def __init__(self) -> None:
        self._store: Dict[str, BulkDiscount] = {}

    def get(self, code: str) -> Optional[BulkDiscount]:
        return self._store.get(code)

    def save(self, discount: BulkDiscount) -> None:
        self._store[discount.code] = discount

    def list_active(self, as_of: Optional[datetime] = None) -> List[BulkDiscount]:
        now = as_of or datetime.utcnow()
        return [d for d in self._store.values() if d.valid_until > now]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def cart_store() -> InMemoryCartStore:
    return InMemoryCartStore()


@pytest.fixture
def discount_store() -> InMemoryDiscountStore:
    return InMemoryDiscountStore()


@pytest.fixture
def discount_service(discount_store, cart_store) -> DiscountService:
    return DiscountService(
        discount_store=discount_store,
        cart_store=cart_store,
    )


@pytest.fixture
def cart_service(cart_store, discount_service) -> CartService:
    return CartService(
        cart_store=cart_store,
        discount_service=discount_service,
    )


@pytest.fixture
def customer_id() -> str:
    return "customer-abc-123"


@pytest.fixture
def active_cart(cart_service, customer_id) -> Cart:
    return cart_service.create_cart(customer_id=customer_id)


@pytest.fixture
def cart_with_items(cart_service, active_cart) -> Cart:
    cart_service.add_item(
        active_cart.id,
        product_id="prod-1",
        quantity=3,
        unit_price=Decimal("25.00"),
        sku="SKU-001",
        name="Widget A",
    )
    cart_service.add_item(
        active_cart.id,
        product_id="prod-2",
        quantity=2,
        unit_price=Decimal("40.00"),
        sku="SKU-002",
        name="Gadget B",
    )
    return cart_service.get_cart(active_cart.id)


@pytest.fixture
def bulk_discount(discount_store) -> BulkDiscount:
    discount = BulkDiscount(
        code="BULK20",
        discount_type=DiscountType.PERCENTAGE,
        discount_pct=20.0,
        min_quantity=3,
        max_uses_per_order=1,
        valid_until=datetime.utcnow() + timedelta(days=30),
        stackable=False,
        description="20% off on orders of 3+ items",
    )
    discount_store.save(discount)
    return discount


@pytest.fixture
def flat_discount(discount_store) -> BulkDiscount:
    discount = BulkDiscount(
        code="FLAT10",
        discount_type=DiscountType.FLAT,
        discount_pct=0.0,
        flat_amount=Decimal("10.00"),
        min_quantity=1,
        max_uses_per_order=1,
        valid_until=datetime.utcnow() + timedelta(days=30),
        stackable=False,
        description="$10 off your order",
    )
    discount_store.save(discount)
    return discount


@pytest.fixture
def expired_discount(discount_store) -> BulkDiscount:
    discount = BulkDiscount(
        code="EXPIRED50",
        discount_type=DiscountType.PERCENTAGE,
        discount_pct=50.0,
        min_quantity=1,
        max_uses_per_order=1,
        valid_until=datetime.utcnow() - timedelta(days=1),
        stackable=False,
        description="Expired discount",
    )
    discount_store.save(discount)
    return discount


# ---------------------------------------------------------------------------
# Cart lifecycle tests
# ---------------------------------------------------------------------------

class TestCreateCart:
    def test_creates_cart_with_active_status(self, cart_service, customer_id):
        cart = cart_service.create_cart(customer_id=customer_id)
        assert cart.status == CartStatus.ACTIVE

    def test_cart_has_correct_customer_id(self, cart_service, customer_id):
        cart = cart_service.create_cart(customer_id=customer_id)
        assert cart.customer_id == customer_id

    def test_new_cart_has_no_items(self, cart_service, customer_id):
        cart = cart_service.create_cart(customer_id=customer_id)
        assert cart.items == []

    def test_cart_id_is_unique(self, cart_service, customer_id):
        cart_a = cart_service.create_cart(customer_id=customer_id)
        cart_b = cart_service.create_cart(customer_id=customer_id)
        assert cart_a.id != cart_b.id

    def test_session_id_stored(self, cart_service, customer_id):
        cart = cart_service.create_cart(customer_id=customer_id, session_id="sess-xyz")
        assert cart.session_id == "sess-xyz"


class TestGetCart:
    def test_returns_existing_cart(self, cart_service, active_cart):
        fetched = cart_service.get_cart(active_cart.id)
        assert fetched.id == active_cart.id

    def test_raises_cart_not_found(self, cart_service):
        with pytest.raises(CartNotFoundException):
            cart_service.get_cart("nonexistent-cart-id")


class TestCheckoutCart:
    def test_checkout_changes_status(self, cart_service, active_cart):
        cart = cart_service.checkout_cart(active_cart.id)
        assert cart.status == CartStatus.CHECKED_OUT

    def test_cannot_checkout_already_checked_out_cart(self, cart_service, active_cart):
        cart_service.checkout_cart(active_cart.id)
        with pytest.raises(ValueError):
            cart_service.checkout_cart(active_cart.id)

    def test_checkout_raises_for_missing_cart(self, cart_service):
        with pytest.raises(CartNotFoundException):
            cart_service.checkout_cart("ghost-id")


class TestAbandonCart:
    def test_abandon_sets_abandoned_status(self, cart_service, active_cart):
        cart_service.abandon_cart(active_cart.id)
        cart = cart_service.get_cart(active_cart.id)
        assert cart.status == CartStatus.ABANDONED

    def test_abandon_raises_for_missing_cart(self, cart_service):
        with pytest.raises(CartNotFoundException):
            cart_service.abandon_cart("nonexistent-id")


# ---------------------------------------------------------------------------
# Item operation tests
# ---------------------------------------------------------------------------

class TestAddItem:
    def test_adds_new_item(self, cart_service, active_cart):
        cart = cart_service.add_item(
            active_cart.id, "prod-1", 2, Decimal("10.00"), sku="SKU-1", name="Item"
        )
        assert len(cart.items) == 1

    def test_line_total_is_qty_times_unit_price(self, cart_service, active_cart):
        cart = cart_service.add_item(
            active_cart.id, "prod-1", 3, Decimal("15.00"), sku="SKU-1", name="Item"
        )
        assert cart.items[0].line_total == Decimal("45.00")

    def test_adding_same_product_increments_quantity(self, cart_service, active_cart):
        cart_service.add_item(
            active_cart.id, "prod-1", 2, Decimal("10.00"), sku="SKU-1", name="Item"
        )
        cart = cart_service.add_item(
            active_cart.id, "prod-1", 3, Decimal("10.00"), sku="SKU-1", name="Item"
        )
        assert cart.items[0].quantity == 5

    def test_negative_quantity_raises(self, cart_service, active_cart):
        with pytest.raises(ValueError):
            cart_service.add_item(
                active_cart.id, "prod-1", -1, Decimal("10.00")
            )

    def test_cannot_add_to_checked_out_cart(self, cart_service, active_cart):
        cart_service.checkout_cart(active_cart.id)
        with pytest.raises(ValueError):
            cart_service.add_item(
                active_cart.id, "prod-x", 1, Decimal("5.00")
            )


class TestRemoveItem:
    def test_removes_item_from_cart(self, cart_service, cart_with_items):
        cart = cart_service.remove_item(cart_with_items.id, "prod-1")
        product_ids = [i.product_id for i in cart.items]
        assert "prod-1" not in product_ids

    def test_raises_if_product_not_in_cart(self, cart_service, active_cart):
        with pytest.raises(ValueError):
            cart_service.remove_item(active_cart.id, "missing-product")


class TestUpdateQuantity:
    def test_updates_quantity(self, cart_service, cart_with_items):
        cart = cart_service.update_quantity(cart_with_items.id, "prod-1", 10)
        item = next(i for i in cart.items if i.product_id == "prod-1")
        assert item.quantity == 10

    def test_recalculates_line_total(self, cart_service, cart_with_items):
        cart = cart_service.update_quantity(cart_with_items.id, "prod-1", 4)
        item = next(i for i in cart.items if i.product_id == "prod-1")
        assert item.line_total == item.unit_price * 4

    def test_zero_quantity_raises(self, cart_service, cart_with_items):
        with pytest.raises(ValueError):
            cart_service.update_quantity(cart_with_items.id, "prod-1", 0)

    def test_missing_product_raises(self, cart_service, cart_with_items):
        with pytest.raises(ValueError):
            cart_service.update_quantity(cart_with_items.id, "ghost-product", 5)


# ---------------------------------------------------------------------------
# Merge cart tests
# ---------------------------------------------------------------------------

class TestMergeCarts:
    def test_items_transferred_to_target(self, cart_service, customer_id):
        source = cart_service.create_cart(customer_id=customer_id)
        target = cart_service.create_cart(customer_id=customer_id)
        cart_service.add_item(source.id, "prod-A", 2, Decimal("5.00"), sku="A")
        result = cart_service.merge_carts(source.id, target.id)
        assert any(i.product_id == "prod-A" for i in result.items)

    def test_source_cart_abandoned_after_merge(self, cart_service, customer_id):
        source = cart_service.create_cart(customer_id=customer_id)
        target = cart_service.create_cart(customer_id=customer_id)
        cart_service.add_item(source.id, "prod-B", 1, Decimal("10.00"), sku="B")
        cart_service.merge_carts(source.id, target.id)
        source_after = cart_service.get_cart(source.id)
        assert source_after.status == CartStatus.ABANDONED

    def test_overlapping_items_accumulate_quantity(self, cart_service, customer_id):
        source = cart_service.create_cart(customer_id=customer_id)
        target = cart_service.create_cart(customer_id=customer_id)
        cart_service.add_item(source.id, "shared", 3, Decimal("8.00"), sku="SH")
        cart_service.add_item(target.id, "shared", 2, Decimal("8.00"), sku="SH")
        result = cart_service.merge_carts(source.id, target.id)
        item = next(i for i in result.items if i.product_id == "shared")
        assert item.quantity == 5


# ---------------------------------------------------------------------------
# Discount validation tests
# ---------------------------------------------------------------------------

class TestDiscountValidation:
    def test_expired_discount_fails_validation(
        self, discount_service, cart_with_items, expired_discount
    ):
        valid, reason = discount_service.validate_discount(
            expired_discount, cart_with_items
        )
        assert not valid
        assert "expired" in reason.lower()

    def test_min_quantity_not_met_fails_validation(
        self, discount_service, active_cart, cart_service
    ):
        cart_service.add_item(
            active_cart.id, "prod-x", 1, Decimal("10.00"), sku="X"
        )
        cart = cart_service.get_cart(active_cart.id)
        discount = BulkDiscount(
            code="BIGBULK",
            discount_type=DiscountType.PERCENTAGE,
            discount_pct=15.0,
            min_quantity=10,
            max_uses_per_order=1,
            valid_until=datetime.utcnow() + timedelta(days=10),
            stackable=False,
            description="Need 10+",
        )
        valid, reason = discount_service.validate_discount(discount, cart)
        assert not valid
        assert "minimum" in reason.lower() or "quantity" in reason.lower()

    def test_valid_discount_passes_validation(
        self, discount_service, cart_with_items, bulk_discount
    ):
        valid, reason = discount_service.validate_discount(
            bulk_discount, cart_with_items
        )
        assert valid
        assert reason == ""

    def test_discount_not_found_raises(self, discount_service):
        with pytest.raises(DiscountNotFoundException):
            discount_service.get_discount("DOESNOTEXIST")


# ---------------------------------------------------------------------------
# apply_bulk_discount tests
# ---------------------------------------------------------------------------

class TestApplyBulkDiscount:
    def test_apply_bulk_discount_sets_coupon_code(
        self, cart_service, cart_with_items, bulk_discount
    ):
        """
        Applying a valid bulk discount sets the coupon_code on the cart.
        """
        updated_cart = cart_service.apply_bulk_discount(
            cart_with_items.id, bulk_discount.code
        )
        assert updated_cart.coupon_code == bulk_discount.code

    def test_apply_bulk_discount_returns_cart(
        self, cart_service, cart_with_items, bulk_discount
    ):
        result = cart_service.apply_bulk_discount(
            cart_with_items.id, bulk_discount.code
        )
        assert isinstance(result, Cart)
        assert result.id == cart_with_items.id

    def test_apply_bulk_discount_marks_eligible_items(
        self, cart_service, cart_with_items, bulk_discount
    ):
        """
        Items should have applied_discount set after apply_bulk_discount.
        """
        updated_cart = cart_service.apply_bulk_discount(
            cart_with_items.id, bulk_discount.code
        )
        for item in updated_cart.items:
            assert item.applied_discount is not None
            assert item.applied_discount.code == bulk_discount.code

    def test_apply_bulk_discount_raises_for_unknown_cart(
        self, cart_service, bulk_discount
    ):
        with pytest.raises(CartNotFoundException):
            cart_service.apply_bulk_discount("no-such-cart", bulk_discount.code)

    def test_apply_bulk_discount_raises_for_unknown_code(
        self, cart_service, cart_with_items
    ):
        with pytest.raises(DiscountNotFoundException):
            cart_service.apply_bulk_discount(cart_with_items.id, "BADCODE")

    def test_apply_expired_discount_raises_value_error(
        self, cart_service, cart_with_items, expired_discount
    ):
        with pytest.raises(ValueError, match="Discount not applicable"):
            cart_service.apply_bulk_discount(
                cart_with_items.id, expired_discount.code
            )

    def test_apply_discount_with_insufficient_quantity_raises(
        self, cart_service, active_cart, discount_store
    ):
        """
        Discount requiring 10+ items should fail when cart has fewer.
        """
        cart_service.add_item(
            active_cart.id, "solo", 1, Decimal("20.00"), sku="S1"
        )
        high_min_discount = BulkDiscount(
            code="MINTEN",
            discount_type=DiscountType.PERCENTAGE,
            discount_pct=10.0,
            min_quantity=10,
            max_uses_per_order=1,
            valid_until=datetime.utcnow() + timedelta(days=7),
            stackable=False,
            description="Requires 10 items",
        )
        discount_store.save(high_min_discount)
        with pytest.raises(ValueError, match="Discount not applicable"):
            cart_service.apply_bulk_discount(active_cart.id, "MINTEN")

    def test_apply_flat_discount_sets_coupon_code(
        self, cart_service, cart_with_items, flat_discount
    ):
        updated = cart_service.apply_bulk_discount(
            cart_with_items.id, flat_discount.code
        )
        assert updated.coupon_code == flat_discount.code

    def test_remove_discount_clears_coupon_code(
        self, cart_service, cart_with_items, bulk_discount
    ):
        cart_service.apply_bulk_discount(cart_with_items.id, bulk_discount.code)
        updated = cart_service.remove_discount(cart_with_items.id)
        assert updated.coupon_code is None

    def test_remove_discount_clears_item_applied_discount(
        self, cart_service, cart_with_items, bulk_discount
    ):
        cart_service.apply_bulk_discount(cart_with_items.id, bulk_discount.code)
        updated = cart_service.remove_discount(cart_with_items.id)
        for item in updated.items:
            assert item.applied_discount is None


# ---------------------------------------------------------------------------
# Discount amount calculation tests
# ---------------------------------------------------------------------------

class TestCalculateDiscountAmount:
    def test_percentage_discount_calculation(
        self, discount_service, cart_with_items, bulk_discount
    ):
        """20% off a cart with (3*25 + 2*40) = 155 subtotal => 31.00."""
        amount = discount_service.calculate_discount_amount(
            bulk_discount, cart_with_items
        )
        expected = (Decimal("25.00") * 3 + Decimal("40.00") * 2) * Decimal("0.20")
        assert amount == expected.quantize(Decimal("0.01"))

    def test_flat_discount_calculation(
        self, discount_service, cart_with_items, flat_discount
    ):
        amount = discount_service.calculate_discount_amount(
            flat_discount, cart_with_items
        )
        assert amount == Decimal("10.00")

    def test_flat_discount_capped_at_subtotal(
        self, discount_service, active_cart, cart_service, discount_store
    ):
        cart_service.add_item(
            active_cart.id, "cheap", 1, Decimal("5.00"), sku="C1"
        )
        small_cart = cart_service.get_cart(active_cart.id)
        large_flat = BulkDiscount(
            code="BIG_FLAT",
            discount_type=DiscountType.FLAT,
            discount_pct=0.0,
            flat_amount=Decimal("100.00"),
            min_quantity=1,
            max_uses_per_order=1,
            valid_until=datetime.utcnow() + timedelta(days=5),
            stackable=False,
            description="Huge flat discount",
        )
        discount_store.save(large_flat)
        amount = discount_service.calculate_discount_amount(large_flat, small_cart)
        assert amount <= Decimal("5.00")

    def test_zero_amount_for_empty_cart(
        self, discount_service, active_cart, bulk_discount
    ):
        amount = discount_service.calculate_discount_amount(
            bulk_discount, active_cart
        )
        assert amount == Decimal("0.00")


# ---------------------------------------------------------------------------
# Cart summary tests
# ---------------------------------------------------------------------------

class TestGetCartSummary:
    def test_summary_contains_required_keys(self, cart_service, cart_with_items):
        summary = cart_service.get_cart_summary(cart_with_items.id)
        for key in ("cart_id", "customer_id", "status", "subtotal", "coupon_code"):
            assert key in summary

    def test_summary_subtotal_is_correct(self, cart_service, cart_with_items):
        summary = cart_service.get_cart_summary(cart_with_items.id)
        # 3*25 + 2*40 = 155
        assert Decimal(summary["subtotal"]) == Decimal("155.00")

    def test_summary_coupon_code_none_by_default(
        self, cart_service, cart_with_items
    ):
        summary = cart_service.get_cart_summary(cart_with_items.id)
        assert summary["coupon_code"] is None

    def test_summary_coupon_code_set_after_discount(
        self, cart_service, cart_with_items, bulk_discount
    ):
        cart_service.apply_bulk_discount(cart_with_items.id, bulk_discount.code)
        summary = cart_service.get_cart_summary(cart_with_items.id)
        assert summary["coupon_code"] == bulk_discount.code
