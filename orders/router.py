"""
HTTP route handlers for the order management API.

Uses a lightweight FastAPI-style pattern.  Each handler:
  1. Extracts the authenticated user's ID from the request context.
  2. Delegates to :class:`OrderService`.
  3. Returns a JSON-serialisable dict wrapped in a response helper.

In a real application these would be registered with FastAPI / Flask via
decorators.  Here they are plain functions that accept a ``request``-like
dict so they can be exercised in unit tests without a running server.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, Optional

from orders.models import (
    FulfillmentType,
    InsufficientPermissionException,
    InvalidOrderStateException,
    OrderNotFoundException,
    OrderStatus,
)
from orders.service import OrderService

# ---------------------------------------------------------------------------
# Response helpers
# ---------------------------------------------------------------------------

def _ok(data: Any, status: int = 200) -> Dict[str, Any]:
    return {"status": status, "body": data}


def _err(message: str, status: int = 400) -> Dict[str, Any]:
    return {"status": status, "body": {"error": message}}


def _get_user_id(request: Dict[str, Any]) -> str:
    """Extract authenticated user ID from the request context."""
    user_id = (request.get("context") or {}).get("user_id") or request.get("user_id")
    if not user_id:
        raise ValueError("Unauthenticated request — user_id missing from context")
    return str(user_id)


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

class OrderRouter:
    """Collection of HTTP route handlers that delegate to :class:`OrderService`.

    Args:
        service: Shared :class:`OrderService` instance.
    """

    def __init__(self, service: OrderService) -> None:
        self._svc = service

    # ------------------------------------------------------------------
    # GET /orders/{id}
    # ------------------------------------------------------------------

    def get_order(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Retrieve a single order by ID.

        Path params:
            id (str): Order identifier.

        Returns:
            200 with order payload, or 404/403 on error.
        """
        try:
            user_id = _get_user_id(request)
            order_id = request["path_params"]["id"]
            order = self._svc.get_order(user_id, order_id)
            return _ok(order.to_dict())
        except OrderNotFoundException as exc:
            return _err(str(exc), 404)
        except InsufficientPermissionException as exc:
            return _err(str(exc), 403)
        except Exception as exc:
            return _err(str(exc), 500)

    # ------------------------------------------------------------------
    # POST /orders/{id}/cancel
    # ------------------------------------------------------------------

    def cancel_order(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Cancel a single order.

        Path params:
            id (str): Order identifier.

        Body:
            reason (str): Reason for cancellation.

        Returns:
            200 with updated order, or 404/403/409 on error.
        """
        try:
            user_id = _get_user_id(request)
            order_id = request["path_params"]["id"]
            body = request.get("body") or {}
            reason = body.get("reason", "")
            if not reason:
                return _err("reason is required", 422)
            order = self._svc.cancel_order(user_id, order_id, reason)
            return _ok(order.to_dict())
        except OrderNotFoundException as exc:
            return _err(str(exc), 404)
        except InsufficientPermissionException as exc:
            return _err(str(exc), 403)
        except InvalidOrderStateException as exc:
            return _err(str(exc), 409)
        except Exception as exc:
            return _err(str(exc), 500)

    # ------------------------------------------------------------------
    # POST /orders/bulk-cancel
    # ------------------------------------------------------------------

    def bulk_cancel_orders(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Cancel multiple orders in a single call.

        Body:
            order_ids (List[str]):    IDs of orders to cancel.
            reason (str):             Reason applied to all cancellations.
            notify_customers (bool):  Whether to notify customers (default True).

        Returns:
            200 with result summary dict.
        """
        try:
            user_id = _get_user_id(request)
            body = request.get("body") or {}
            order_ids = body.get("order_ids")
            reason = body.get("reason", "")
            notify = bool(body.get("notify_customers", True))

            if not order_ids or not isinstance(order_ids, list):
                return _err("order_ids must be a non-empty list", 422)
            if not reason:
                return _err("reason is required", 422)

            results = self._svc.process_bulk_cancellation(
                user_id, order_ids, reason, notify
            )
            return _ok(results)
        except InsufficientPermissionException as exc:
            return _err(str(exc), 403)
        except Exception as exc:
            return _err(str(exc), 500)

    # ------------------------------------------------------------------
    # PATCH /orders/{id}/status
    # ------------------------------------------------------------------

    def update_order_status(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Update an order's lifecycle status.

        Path params:
            id (str): Order identifier.

        Body:
            status (str):  New status value matching :class:`OrderStatus`.
            reason (str):  Optional reason for the change.

        Returns:
            200 with updated order, or 404/403/409/422 on error.
        """
        try:
            user_id = _get_user_id(request)
            order_id = request["path_params"]["id"]
            body = request.get("body") or {}
            raw_status = body.get("status")
            if not raw_status:
                return _err("status is required", 422)
            try:
                new_status = OrderStatus(raw_status.upper())
            except ValueError:
                return _err(f"Unknown status value: {raw_status}", 422)
            reason = body.get("reason", "")
            order = self._svc.update_order_status(user_id, order_id, new_status, reason)
            return _ok(order.to_dict())
        except OrderNotFoundException as exc:
            return _err(str(exc), 404)
        except InsufficientPermissionException as exc:
            return _err(str(exc), 403)
        except InvalidOrderStateException as exc:
            return _err(str(exc), 409)
        except Exception as exc:
            return _err(str(exc), 500)

    # ------------------------------------------------------------------
    # POST /orders/{id}/notes
    # ------------------------------------------------------------------

    def add_order_note(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Append a note to an order.

        Path params:
            id (str): Order identifier.

        Body:
            note (str): Text to append.

        Returns:
            200 with updated order, or 404/403/422 on error.
        """
        try:
            user_id = _get_user_id(request)
            order_id = request["path_params"]["id"]
            body = request.get("body") or {}
            note = body.get("note", "").strip()
            if not note:
                return _err("note must not be empty", 422)
            order = self._svc.add_order_note(user_id, order_id, note)
            return _ok(order.to_dict())
        except OrderNotFoundException as exc:
            return _err(str(exc), 404)
        except InsufficientPermissionException as exc:
            return _err(str(exc), 403)
        except Exception as exc:
            return _err(str(exc), 500)

    # ------------------------------------------------------------------
    # POST /orders/{id}/discount
    # ------------------------------------------------------------------

    def apply_discount(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Apply a percentage discount to an order.

        Path params:
            id (str): Order identifier.

        Body:
            discount_pct (float): Percentage discount (0 < x <= 50).
            reason (str):         Business justification.

        Returns:
            200 with updated order, or 404/403/422 on error.
        """
        try:
            user_id = _get_user_id(request)
            order_id = request["path_params"]["id"]
            body = request.get("body") or {}
            discount_pct = body.get("discount_pct")
            reason = body.get("reason", "")
            if discount_pct is None:
                return _err("discount_pct is required", 422)
            try:
                discount_pct = float(discount_pct)
            except (TypeError, ValueError):
                return _err("discount_pct must be a number", 422)
            if not reason:
                return _err("reason is required", 422)
            order = self._svc.apply_discount(user_id, order_id, discount_pct, reason)
            return _ok(order.to_dict())
        except OrderNotFoundException as exc:
            return _err(str(exc), 404)
        except InsufficientPermissionException as exc:
            return _err(str(exc), 403)
        except ValueError as exc:
            return _err(str(exc), 422)
        except Exception as exc:
            return _err(str(exc), 500)

    # ------------------------------------------------------------------
    # PATCH /orders/{id}/fulfillment
    # ------------------------------------------------------------------

    def update_fulfillment(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Update the fulfilment type for an order.

        Path params:
            id (str): Order identifier.

        Body:
            fulfillment_type (str):   New fulfillment tier.
            tracking_number (str):    Optional carrier tracking number.

        Returns:
            200 with updated order, or 404/403/422 on error.
        """
        try:
            user_id = _get_user_id(request)
            order_id = request["path_params"]["id"]
            body = request.get("body") or {}
            raw_type = body.get("fulfillment_type")
            if not raw_type:
                return _err("fulfillment_type is required", 422)
            try:
                fulfillment_type = FulfillmentType(raw_type.upper())
            except ValueError:
                return _err(f"Unknown fulfillment_type: {raw_type}", 422)
            tracking = body.get("tracking_number")
            order = self._svc.update_fulfillment(user_id, order_id, fulfillment_type, tracking)
            return _ok(order.to_dict())
        except OrderNotFoundException as exc:
            return _err(str(exc), 404)
        except InsufficientPermissionException as exc:
            return _err(str(exc), 403)
        except Exception as exc:
            return _err(str(exc), 500)
