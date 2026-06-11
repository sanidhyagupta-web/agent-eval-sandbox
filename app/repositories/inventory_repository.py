"""
Data access layer for InventoryItem entities.
All database interactions are encapsulated here; no other layer touches SQLAlchemy directly.
"""
from typing import List, Optional, Tuple

from sqlalchemy import or_, and_, func
from sqlalchemy.orm import Session

from app.models import InventoryItem, StockMovement


class InventoryRepository:
    """Repository for InventoryItem CRUD and query operations."""

    def __init__(self, db_session: Session):
        self.db = db_session

    # ------------------------------------------------------------------
    # Basic lookups
    # ------------------------------------------------------------------

    def get_by_id(self, item_id: int) -> Optional[InventoryItem]:
        """Fetch a single InventoryItem by primary key, or None if not found."""
        return (
            self.db.query(InventoryItem)
            .filter(InventoryItem.id == item_id, InventoryItem.is_active == True)
            .first()
        )

    def get_by_sku(self, sku: str) -> Optional[InventoryItem]:
        """Fetch a single InventoryItem by SKU (case-insensitive), or None."""
        return (
            self.db.query(InventoryItem)
            .filter(
                func.lower(InventoryItem.sku) == sku.lower(),
                InventoryItem.is_active == True,
            )
            .first()
        )

    # ------------------------------------------------------------------
    # Listing / pagination
    # ------------------------------------------------------------------

    def list_by_warehouse(
        self,
        warehouse_id: int,
        page: int = 1,
        page_size: int = 20,
    ) -> Tuple[List[InventoryItem], int]:
        """Return a paginated list of items in the given warehouse plus total count."""
        base_query = self.db.query(InventoryItem).filter(
            InventoryItem.warehouse_id == warehouse_id,
            InventoryItem.is_active == True,
        )
        total = base_query.count()
        items = (
            base_query.order_by(InventoryItem.sku)
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return items, total

    def list_all(
        self,
        page: int = 1,
        page_size: int = 20,
    ) -> Tuple[List[InventoryItem], int]:
        """Return a paginated list of all active items."""
        base_query = self.db.query(InventoryItem).filter(InventoryItem.is_active == True)
        total = base_query.count()
        items = (
            base_query.order_by(InventoryItem.sku)
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return items, total

    # ------------------------------------------------------------------
    # Mutations
    # ------------------------------------------------------------------

    def update_quantity(self, item_id: int, delta: int) -> InventoryItem:
        """
        Apply *delta* to InventoryItem.quantity.
        Raises ValueError if the item is not found or if the resulting
        quantity would be negative.
        Returns the updated item (already flushed to the session).
        """
        item = self.get_by_id(item_id)
        if item is None:
            raise ValueError(f"InventoryItem with id={item_id} not found.")
        new_qty = item.quantity + delta
        if new_qty < 0:
            raise ValueError(
                f"Insufficient stock for item {item_id}: "
                f"current={item.quantity}, delta={delta}."
            )
        item.quantity = new_qty
        self.db.flush()
        return item

    def create_stock_movement(
        self,
        item: InventoryItem,
        delta: int,
        quantity_before: int,
        movement_type: str,
        reason: Optional[str],
        adjusted_by: Optional[str],
        reference_number: Optional[str] = None,
    ) -> StockMovement:
        """Persist a StockMovement audit record and return it."""
        movement = StockMovement(
            inventory_item_id=item.id,
            warehouse_id=item.warehouse_id,
            movement_type=movement_type,
            delta=delta,
            quantity_before=quantity_before,
            quantity_after=item.quantity,
            reason=reason,
            adjusted_by=adjusted_by,
            reference_number=reference_number,
        )
        self.db.add(movement)
        self.db.flush()
        return movement

    def bulk_update(self, updates: List[dict]) -> int:
        """
        Apply multiple quantity adjustments atomically.

        Each element of *updates* is a dict with keys:
            item_id (int), delta (int), reason (str), adjusted_by (str)

        Returns the number of successfully updated items.
        Raises ValueError on the first validation failure (rolls back partial work
        via the caller's transaction boundary).
        """
        updated_count = 0
        for upd in updates:
            item_id = upd["item_id"]
            delta = upd["delta"]
            item = self.get_by_id(item_id)
            if item is None:
                raise ValueError(f"InventoryItem with id={item_id} not found.")
            qty_before = item.quantity
            item = self.update_quantity(item_id, delta)
            self.create_stock_movement(
                item=item,
                delta=delta,
                quantity_before=qty_before,
                movement_type="bulk_adjustment",
                reason=upd.get("reason"),
                adjusted_by=upd.get("adjusted_by"),
            )
            updated_count += 1
        self.db.commit()
        return updated_count

    # ------------------------------------------------------------------
    # Reporting
    # ------------------------------------------------------------------

    def find_low_stock(self, threshold: int) -> List[InventoryItem]:
        """Return all active items whose quantity is at or below *threshold*."""
        return (
            self.db.query(InventoryItem)
            .filter(
                InventoryItem.is_active == True,
                InventoryItem.quantity <= threshold,
            )
            .order_by(InventoryItem.quantity)
            .all()
        )

    def get_warehouse_summary(self):
        """
        Return per-warehouse aggregates: item count and total quantity.
        Result is a list of Row objects with (warehouse_id, item_count, total_qty).
        """
        return (
            self.db.query(
                InventoryItem.warehouse_id,
                func.count(InventoryItem.id).label("item_count"),
                func.sum(InventoryItem.quantity).label("total_qty"),
            )
            .filter(InventoryItem.is_active == True)
            .group_by(InventoryItem.warehouse_id)
            .all()
        )

    def get_category_summary(self):
        """Return per-category aggregates."""
        return (
            self.db.query(
                InventoryItem.category,
                func.count(InventoryItem.id).label("item_count"),
                func.sum(InventoryItem.quantity).label("total_qty"),
            )
            .filter(InventoryItem.is_active == True)
            .group_by(InventoryItem.category)
            .order_by(InventoryItem.category)
            .all()
        )

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    def search(
        self,
        query: str,
        filters: dict,
        page: int = 1,
        page_size: int = 20,
    ) -> Tuple[List[InventoryItem], int]:
        """
        Full-text style search across name and SKU with optional column filters.

        Supported *filters* keys:
            warehouse_id (int)
            category (str)
            min_qty (int)
            max_qty (int)
            supplier_id (int)
            is_active (bool, default True)
        """
        base = self.db.query(InventoryItem)

        # Apply text search
        if query:
            pattern = f"%{query}%"
            base = base.filter(
                or_(
                    InventoryItem.name.ilike(pattern),
                    InventoryItem.sku.ilike(pattern),
                    InventoryItem.description.ilike(pattern),
                )
            )

        # Apply structured filters
        is_active = filters.get("is_active", True)
        base = base.filter(InventoryItem.is_active == is_active)

        warehouse_id = filters.get("warehouse_id")
        if warehouse_id is not None:
            base = base.filter(InventoryItem.warehouse_id == int(warehouse_id))

        category = filters.get("category")
        if category:
            base = base.filter(InventoryItem.category == category)

        min_qty = filters.get("min_qty")
        if min_qty is not None:
            base = base.filter(InventoryItem.quantity >= int(min_qty))

        max_qty = filters.get("max_qty")
        if max_qty is not None:
            base = base.filter(InventoryItem.quantity <= int(max_qty))

        supplier_id = filters.get("supplier_id")
        if supplier_id is not None:
            base = base.filter(InventoryItem.supplier_id == int(supplier_id))

        total = base.count()
        items = (
            base.order_by(InventoryItem.name)
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return items, total

    def get_ordered_for_export(self) -> List[InventoryItem]:
        """Return all active items ordered by SKU, used for bulk exports."""
        return (
            self.db.query(InventoryItem)
            .filter(InventoryItem.is_active == True)
            .order_by(InventoryItem.sku)
            .all()
        )
