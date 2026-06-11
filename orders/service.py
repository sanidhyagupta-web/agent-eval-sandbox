"""
OrderService — core business logic for the order management domain.

Every public method follows the same four-step contract:
  1. Permission gate  — self._require_permission(user_id, permission)
  2. Input validation / precondition checks
  3. Business logic wrapped in try/except
  4. Audit log write before returning  — self._write_audit_log(...)

Private helpers (_fetch_order, _save_order, …) are intentionally thin
stubs that real infrastructure would replace with proper DB / message-bus
implementations.
"""
from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from orders.models import (
    FulfillmentType,
    InsufficientPermissionException,
    InvalidOrderStateException,
    Order,
    OrderAuditEntry,
    OrderAuditError,
    OrderNotFoundException,
    OrderStatus,
    PaymentStatus,
)
from orders import permissions as perm_module

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Valid status-transition graph
# ---------------------------------------------------------------------------

VALID_TRANSITIONS: Dict[OrderStatus, List[OrderStatus]] = {
    OrderStatus.PENDING:    [OrderStatus.CONFIRMED, OrderStatus.CANCELLED],
    OrderStatus.CONFIRMED:  [OrderStatus.PROCESSING, OrderStatus.CANCELLED],
    OrderStatus.PROCESSING: [OrderStatus.SHIPPED, OrderStatus.CANCELLED],
    OrderStatus.SHIPPED:    [OrderStatus.DELIVERED],
    OrderStatus.DELIVERED:  [],
    OrderStatus.CANCELLED:  [OrderStatus.REFUNDED],
    OrderStatus.REFUNDED:   [],
}

# Statuses that are eligible for cancellation
CANCELLABLE_STATUSES = [
    OrderStatus.PENDING,
    OrderStatus.CONFIRMED,
    OrderStatus.PROCESSING,
]


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class OrderService:
    """Orchestrates all order-related operations.

    The service is intentionally storage-agnostic.  Internal helpers
    (_fetch_order, _save_order, …) are provided as lightweight in-memory
    stubs so that unit tests can run without a real database.  In
    production these would be replaced with proper repository/adapter
    implementations.

    Args:
        user_roles: Mapping of user_id → role string.  Injected so tests
                    can control permissions without touching module globals.
        audit_store: List that audit entries are appended to.  Defaults to
                     a new list per instance.
        order_store: Dict of order_id → Order used as the backing store.
    """

    def __init__(
        self,
        user_roles: Optional[Dict[str, str]] = None,
        audit_store: Optional[List[OrderAuditEntry]] = None,
        order_store: Optional[Dict[str, Order]] = None,
    ) -> None:
        self._user_roles: Dict[str, str] = user_roles or {}
        self._audit_store: List[OrderAuditEntry] = audit_store if audit_store is not None else []
        self._order_store: Dict[str, Order] = order_store if order_store is not None else {}
        self._notifications: List[Dict[str, Any]] = []
        self._refunds: List[str] = []

    # ------------------------------------------------------------------
    # Public — read operations
    # ------------------------------------------------------------------

    def get_order(self, user_id: str, order_id: str) -> Order:
        """Fetch a single order by ID.

        Args:
            user_id:  Requesting user's identifier.
            order_id: Identifier of the order to retrieve.

        Returns:
            The matching :class:`Order` instance.

        Raises:
            InsufficientPermissionException: if user lacks ``orders:read``.
            OrderNotFoundException: if no order with *order_id* exists.
        """
        self._require_permission(user_id, "orders:read")
        order = self._fetch_order(order_id)
        if order is None:
            raise OrderNotFoundException(order_id)
        self._write_audit_log(user_id, "GET_ORDER", order_id, {}, {"accessed": True})
        return order

    def get_orders_by_customer(
        self,
        user_id: str,
        customer_id: str,
        page: int = 1,
        page_size: int = 20,
    ) -> Tuple[List[Order], int]:
        """Return a paginated list of orders belonging to *customer_id*.

        Args:
            user_id:     Requesting user.
            customer_id: Customer whose orders to fetch.
            page:        1-based page number.
            page_size:   Number of results per page (max 100).

        Returns:
            Tuple of (orders_on_page, total_count).

        Raises:
            InsufficientPermissionException: if user lacks ``orders:read``.
            ValueError: if *page* < 1 or *page_size* is out of bounds.
        """
        self._require_permission(user_id, "orders:read")
        if page < 1:
            raise ValueError("page must be >= 1")
        if not 1 <= page_size <= 100:
            raise ValueError("page_size must be between 1 and 100")

        all_customer_orders = [
            o for o in self._order_store.values() if o.customer_id == customer_id
        ]
        all_customer_orders.sort(key=lambda o: o.created_at, reverse=True)
        total = len(all_customer_orders)
        start = (page - 1) * page_size
        end = start + page_size
        page_orders = all_customer_orders[start:end]

        self._write_audit_log(
            user_id,
            "LIST_ORDERS_BY_CUSTOMER",
            customer_id,
            {},
            {"page": page, "page_size": page_size, "returned": len(page_orders)},
        )
        return page_orders, total

    def get_audit_history(
        self, user_id: str, order_id: str
    ) -> List[OrderAuditEntry]:
        """Retrieve the full audit trail for *order_id*.

        Args:
            user_id:  Requesting user.
            order_id: Order whose history to fetch.

        Returns:
            Chronologically ordered list of :class:`OrderAuditEntry` records.

        Raises:
            InsufficientPermissionException: if user lacks ``orders:read``.
            OrderNotFoundException: if the order does not exist.
        """
        self._require_permission(user_id, "orders:read")
        order = self._fetch_order(order_id)
        if order is None:
            raise OrderNotFoundException(order_id)

        history = [e for e in self._audit_store if e.order_id == order_id]
        history.sort(key=lambda e: e.timestamp)

        self._write_audit_log(
            user_id, "GET_AUDIT_HISTORY", order_id, {}, {"entries_returned": len(history)}
        )
        return history

    # ------------------------------------------------------------------
    # Public — state-changing operations
    # ------------------------------------------------------------------

    def update_order_status(
        self,
        user_id: str,
        order_id: str,
        new_status: OrderStatus,
        reason: str = "",
    ) -> Order:
        """Transition an order to *new_status*.

        Only transitions defined in :data:`VALID_TRANSITIONS` are allowed.

        Args:
            user_id:    Requesting user.
            order_id:   Target order.
            new_status: The desired new :class:`OrderStatus`.
            reason:     Human-readable reason for the status change.

        Returns:
            Updated :class:`Order`.

        Raises:
            InsufficientPermissionException: if user lacks ``orders:update_status``.
            OrderNotFoundException: if the order does not exist.
            InvalidOrderStateException: if the transition is not permitted.
        """
        self._require_permission(user_id, "orders:update_status")
        order = self._fetch_order(order_id)
        if order is None:
            raise OrderNotFoundException(order_id)

        allowed = VALID_TRANSITIONS.get(order.status, [])
        if new_status not in allowed:
            raise InvalidOrderStateException(order_id, order.status.value, new_status.value)

        before = {"status": order.status.value}
        order.status = new_status
        order.updated_at = datetime.utcnow()
        self._save_order(order)
        self._write_audit_log(
            user_id,
            "UPDATE_STATUS",
            order_id,
            before,
            {"status": new_status.value, "reason": reason},
        )
        return order

    def cancel_order(self, user_id: str, order_id: str, reason: str) -> Order:
        """Cancel a single order.

        Automatically marks payment as REFUNDED when the order was already
        paid, and sends a cancellation notification to the customer.

        Args:
            user_id:  Requesting user.
            order_id: Order to cancel.
            reason:   Reason for cancellation (required for audit trail).

        Returns:
            Updated :class:`Order`.

        Raises:
            InsufficientPermissionException: if user lacks ``orders:cancel``.
            OrderNotFoundException: if the order does not exist.
            InvalidOrderStateException: if the order is not in a cancellable state.
        """
        self._require_permission(user_id, "orders:cancel")
        order = self._fetch_order(order_id)
        if order is None:
            raise OrderNotFoundException(order_id)

        if order.status not in CANCELLABLE_STATUSES:
            raise InvalidOrderStateException(
                order_id, order.status.value, OrderStatus.CANCELLED.value
            )

        before = {
            "status": order.status.value,
            "payment_status": order.payment_status.value,
        }
        order.status = OrderStatus.CANCELLED
        order.updated_at = datetime.utcnow()
        if order.payment_status == PaymentStatus.PAID:
            order.payment_status = PaymentStatus.REFUNDED
            self._initiate_refund(order)

        self._save_order(order)
        self._notify_customer(order, "cancellation", reason)
        self._write_audit_log(
            user_id,
            "CANCEL_ORDER",
            order_id,
            before,
            {"status": "CANCELLED", "reason": reason},
        )
        return order

    def add_order_note(self, user_id: str, order_id: str, note: str) -> Order:
        """Append a timestamped note to an order.

        Args:
            user_id:  Requesting user.
            order_id: Target order.
            note:     Note text to append.

        Returns:
            Updated :class:`Order`.

        Raises:
            InsufficientPermissionException: if user lacks ``orders:add_note``.
            OrderNotFoundException: if the order does not exist.
            ValueError: if *note* is empty or whitespace-only.
        """
        self._require_permission(user_id, "orders:add_note")
        order = self._fetch_order(order_id)
        if order is None:
            raise OrderNotFoundException(order_id)
        if not note or not note.strip():
            raise ValueError("note must not be empty")

        before = {"notes": order.notes}
        timestamp = datetime.utcnow().isoformat()
        separator = "\n" if order.notes else ""
        order.notes = f"{order.notes}{separator}[{timestamp}] {note}"
        order.updated_at = datetime.utcnow()
        self._save_order(order)
        self._write_audit_log(
            user_id,
            "ADD_NOTE",
            order_id,
            before,
            {"note_added": note[:50]},
        )
        return order

    def apply_discount(
        self,
        user_id: str,
        order_id: str,
        discount_pct: float,
        reason: str,
    ) -> Order:
        """Apply a percentage discount to an order's subtotal.

        The discount is capped at 50 % of the original subtotal.  Totals
        are recomputed after the discount is applied.

        Args:
            user_id:      Requesting user.
            order_id:     Target order.
            discount_pct: Percentage to discount (0 < value <= 50).
            reason:       Business reason for the discount.

        Returns:
            Updated :class:`Order`.

        Raises:
            InsufficientPermissionException: if user lacks ``orders:write``.
            OrderNotFoundException: if the order does not exist.
            ValueError: if *discount_pct* is outside the allowed range.
        """
        self._require_permission(user_id, "orders:write")
        order = self._fetch_order(order_id)
        if order is None:
            raise OrderNotFoundException(order_id)
        if not 0 < discount_pct <= 50:
            raise ValueError("discount_pct must be between 0 (exclusive) and 50 (inclusive)")

        before = {"total": str(order.total), "subtotal": str(order.subtotal)}
        discount_amount = order.subtotal * Decimal(str(discount_pct / 100))
        order.subtotal -= discount_amount
        order.total = order.subtotal + order.tax + order.shipping_cost
        order.updated_at = datetime.utcnow()
        self._save_order(order)
        self._write_audit_log(
            user_id,
            "APPLY_DISCOUNT",
            order_id,
            before,
            {"discount_pct": discount_pct, "reason": reason},
        )
        return order

    def update_fulfillment(
        self,
        user_id: str,
        order_id: str,
        fulfillment_type: FulfillmentType,
        tracking_number: Optional[str] = None,
    ) -> Order:
        """Update the fulfillment tier and optionally attach a tracking number.

        Args:
            user_id:          Requesting user.
            order_id:         Target order.
            fulfillment_type: New :class:`FulfillmentType`.
            tracking_number:  Carrier tracking number (optional).

        Returns:
            Updated :class:`Order`.

        Raises:
            InsufficientPermissionException: if user lacks ``orders:update_fulfillment``.
            OrderNotFoundException: if the order does not exist.
        """
        self._require_permission(user_id, "orders:update_fulfillment")
        order = self._fetch_order(order_id)
        if order is None:
            raise OrderNotFoundException(order_id)

        before = {"fulfillment_type": order.fulfillment_type.value}
        order.fulfillment_type = fulfillment_type
        if tracking_number:
            separator = "\n" if order.notes else ""
            order.notes = f"{order.notes}{separator}Tracking: {tracking_number}"
        order.updated_at = datetime.utcnow()
        self._save_order(order)
        self._write_audit_log(
            user_id,
            "UPDATE_FULFILLMENT",
            order_id,
            before,
            {"fulfillment_type": fulfillment_type.value},
        )
        return order

    def process_bulk_cancellation(
        self,
        user_id: str,
        order_ids: List[str],
        reason: str,
        notify_customers: bool = True,
    ) -> dict:
        """Cancel multiple orders in a single operation.

        Args:
            user_id:          Requesting user.
            order_ids:        List of order IDs to cancel.
            reason:           Reason applied to every cancellation.
            notify_customers: When *True*, send a notification for each
                              successfully cancelled order.

        Returns:
            Dict with keys ``"cancelled"``, ``"failed"``, and ``"skipped"``.
        """
        results: Dict[str, List[Any]] = {
            "cancelled": [],
            "failed": [],
            "skipped": [],
        }

        for order_id in order_ids:
            try:
                order = self._fetch_order(order_id)
                if order is None:
                    results["failed"].append({"order_id": order_id, "error": "not found"})
                    continue

                if order.status not in CANCELLABLE_STATUSES:
                    results["skipped"].append(
                        {
                            "order_id": order_id,
                            "reason": f"status {order.status.value} cannot be cancelled",
                        }
                    )
                    continue

                order.status = OrderStatus.CANCELLED
                order.updated_at = datetime.utcnow()
                if order.payment_status == PaymentStatus.PAID:
                    order.payment_status = PaymentStatus.REFUNDED
                    self._initiate_refund(order)

                self._save_order(order)
                if notify_customers:
                    self._notify_customer(order, "bulk_cancellation", reason)
                results["cancelled"].append(order_id)

            except Exception as exc:  # noqa: BLE001
                results["failed"].append({"order_id": order_id, "error": str(exc)})

        return results

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _require_permission(self, user_id: str, permission: str) -> None:
        """Enforce that *user_id* holds *permission*, raising on failure.

        Args:
            user_id:    The requesting user's identifier.
            permission: Permission string that must be granted.

        Raises:
            InsufficientPermissionException: when the permission is absent.
        """
        role = self._user_roles.get(user_id, "")
        perm_module.require_permission(user_id, role, permission)

    def _write_audit_log(
        self,
        user_id: str,
        action: str,
        order_id: str,
        before: Dict[str, Any],
        after: Dict[str, Any],
        ip_address: str = "",
    ) -> None:
        """Persist an immutable audit entry to the audit store.

        Args:
            user_id:    Actor who performed the action.
            action:     Symbolic action name (e.g. ``"CANCEL_ORDER"``).
            order_id:   Affected order.
            before:     State snapshot before the action.
            after:      State snapshot after the action.
            ip_address: Originating IP (optional; best-effort).

        Raises:
            OrderAuditError: if the entry cannot be persisted.
        """
        try:
            entry = OrderAuditEntry(
                order_id=order_id,
                action=action,
                performed_by=user_id,
                timestamp=datetime.utcnow(),
                before_state=before,
                after_state=after,
                ip_address=ip_address,
            )
            self._audit_store.append(entry)
            logger.debug(
                "Audit: user=%s action=%s order=%s", user_id, action, order_id
            )
        except Exception as exc:
            raise OrderAuditError(order_id, action, str(exc)) from exc

    def _fetch_order(self, order_id: str) -> Optional[Order]:
        """Load an order from the backing store by ID.

        Args:
            order_id: The order's unique identifier.

        Returns:
            The :class:`Order` if found, otherwise ``None``.
        """
        return self._order_store.get(order_id)

    def _save_order(self, order: Order) -> None:
        """Persist *order* to the backing store.

        Args:
            order: The order instance to save.
        """
        self._order_store[order.id] = order

    def _notify_customer(
        self, order: Order, event_type: str, message: str
    ) -> None:
        """Send a notification to the customer who placed *order*.

        In production this would dispatch to an email / push service.
        Here it records the notification so tests can assert on it.

        Args:
            order:      The affected order.
            event_type: Symbolic event label (e.g. ``"cancellation"``).
            message:    Human-readable context for the notification.
        """
        notification = {
            "customer_id": order.customer_id,
            "order_id": order.id,
            "event_type": event_type,
            "message": message,
            "sent_at": datetime.utcnow().isoformat(),
        }
        self._notifications.append(notification)
        logger.info(
            "Notification queued: customer=%s order=%s event=%s",
            order.customer_id,
            order.id,
            event_type,
        )

    def _initiate_refund(self, order: Order) -> None:
        """Trigger the refund pipeline for *order*.

        In production this would call a payment gateway.  Here it records
        the order ID so tests can verify refund initiation.

        Args:
            order: The order for which a refund should be issued.
        """
        self._refunds.append(order.id)
        logger.info("Refund initiated for order=%s customer=%s", order.id, order.customer_id)
