"""
Order management data models, enums, and custom exceptions.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Optional


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class OrderStatus(Enum):
    """Lifecycle states an order can occupy."""
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    PROCESSING = "PROCESSING"
    SHIPPED = "SHIPPED"
    DELIVERED = "DELIVERED"
    CANCELLED = "CANCELLED"
    REFUNDED = "REFUNDED"


class PaymentStatus(Enum):
    """Payment states for an order."""
    UNPAID = "UNPAID"
    PAID = "PAID"
    PARTIALLY_PAID = "PARTIALLY_PAID"
    REFUNDED = "REFUNDED"


class FulfillmentType(Enum):
    """Fulfilment / shipping tier."""
    STANDARD = "STANDARD"
    EXPRESS = "EXPRESS"
    OVERNIGHT = "OVERNIGHT"
    PICKUP = "PICKUP"


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------

@dataclass
class OrderItem:
    """A single line item within an order."""
    product_id: str
    sku: str
    name: str
    quantity: int
    unit_price: Decimal
    discount: Decimal
    line_total: Decimal

    def __post_init__(self) -> None:
        if self.quantity < 1:
            raise ValueError("OrderItem quantity must be at least 1")
        if self.unit_price < Decimal("0"):
            raise ValueError("unit_price cannot be negative")
        if self.discount < Decimal("0"):
            raise ValueError("discount cannot be negative")

    @classmethod
    def create(
        cls,
        product_id: str,
        sku: str,
        name: str,
        quantity: int,
        unit_price: Decimal,
        discount: Decimal = Decimal("0"),
    ) -> "OrderItem":
        line_total = (unit_price * quantity) - discount
        return cls(
            product_id=product_id,
            sku=sku,
            name=name,
            quantity=quantity,
            unit_price=unit_price,
            discount=discount,
            line_total=max(line_total, Decimal("0")),
        )


@dataclass
class Order:
    """Core order entity."""
    id: str
    customer_id: str
    status: OrderStatus
    items: List[dict]
    subtotal: Decimal
    tax: Decimal
    shipping_cost: Decimal
    total: Decimal
    payment_status: PaymentStatus
    fulfillment_type: FulfillmentType
    created_at: datetime
    updated_at: datetime
    notes: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            raise ValueError("Order id must not be empty")
        if not self.customer_id:
            raise ValueError("customer_id must not be empty")
        if self.subtotal < Decimal("0"):
            raise ValueError("subtotal cannot be negative")
        if self.tax < Decimal("0"):
            raise ValueError("tax cannot be negative")
        if self.shipping_cost < Decimal("0"):
            raise ValueError("shipping_cost cannot be negative")

    @classmethod
    def new(
        cls,
        customer_id: str,
        items: List[dict],
        subtotal: Decimal,
        tax: Decimal,
        shipping_cost: Decimal,
        fulfillment_type: FulfillmentType = FulfillmentType.STANDARD,
    ) -> "Order":
        now = datetime.utcnow()
        return cls(
            id=str(uuid.uuid4()),
            customer_id=customer_id,
            status=OrderStatus.PENDING,
            items=items,
            subtotal=subtotal,
            tax=tax,
            shipping_cost=shipping_cost,
            total=subtotal + tax + shipping_cost,
            payment_status=PaymentStatus.UNPAID,
            fulfillment_type=fulfillment_type,
            created_at=now,
            updated_at=now,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "customer_id": self.customer_id,
            "status": self.status.value,
            "items": self.items,
            "subtotal": str(self.subtotal),
            "tax": str(self.tax),
            "shipping_cost": str(self.shipping_cost),
            "total": str(self.total),
            "payment_status": self.payment_status.value,
            "fulfillment_type": self.fulfillment_type.value,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "notes": self.notes,
        }


@dataclass
class OrderAuditEntry:
    """Immutable audit trail record for every state-changing action."""
    order_id: str
    action: str
    performed_by: str
    timestamp: datetime
    before_state: Dict[str, Any]
    after_state: Dict[str, Any]
    ip_address: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order_id": self.order_id,
            "action": self.action,
            "performed_by": self.performed_by,
            "timestamp": self.timestamp.isoformat(),
            "before_state": self.before_state,
            "after_state": self.after_state,
            "ip_address": self.ip_address,
        }


# ---------------------------------------------------------------------------
# Custom Exceptions
# ---------------------------------------------------------------------------

class OrderNotFoundException(Exception):
    """Raised when an order cannot be located by ID."""
    def __init__(self, order_id: str) -> None:
        self.order_id = order_id
        super().__init__(f"Order '{order_id}' was not found.")


class InvalidOrderStateException(Exception):
    """Raised when a state transition is not permitted."""
    def __init__(self, order_id: str, from_status: str, to_status: str) -> None:
        self.order_id = order_id
        self.from_status = from_status
        self.to_status = to_status
        super().__init__(
            f"Cannot transition order '{order_id}' from {from_status} to {to_status}."
        )


class InsufficientPermissionException(Exception):
    """Raised when a user lacks the required permission for an operation."""
    def __init__(self, user_id: str, permission: str) -> None:
        self.user_id = user_id
        self.permission = permission
        super().__init__(
            f"User '{user_id}' does not have permission '{permission}'."
        )


class OrderAuditError(Exception):
    """Raised when writing an audit log entry fails."""
    def __init__(self, order_id: str, action: str, reason: str) -> None:
        self.order_id = order_id
        self.action = action
        super().__init__(
            f"Failed to write audit entry for action '{action}' on order '{order_id}': {reason}"
        )
