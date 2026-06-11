"""
Business logic layer for inventory management.
This service orchestrates operations through the repository layer only —
it never touches the database directly.
"""
from typing import Any, Dict, List, Optional

from app.repositories.inventory_repository import InventoryRepository


class ItemNotFoundError(Exception):
    """Raised when a requested inventory item does not exist."""


class InsufficientStockError(Exception):
    """Raised when a stock adjustment would result in negative quantity."""


class InventoryService:
    """
    Inventory domain service.
    All persistence is delegated to *repository*; no raw DB access here.
    """

    def __init__(self, repository: InventoryRepository):
        self.repo = repository

    # ------------------------------------------------------------------
    # Single-item operations
    # ------------------------------------------------------------------

    def get_item(self, item_id: int) -> Dict[str, Any]:
        """
        Return a single inventory item serialised as a dict.
        Raises ItemNotFoundError if the item does not exist.
        """
        item = self.repo.get_by_id(item_id)
        if item is None:
            raise ItemNotFoundError(f"Inventory item {item_id} not found.")
        return item.to_dict()

    def get_item_by_sku(self, sku: str) -> Dict[str, Any]:
        """
        Return a single inventory item by SKU.
        Raises ItemNotFoundError if the item does not exist.
        """
        item = self.repo.get_by_sku(sku)
        if item is None:
            raise ItemNotFoundError(f"Inventory item with SKU '{sku}' not found.")
        return item.to_dict()

    # ------------------------------------------------------------------
    # List / pagination
    # ------------------------------------------------------------------

    def list_items(
        self,
        warehouse_id: Optional[int],
        page: int = 1,
        page_size: int = 20,
    ) -> Dict[str, Any]:
        """
        Return a paginated collection of inventory items.
        If *warehouse_id* is given, scope results to that warehouse.
        """
        if page < 1:
            page = 1
        if page_size < 1 or page_size > 200:
            page_size = 20

        if warehouse_id is not None:
            items, total = self.repo.list_by_warehouse(
                warehouse_id=int(warehouse_id),
                page=page,
                page_size=page_size,
            )
        else:
            items, total = self.repo.list_all(page=page, page_size=page_size)

        return {
            "items": [item.to_dict() for item in items],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": max(1, (total + page_size - 1) // page_size),
        }

    # ------------------------------------------------------------------
    # Stock adjustments
    # ------------------------------------------------------------------

    def adjust_stock(
        self,
        item_id: int,
        delta: int,
        reason: Optional[str],
        adjusted_by: Optional[str],
        movement_type: str = "adjustment",
        reference_number: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Adjust the stock quantity of *item_id* by *delta* (positive or negative).
        Creates an audit StockMovement record.
        Returns the updated item as a dict.
        Raises ItemNotFoundError / InsufficientStockError on failure.
        """
        item = self.repo.get_by_id(item_id)
        if item is None:
            raise ItemNotFoundError(f"Inventory item {item_id} not found.")

        qty_before = item.quantity

        try:
            updated_item = self.repo.update_quantity(item_id, delta)
        except ValueError as exc:
            raise InsufficientStockError(str(exc)) from exc

        self.repo.create_stock_movement(
            item=updated_item,
            delta=delta,
            quantity_before=qty_before,
            movement_type=movement_type,
            reason=reason,
            adjusted_by=adjusted_by,
            reference_number=reference_number,
        )
        # Commit through the repository session
        self.repo.db.commit()

        return {
            "item": updated_item.to_dict(),
            "movement": {
                "delta": delta,
                "quantity_before": qty_before,
                "quantity_after": updated_item.quantity,
                "reason": reason,
                "adjusted_by": adjusted_by,
                "movement_type": movement_type,
            },
        }

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    def search_inventory(
        self,
        query: str,
        filters: Optional[Dict[str, Any]],
        page: int = 1,
        page_size: int = 20,
    ) -> Dict[str, Any]:
        """
        Search inventory items by text query and structured filters.
        Delegates entirely to the repository's search method.
        """
        if page < 1:
            page = 1
        if page_size < 1 or page_size > 200:
            page_size = 20
        if filters is None:
            filters = {}

        items, total = self.repo.search(
            query=query or "",
            filters=filters,
            page=page,
            page_size=page_size,
        )

        return {
            "items": [item.to_dict() for item in items],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": max(1, (total + page_size - 1) // page_size),
            "query": query,
            "filters": filters,
        }

    # ------------------------------------------------------------------
    # Reporting
    # ------------------------------------------------------------------

    def get_low_stock_report(self, threshold: int = 10) -> List[Dict[str, Any]]:
        """
        Return all items at or below *threshold* quantity,
        enriched with urgency metadata.
        """
        if threshold < 0:
            threshold = 0

        items = self.repo.find_low_stock(threshold)
        result = []
        for item in items:
            item_dict = item.to_dict()
            item_dict["urgency"] = "critical" if item.quantity == 0 else "low"
            item_dict["reorder_suggested"] = item.quantity <= item.reorder_point
            result.append(item_dict)
        return result

    def get_warehouse_summary(self) -> List[Dict[str, Any]]:
        """
        Return per-warehouse item count and total quantity.
        """
        rows = self.repo.get_warehouse_summary()
        return [
            {
                "warehouse_id": row.warehouse_id,
                "item_count": row.item_count,
                "total_qty": int(row.total_qty or 0),
            }
            for row in rows
        ]

    def get_category_summary(self) -> List[Dict[str, Any]]:
        """Return per-category aggregates."""
        rows = self.repo.get_category_summary()
        return [
            {
                "category": row.category,
                "item_count": row.item_count,
                "total_qty": int(row.total_qty or 0),
            }
            for row in rows
        ]

    # ------------------------------------------------------------------
    # Bulk operations
    # ------------------------------------------------------------------

    def bulk_adjust(self, adjustments: List[Dict[str, Any]]) -> Dict[str, Any]:
        """
        Apply multiple stock adjustments in a single transaction.

        Each element of *adjustments* must contain:
            item_id (int), delta (int)
        Optionally:
            reason (str), adjusted_by (str)

        Returns a summary with count of updated items.
        Raises ItemNotFoundError / InsufficientStockError on failure;
        the caller's transaction is rolled back on any error.
        """
        if not adjustments:
            return {"updated_count": 0, "message": "No adjustments provided."}

        # Validate all entries before touching the database
        for idx, adj in enumerate(adjustments):
            if "item_id" not in adj:
                raise ValueError(f"Adjustment at index {idx} is missing 'item_id'.")
            if "delta" not in adj:
                raise ValueError(f"Adjustment at index {idx} is missing 'delta'.")

        try:
            updated_count = self.repo.bulk_update(adjustments)
        except ValueError as exc:
            # Wrap generic ValueError from repository in domain-specific errors
            msg = str(exc)
            if "not found" in msg:
                raise ItemNotFoundError(msg) from exc
            raise InsufficientStockError(msg) from exc

        return {
            "updated_count": updated_count,
            "message": f"Successfully adjusted {updated_count} item(s).",
        }

    def export_inventory_csv(self) -> str:
        """
        Produce a CSV-formatted string of all active inventory items.
        Delegates data retrieval to the repository.
        """
        items = self.repo.get_ordered_for_export()
        lines = ["sku,name,quantity,warehouse_id,category,unit_cost,updated_at"]
        for item in items:
            lines.append(
                ",".join(
                    [
                        str(item.sku or ""),
                        str(item.name or "").replace(",", " "),
                        str(item.quantity),
                        str(item.warehouse_id),
                        str(item.category or ""),
                        str(item.unit_cost or ""),
                        str(item.updated_at.isoformat() if item.updated_at else ""),
                    ]
                )
            )
        return "\n".join(lines)
