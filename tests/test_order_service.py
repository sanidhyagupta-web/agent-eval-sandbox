"""
Tests for OrderService.

Covers happy-path flows for each public method plus key edge cases such as
missing orders, invalid state transitions, and permission enforcement.
"""
from __future__ import annotations

import pytest
from decimal import Decimal
from datetime import datetime
from typing import Dict

from orders.models import (
    FulfillmentType,
    InsufficientPermissionException,
    InvalidOrderStateException,
    Order,
    OrderNotFoundException,
    OrderStatus,
    PaymentStatus,
)
from orders.service import OrderService


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_order(
    order_id: str = "ord-001",
    customer_id: str = "cust-001",
    status: OrderStatus = OrderStatus.PENDING,
    payment_status: PaymentStatus = PaymentStatus.UNPAID,
    fulfillment_type: FulfillmentType = FulfillmentType.STANDARD,
) -> Order:
    now = datetime.utcnow()
    return Order(
        id=order_id,
        customer_id=customer_id,
        status=status,
        items=[{"product_id": "prod-1", "quantity": 2, "unit_price": "25.00"}],
        subtotal=Decimal("50.00"),
        tax=Decimal("5.00"),
        shipping_cost=Decimal("4.99"),
        total=Decimal("59.99"),
        payment_status=payment_status,
        fulfillment_type=fulfillment_type,
        created_at=now,
        updated_at=now,
    )


def _service(roles: Dict[str, str] = None, orders: Dict[str, Order] = None) -> OrderService:
    return OrderService(
        user_roles=roles or {},
        order_store=orders or {},
    )


# ---------------------------------------------------------------------------
# get_order
# ---------------------------------------------------------------------------

class TestGetOrder:
    def test_returns_order_for_authorised_user(self):
        order = _make_order()
        svc = _service({"u1": "support_agent"}, {"ord-001": order})
        result = svc.get_order("u1", "ord-001")
        assert result.id == "ord-001"

    def test_raises_not_found_for_missing_order(self):
        svc = _service({"u1": "support_agent"})
        with pytest.raises(OrderNotFoundException):
            svc.get_order("u1", "ord-999")

    def test_raises_permission_error_for_unknown_role(self):
        order = _make_order()
        svc = _service({}, {"ord-001": order})
        with pytest.raises(InsufficientPermissionException):
            svc.get_order("anon", "ord-001")

    def test_writes_audit_entry_on_success(self):
        order = _make_order()
        audit: list = []
        svc = OrderService(
            user_roles={"u1": "support_agent"},
            order_store={"ord-001": order},
            audit_store=audit,
        )
        svc.get_order("u1", "ord-001")
        assert len(audit) == 1
        assert audit[0].action == "GET_ORDER"
        assert audit[0].performed_by == "u1"


# ---------------------------------------------------------------------------
# update_order_status
# ---------------------------------------------------------------------------

class TestUpdateOrderStatus:
    def test_valid_transition_pending_to_confirmed(self):
        order = _make_order(status=OrderStatus.PENDING)
        svc = _service({"u1": "support_agent"}, {"ord-001": order})
        updated = svc.update_order_status("u1", "ord-001", OrderStatus.CONFIRMED)
        assert updated.status == OrderStatus.CONFIRMED

    def test_invalid_transition_raises(self):
        order = _make_order(status=OrderStatus.SHIPPED)
        svc = _service({"u1": "support_agent"}, {"ord-001": order})
        with pytest.raises(InvalidOrderStateException):
            svc.update_order_status("u1", "ord-001", OrderStatus.PENDING)

    def test_audit_entry_records_before_and_after(self):
        order = _make_order(status=OrderStatus.PENDING)
        audit: list = []
        svc = OrderService(
            user_roles={"u1": "support_agent"},
            order_store={"ord-001": order},
            audit_store=audit,
        )
        svc.update_order_status("u1", "ord-001", OrderStatus.CONFIRMED, reason="payment verified")
        entry = next(e for e in audit if e.action == "UPDATE_STATUS")
        assert entry.before_state["status"] == "PENDING"
        assert entry.after_state["status"] == "CONFIRMED"
        assert entry.after_state["reason"] == "payment verified"


# ---------------------------------------------------------------------------
# cancel_order
# ---------------------------------------------------------------------------

class TestCancelOrder:
    def test_cancel_pending_order(self):
        order = _make_order(status=OrderStatus.PENDING)
        svc = _service({"mgr": "manager"}, {"ord-001": order})
        result = svc.cancel_order("mgr", "ord-001", "customer request")
        assert result.status == OrderStatus.CANCELLED

    def test_cancel_paid_order_triggers_refund(self):
        order = _make_order(status=OrderStatus.PENDING, payment_status=PaymentStatus.PAID)
        svc = _service({"mgr": "manager"}, {"ord-001": order})
        result = svc.cancel_order("mgr", "ord-001", "fraud detected")
        assert result.payment_status == PaymentStatus.REFUNDED
        assert "ord-001" in svc._refunds

    def test_cannot_cancel_delivered_order(self):
        order = _make_order(status=OrderStatus.DELIVERED)
        svc = _service({"mgr": "manager"}, {"ord-001": order})
        with pytest.raises(InvalidOrderStateException):
            svc.cancel_order("mgr", "ord-001", "too late")

    def test_customer_notification_sent_on_cancel(self):
        order = _make_order(status=OrderStatus.CONFIRMED)
        svc = _service({"mgr": "manager"}, {"ord-001": order})
        svc.cancel_order("mgr", "ord-001", "quality issue")
        notif = next(n for n in svc._notifications if n["event_type"] == "cancellation")
        assert notif["order_id"] == "ord-001"


# ---------------------------------------------------------------------------
# add_order_note
# ---------------------------------------------------------------------------

class TestAddOrderNote:
    def test_note_appended_to_empty_notes(self):
        order = _make_order()
        svc = _service({"agent": "support_agent"}, {"ord-001": order})
        result = svc.add_order_note("agent", "ord-001", "customer called in")
        assert "customer called in" in result.notes

    def test_second_note_appended_with_separator(self):
        order = _make_order()
        svc = _service({"agent": "support_agent"}, {"ord-001": order})
        svc.add_order_note("agent", "ord-001", "first note")
        svc.add_order_note("agent", "ord-001", "second note")
        assert "first note" in order.notes
        assert "second note" in order.notes

    def test_empty_note_raises_value_error(self):
        order = _make_order()
        svc = _service({"agent": "support_agent"}, {"ord-001": order})
        with pytest.raises(ValueError):
            svc.add_order_note("agent", "ord-001", "   ")


# ---------------------------------------------------------------------------
# apply_discount
# ---------------------------------------------------------------------------

class TestApplyDiscount:
    def test_10_pct_discount_reduces_total(self):
        order = _make_order()
        original_subtotal = order.subtotal
        svc = _service({"mgr": "manager"}, {"ord-001": order})
        result = svc.apply_discount("mgr", "ord-001", 10.0, "loyalty reward")
        expected_subtotal = original_subtotal * Decimal("0.90")
        assert result.subtotal == expected_subtotal

    def test_discount_above_50_raises(self):
        order = _make_order()
        svc = _service({"mgr": "manager"}, {"ord-001": order})
        with pytest.raises(ValueError):
            svc.apply_discount("mgr", "ord-001", 51.0, "too much")

    def test_zero_discount_raises(self):
        order = _make_order()
        svc = _service({"mgr": "manager"}, {"ord-001": order})
        with pytest.raises(ValueError):
            svc.apply_discount("mgr", "ord-001", 0.0, "zero discount")

    def test_total_recalculated_correctly(self):
        order = _make_order()
        svc = _service({"mgr": "manager"}, {"ord-001": order})
        result = svc.apply_discount("mgr", "ord-001", 20.0, "promo")
        expected_total = result.subtotal + result.tax + result.shipping_cost
        assert result.total == expected_total


# ---------------------------------------------------------------------------
# update_fulfillment
# ---------------------------------------------------------------------------

class TestUpdateFulfillment:
    def test_fulfillment_type_updated(self):
        order = _make_order()
        svc = _service({"wh": "warehouse_staff"}, {"ord-001": order})
        result = svc.update_fulfillment("wh", "ord-001", FulfillmentType.EXPRESS)
        assert result.fulfillment_type == FulfillmentType.EXPRESS

    def test_tracking_number_appended_to_notes(self):
        order = _make_order()
        svc = _service({"wh": "warehouse_staff"}, {"ord-001": order})
        result = svc.update_fulfillment("wh", "ord-001", FulfillmentType.OVERNIGHT, "TRACK123")
        assert "TRACK123" in result.notes

    def test_permission_denied_for_support_agent(self):
        order = _make_order()
        svc = _service({"agent": "support_agent"}, {"ord-001": order})
        with pytest.raises(InsufficientPermissionException):
            svc.update_fulfillment("agent", "ord-001", FulfillmentType.EXPRESS)


# ---------------------------------------------------------------------------
# process_bulk_cancellation
# ---------------------------------------------------------------------------

class TestProcessBulkCancellation:
    def test_cancels_multiple_pending_orders(self):
        orders = {
            f"ord-{i}": _make_order(order_id=f"ord-{i}") for i in range(1, 4)
        }
        svc = _service({"mgr": "manager"}, orders)
        results = svc.process_bulk_cancellation(
            "mgr", ["ord-1", "ord-2", "ord-3"], "system maintenance"
        )
        assert set(results["cancelled"]) == {"ord-1", "ord-2", "ord-3"}
        assert results["failed"] == []
        assert results["skipped"] == []

    def test_skips_delivered_orders(self):
        delivered = _make_order(order_id="ord-D", status=OrderStatus.DELIVERED)
        pending = _make_order(order_id="ord-P", status=OrderStatus.PENDING)
        svc = _service({"mgr": "manager"}, {"ord-D": delivered, "ord-P": pending})
        results = svc.process_bulk_cancellation(
            "mgr", ["ord-D", "ord-P"], "batch operation"
        )
        assert "ord-P" in results["cancelled"]
        assert len(results["skipped"]) == 1
        assert results["skipped"][0]["order_id"] == "ord-D"

    def test_records_not_found_in_failed(self):
        svc = _service({"mgr": "manager"}, {})
        results = svc.process_bulk_cancellation("mgr", ["ghost-order"], "cleanup")
        assert results["failed"][0]["order_id"] == "ghost-order"
        assert results["failed"][0]["error"] == "not found"

    def test_notifications_sent_when_flag_true(self):
        orders = {"ord-1": _make_order(order_id="ord-1")}
        svc = _service({"mgr": "manager"}, orders)
        svc.process_bulk_cancellation("mgr", ["ord-1"], "promo ended", notify_customers=True)
        assert any(n["order_id"] == "ord-1" for n in svc._notifications)

    def test_no_notifications_when_flag_false(self):
        orders = {"ord-1": _make_order(order_id="ord-1")}
        svc = _service({"mgr": "manager"}, orders)
        svc.process_bulk_cancellation("mgr", ["ord-1"], "promo ended", notify_customers=False)
        assert not any(n["order_id"] == "ord-1" for n in svc._notifications)

    def test_paid_orders_are_refunded_on_bulk_cancel(self):
        paid = _make_order(
            order_id="ord-paid",
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PAID,
        )
        svc = _service({"mgr": "manager"}, {"ord-paid": paid})
        svc.process_bulk_cancellation("mgr", ["ord-paid"], "fraud sweep")
        assert "ord-paid" in svc._refunds
        assert svc._order_store["ord-paid"].payment_status == PaymentStatus.REFUNDED

    def test_mixed_results_partial_success(self):
        orders = {
            "ord-ok": _make_order(order_id="ord-ok", status=OrderStatus.CONFIRMED),
            "ord-skip": _make_order(order_id="ord-skip", status=OrderStatus.DELIVERED),
        }
        svc = _service({"mgr": "manager"}, orders)
        results = svc.process_bulk_cancellation(
            "mgr", ["ord-ok", "ord-skip", "ord-missing"], "mixed batch"
        )
        assert "ord-ok" in results["cancelled"]
        assert results["skipped"][0]["order_id"] == "ord-skip"
        assert results["failed"][0]["order_id"] == "ord-missing"


# ---------------------------------------------------------------------------
# get_orders_by_customer
# ---------------------------------------------------------------------------

class TestGetOrdersByCustomer:
    def test_returns_customer_orders_paginated(self):
        orders = {
            f"ord-{i}": _make_order(order_id=f"ord-{i}", customer_id="cust-A")
            for i in range(5)
        }
        svc = _service({"mgr": "manager"}, orders)
        page, total = svc.get_orders_by_customer("mgr", "cust-A", page=1, page_size=3)
        assert total == 5
        assert len(page) == 3

    def test_invalid_page_raises(self):
        svc = _service({"mgr": "manager"}, {})
        with pytest.raises(ValueError):
            svc.get_orders_by_customer("mgr", "cust-A", page=0)

    def test_empty_result_for_unknown_customer(self):
        svc = _service({"mgr": "manager"}, {})
        page, total = svc.get_orders_by_customer("mgr", "nobody", page=1, page_size=20)
        assert total == 0
        assert page == []


# ---------------------------------------------------------------------------
# get_audit_history
# ---------------------------------------------------------------------------

class TestGetAuditHistory:
    def test_returns_audit_entries_for_order(self):
        order = _make_order()
        audit: list = []
        svc = OrderService(
            user_roles={"mgr": "manager"},
            order_store={"ord-001": order},
            audit_store=audit,
        )
        svc.get_order("mgr", "ord-001")
        history = svc.get_audit_history("mgr", "ord-001")
        assert len(history) >= 1

    def test_raises_not_found_for_missing_order(self):
        svc = _service({"mgr": "manager"}, {})
        with pytest.raises(OrderNotFoundException):
            svc.get_audit_history("mgr", "ghost")
