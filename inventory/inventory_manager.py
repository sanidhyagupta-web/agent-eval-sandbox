"""
InventoryManager: stock reservation, confirmation, and audit trail management.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_TWO_PLACES = Decimal("0.01")


def _quantize(value: Decimal) -> Decimal:
    """Round a Decimal to two decimal places using ROUND_HALF_UP."""
    return value.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------


class InsufficientStockError(Exception):
    """Raised when a reservation cannot be created due to insufficient stock.

    Attributes:
        product_id: The product for which stock is insufficient.
        requested: Number of units requested.
        available: Number of units actually available.
    """

    def __init__(self, product_id: str, requested: int, available: int) -> None:
        self.product_id = product_id
        self.requested = requested
        self.available = available
        super().__init__(
            f"Insufficient stock for product {product_id}: "
            f"requested {requested}, available {available}."
        )


class ReservationNotFoundError(Exception):
    """Raised when a reservation ID cannot be located in the store."""

    def __init__(self, reservation_id: str) -> None:
        self.reservation_id = reservation_id
        super().__init__(f"Reservation '{reservation_id}' not found.")


class ReservationExpiredError(Exception):
    """Raised when an operation is attempted on an expired reservation."""

    def __init__(self, reservation_id: str, expired_at: datetime) -> None:
        self.reservation_id = reservation_id
        self.expired_at = expired_at
        super().__init__(
            f"Reservation '{reservation_id}' expired at {expired_at.isoformat()}."
        )


# ---------------------------------------------------------------------------
# Internal reservation structure
# ---------------------------------------------------------------------------


class _Reservation:
    """Internal representation of a stock reservation."""

    STATUS_ACTIVE = "active"
    STATUS_CONFIRMED = "confirmed"
    STATUS_RELEASED = "released"
    STATUS_EXPIRED = "expired"

    def __init__(
        self,
        reservation_id: str,
        product_id: str,
        quantity: int,
        order_id: str,
        expires_at: datetime,
    ) -> None:
        self.reservation_id = reservation_id
        self.product_id = product_id
        self.quantity = quantity
        self.order_id = order_id
        self.created_at: datetime = datetime.now(tz=timezone.utc)
        self.expires_at: datetime = expires_at
        self.status: str = self.STATUS_ACTIVE

    def is_expired(self) -> bool:
        return datetime.now(tz=timezone.utc) > self.expires_at and self.status == self.STATUS_ACTIVE


# ---------------------------------------------------------------------------
# InventoryManager
# ---------------------------------------------------------------------------


class InventoryManager:
    """Manages stock levels, reservations, adjustments, and valuations.

    The manager uses two in-memory stores (``stock_store`` and
    ``reservation_store``) that callers can inject for testing or replace
    with real database-backed implementations.

    Args:
        stock_store: Dict-like object mapping ``product_id`` to available
            quantity.  For multi-warehouse support, values may be nested
            dicts ``{warehouse_id: qty}``.
        reservation_store: Dict-like object mapping ``reservation_id`` to
            :class:`_Reservation` instances.
        adjustment_store: List-like store for audit trail entries.
        cost_store: Dict-like object providing historical cost batches for
            FIFO/LIFO valuation; maps ``product_id`` to a list of
            ``(qty, unit_cost)`` tuples in chronological order.
        reorder_thresholds: Maps ``product_id`` to ``(reorder_point, reorder_qty)``.
    """

    def __init__(
        self,
        stock_store: Optional[Dict[str, Any]] = None,
        reservation_store: Optional[Dict[str, _Reservation]] = None,
        adjustment_store: Optional[List[dict]] = None,
        cost_store: Optional[Dict[str, List[Tuple[int, Decimal]]]] = None,
        reorder_thresholds: Optional[Dict[str, Tuple[int, int]]] = None,
    ) -> None:
        self._stock: Dict[str, Any] = stock_store if stock_store is not None else {}
        self._reservations: Dict[str, _Reservation] = (
            reservation_store if reservation_store is not None else {}
        )
        self._adjustments: List[dict] = adjustment_store if adjustment_store is not None else []
        self._costs: Dict[str, List[Tuple[int, Decimal]]] = (
            cost_store if cost_store is not None else {}
        )
        self._reorder: Dict[str, Tuple[int, int]] = (
            reorder_thresholds if reorder_thresholds is not None else {}
        )

    # ------------------------------------------------------------------
    # Stock helpers
    # ------------------------------------------------------------------

    def _get_raw_quantity(
        self,
        product_id: str,
        warehouse_id: Optional[str] = None,
    ) -> int:
        """Return the raw stock quantity (before reservations)."""
        entry = self._stock.get(product_id, 0)
        if isinstance(entry, dict):
            if warehouse_id:
                return entry.get(warehouse_id, 0)
            return sum(entry.values())
        return int(entry)

    def _reserved_quantity(self, product_id: str) -> int:
        """Sum active (non-expired) reservation quantities for ``product_id``."""
        total = 0
        for res in self._reservations.values():
            if res.product_id == product_id and res.status == _Reservation.STATUS_ACTIVE:
                if not res.is_expired():
                    total += res.quantity
        return total

    # ------------------------------------------------------------------
    # reserve_stock
    # ------------------------------------------------------------------

    def reserve_stock(
        self,
        product_id: str,
        quantity: int,
        order_id: str,
        expires_minutes: int = 30,
    ) -> str:
        """Reserve a quantity of stock for an order.

        Checks that the requested quantity is available (raw stock minus
        existing active reservations).  Creates a timed reservation that
        expires after ``expires_minutes`` minutes.

        Args:
            product_id: Product to reserve.
            quantity: Number of units to reserve.
            order_id: Associated order identifier.
            expires_minutes: How many minutes before the reservation expires.

        Returns:
            A unique ``reservation_id`` string.

        Raises:
            InsufficientStockError: If available stock < requested quantity.
        """
        # Expire stale reservations first to free up any lapsed holds
        self.expire_stale_reservations()

        available = self.get_available_quantity(product_id)
        if available < quantity:
            raise InsufficientStockError(product_id, quantity, available)

        reservation_id = str(uuid.uuid4())
        expires_at = datetime.now(tz=timezone.utc) + timedelta(minutes=expires_minutes)
        reservation = _Reservation(
            reservation_id=reservation_id,
            product_id=product_id,
            quantity=quantity,
            order_id=order_id,
            expires_at=expires_at,
        )
        self._reservations[reservation_id] = reservation

        logger.info(
            "Reserved %d units of '%s' for order '%s' (reservation_id=%s, expires=%s).",
            quantity, product_id, order_id, reservation_id, expires_at.isoformat(),
        )
        return reservation_id

    # ------------------------------------------------------------------
    # release_reservation
    # ------------------------------------------------------------------

    def release_reservation(self, reservation_id: str) -> bool:
        """Cancel an active reservation, returning stock to the available pool.

        Args:
            reservation_id: ID of the reservation to release.

        Returns:
            True if released; False if the reservation was already in a
            terminal state (confirmed, released, expired).

        Raises:
            ReservationNotFoundError: If the reservation ID does not exist.
        """
        res = self._reservations.get(reservation_id)
        if res is None:
            raise ReservationNotFoundError(reservation_id)

        if res.status != _Reservation.STATUS_ACTIVE:
            logger.debug(
                "Cannot release reservation %s: current status is '%s'.",
                reservation_id, res.status,
            )
            return False

        res.status = _Reservation.STATUS_RELEASED
        logger.info("Released reservation %s (%d units of '%s').", reservation_id, res.quantity, res.product_id)
        return True

    # ------------------------------------------------------------------
    # confirm_reservation
    # ------------------------------------------------------------------

    def confirm_reservation(self, reservation_id: str) -> bool:
        """Convert a reservation into an actual stock deduction.

        Args:
            reservation_id: ID of the reservation to confirm.

        Returns:
            True if confirmed.  False if the reservation has expired.

        Raises:
            ReservationNotFoundError: If the reservation ID does not exist.
            ReservationExpiredError: If the reservation has already expired.
        """
        res = self._reservations.get(reservation_id)
        if res is None:
            raise ReservationNotFoundError(reservation_id)

        if res.is_expired():
            res.status = _Reservation.STATUS_EXPIRED
            raise ReservationExpiredError(reservation_id, res.expires_at)

        if res.status == _Reservation.STATUS_EXPIRED:
            return False

        if res.status != _Reservation.STATUS_ACTIVE:
            logger.debug(
                "Reservation %s is in state '%s' — cannot confirm.",
                reservation_id, res.status,
            )
            return False

        # Deduct from actual stock
        product_id = res.product_id
        raw = self._get_raw_quantity(product_id)
        new_qty = raw - res.quantity

        if isinstance(self._stock.get(product_id), dict):
            # Multi-warehouse: deduct from first warehouse that has enough
            for wh_id, wh_qty in list(self._stock[product_id].items()):
                if wh_qty >= res.quantity:
                    self._stock[product_id][wh_id] = wh_qty - res.quantity
                    break
        else:
            self._stock[product_id] = max(0, new_qty)

        res.status = _Reservation.STATUS_CONFIRMED

        # Audit trail
        self.process_stock_adjustment(
            product_id=product_id,
            delta=-res.quantity,
            reason=f"Confirmed reservation {reservation_id} for order {res.order_id}",
            adjusted_by="system",
        )
        logger.info(
            "Confirmed reservation %s: deducted %d units of '%s'.",
            reservation_id, res.quantity, product_id,
        )
        return True

    # ------------------------------------------------------------------
    # get_available_quantity
    # ------------------------------------------------------------------

    def get_available_quantity(
        self,
        product_id: str,
        warehouse_id: Optional[str] = None,
    ) -> int:
        """Return the quantity available for new reservations.

        Available = raw stock − active reservations (expired reservations
        are excluded).

        Args:
            product_id: Product to query.
            warehouse_id: Optional warehouse filter.

        Returns:
            Non-negative integer of available units.
        """
        raw = self._get_raw_quantity(product_id, warehouse_id)
        reserved = self._reserved_quantity(product_id)
        return max(0, raw - reserved)

    # ------------------------------------------------------------------
    # check_reorder_needed
    # ------------------------------------------------------------------

    def check_reorder_needed(self, product_id: str) -> Tuple[bool, int]:
        """Determine whether the product needs to be reordered.

        The reorder point and suggested quantity come from
        ``self._reorder``.  If no entry exists, defaults of
        ``(reorder_point=10, reorder_qty=50)`` are used.

        Args:
            product_id: Product to check.

        Returns:
            Tuple of ``(needs_reorder, suggested_reorder_qty)``.
        """
        reorder_point, suggested_qty = self._reorder.get(product_id, (10, 50))
        available = self.get_available_quantity(product_id)

        needs_reorder = available <= reorder_point
        if needs_reorder:
            logger.info(
                "Reorder needed for '%s': available=%d, reorder_point=%d, suggested_qty=%d.",
                product_id, available, reorder_point, suggested_qty,
            )
        return needs_reorder, suggested_qty

    # ------------------------------------------------------------------
    # process_stock_adjustment
    # ------------------------------------------------------------------

    def process_stock_adjustment(
        self,
        product_id: str,
        delta: int,
        reason: str,
        adjusted_by: str,
    ) -> str:
        """Record a manual stock adjustment and update the stock level.

        Positive ``delta`` increases stock; negative ``delta`` decreases it.
        A full audit record is appended to ``self._adjustments``.

        Args:
            product_id: Product to adjust.
            delta: Signed change in quantity (positive = restock, negative = shrinkage).
            reason: Human-readable reason for the adjustment.
            adjusted_by: User or system component making the adjustment.

        Returns:
            A unique ``adjustment_id`` for the audit record.
        """
        adjustment_id = str(uuid.uuid4())
        before_qty = self._get_raw_quantity(product_id)

        if isinstance(self._stock.get(product_id), dict):
            # Multi-warehouse: adjust first warehouse
            warehouses = self._stock[product_id]
            if warehouses:
                first_wh = next(iter(warehouses))
                warehouses[first_wh] = max(0, warehouses[first_wh] + delta)
        else:
            current = self._stock.get(product_id, 0)
            self._stock[product_id] = max(0, int(current) + delta)

        after_qty = self._get_raw_quantity(product_id)

        audit_entry = {
            "adjustment_id": adjustment_id,
            "product_id": product_id,
            "delta": delta,
            "before_qty": before_qty,
            "after_qty": after_qty,
            "reason": reason,
            "adjusted_by": adjusted_by,
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
        }
        self._adjustments.append(audit_entry)

        logger.info(
            "Stock adjustment for '%s': %+d (before=%d, after=%d) by '%s' — %s [id=%s].",
            product_id, delta, before_qty, after_qty, adjusted_by, reason, adjustment_id,
        )
        return adjustment_id

    # ------------------------------------------------------------------
    # expire_stale_reservations
    # ------------------------------------------------------------------

    def expire_stale_reservations(self) -> int:
        """Scan all active reservations and expire any that have passed their TTL.

        Expired reservations are marked with ``status = "expired"`` so their
        quantities are returned to the available pool.

        Returns:
            Count of reservations that were expired during this call.
        """
        expired_count = 0
        now = datetime.now(tz=timezone.utc)
        for res in self._reservations.values():
            if res.status == _Reservation.STATUS_ACTIVE and now > res.expires_at:
                res.status = _Reservation.STATUS_EXPIRED
                expired_count += 1
                logger.debug(
                    "Reservation %s for product '%s' expired (order '%s').",
                    res.reservation_id, res.product_id, res.order_id,
                )
        if expired_count:
            logger.info("Expired %d stale reservation(s).", expired_count)
        return expired_count

    # ------------------------------------------------------------------
    # get_stock_movements
    # ------------------------------------------------------------------

    def get_stock_movements(
        self,
        product_id: str,
        from_date: datetime,
        to_date: datetime,
    ) -> List[dict]:
        """Return audit trail entries for a product within a date range.

        Args:
            product_id: Product to query.
            from_date: Inclusive start of the date range (UTC).
            to_date: Inclusive end of the date range (UTC).

        Returns:
            List of adjustment dicts sorted by timestamp ascending.
        """
        # Ensure comparisons are timezone-aware
        if from_date.tzinfo is None:
            from_date = from_date.replace(tzinfo=timezone.utc)
        if to_date.tzinfo is None:
            to_date = to_date.replace(tzinfo=timezone.utc)

        movements = []
        for entry in self._adjustments:
            if entry["product_id"] != product_id:
                continue
            ts = datetime.fromisoformat(entry["timestamp"])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if from_date <= ts <= to_date:
                movements.append(entry)

        movements.sort(key=lambda e: e["timestamp"])
        return movements

    # ------------------------------------------------------------------
    # calculate_inventory_valuation
    # ------------------------------------------------------------------

    def calculate_inventory_valuation(
        self,
        warehouse_id: str,
        method: str = "FIFO",
    ) -> Decimal:
        """Calculate the total value of all inventory in a warehouse.

        Uses cost batches stored in ``self._costs`` (per product).  Each
        entry is a list of ``(quantity, unit_cost)`` tuples in the order
        stock was received.

        For **FIFO**: the oldest batches are assumed to be sold first, so
        remaining stock is valued using the most recent (last) batches.

        For **LIFO**: the newest batches are assumed to be sold first, so
        remaining stock is valued using the oldest (first) batches.

        For **WAC** (Weighted Average Cost): total cost / total units.

        Args:
            warehouse_id: Warehouse to value.
            method: One of ``"FIFO"``, ``"LIFO"``, ``"WAC"``.

        Returns:
            Total inventory value as a :class:`Decimal`.
        """
        total_value = Decimal("0")

        # Gather all products in this warehouse
        warehouse_products: Dict[str, int] = {}
        for product_id, stock_entry in self._stock.items():
            if isinstance(stock_entry, dict):
                qty = stock_entry.get(warehouse_id, 0)
            else:
                # Flat stock (no warehouse segregation) — include all
                qty = int(stock_entry)
            if qty > 0:
                warehouse_products[product_id] = qty

        for product_id, on_hand_qty in warehouse_products.items():
            batches = self._costs.get(product_id, [])
            if not batches:
                logger.debug("No cost batches for product '%s'; skipping valuation.", product_id)
                continue

            if method == "WAC":
                total_units = sum(b[0] for b in batches)
                total_cost = sum(b[0] * b[1] for b in batches)
                if total_units > 0:
                    avg_cost = total_cost / total_units
                    total_value += avg_cost * on_hand_qty

            elif method == "FIFO":
                # Oldest batches sold first → value remaining using most recent
                remaining = on_hand_qty
                for qty, unit_cost in reversed(batches):  # most recent first
                    if remaining <= 0:
                        break
                    use = min(remaining, qty)
                    total_value += unit_cost * use
                    remaining -= use

            elif method == "LIFO":
                # Newest batches sold first → value remaining using oldest
                remaining = on_hand_qty
                for qty, unit_cost in batches:  # oldest first
                    if remaining <= 0:
                        break
                    use = min(remaining, qty)
                    total_value += unit_cost * use
                    remaining -= use

            else:
                logger.warning("Unknown valuation method '%s'; skipping product '%s'.", method, product_id)

        return _quantize(total_value)
