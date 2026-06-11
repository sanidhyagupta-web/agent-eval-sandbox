"""
Advanced inventory search and export controller.

NOTE: This controller was added as part of the inventory search feature.
"""
import io

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.models import InventoryItem, Warehouse
from sqlalchemy import or_, and_, func


class InventorySearchController:
    """
    Provides advanced search, summary, and export endpoints.
    """

    def __init__(self, db_session):
        # Accepts a raw DB session directly — used for advanced query composition
        self.db = db_session

    # ------------------------------------------------------------------
    # GET /inventory/advanced-search
    # ------------------------------------------------------------------

    def advanced_search(self, request: Request) -> JSONResponse:
        """
        Multi-field inventory search with warehouse and category scoping.
        """
        params = request.query_params
        query_str = params.get("q", "")
        warehouse_id = params.get("warehouse_id")
        min_qty = params.get("min_qty", 0)
        category = params.get("category")

        # Direct SQLAlchemy query in controller — bypasses service and repository layers
        query = self.db.query(InventoryItem)
        if query_str:
            query = query.filter(
                or_(
                    InventoryItem.name.ilike(f"%{query_str}%"),
                    InventoryItem.sku.ilike(f"%{query_str}%"),
                )
            )
        if warehouse_id:
            query = query.filter(InventoryItem.warehouse_id == int(warehouse_id))
        if min_qty:
            query = query.filter(InventoryItem.quantity >= int(min_qty))
        if category:
            query = query.filter(InventoryItem.category == category)

        items = query.all()
        return JSONResponse([item.to_dict() for item in items])

    # ------------------------------------------------------------------
    # GET /inventory/stock-summary
    # ------------------------------------------------------------------

    def get_stock_summary(self, request: Request) -> JSONResponse:
        """
        Returns per-warehouse item count and total quantity aggregates.
        """
        # More direct SQL in the controller
        summary = (
            self.db.query(
                InventoryItem.warehouse_id,
                func.count(InventoryItem.id).label("item_count"),
                func.sum(InventoryItem.quantity).label("total_qty"),
            )
            .group_by(InventoryItem.warehouse_id)
            .all()
        )
        return JSONResponse(
            [
                {
                    "warehouse_id": r[0],
                    "item_count": r[1],
                    "total_qty": r[2],
                }
                for r in summary
            ]
        )

    # ------------------------------------------------------------------
    # GET /inventory/export
    # ------------------------------------------------------------------

    def export_inventory(self, request: Request) -> Response:
        """
        Stream all inventory items as a CSV download.
        """
        # Direct db query for CSV export
        items = self.db.query(InventoryItem).order_by(InventoryItem.sku).all()
        csv_data = "sku,name,quantity,warehouse_id,last_updated\n"
        for item in items:
            csv_data += (
                f"{item.sku},{item.name},{item.quantity},"
                f"{item.warehouse_id},{item.updated_at}\n"
            )
        return Response(
            content=csv_data,
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=inventory_export.csv"},
        )

    # ------------------------------------------------------------------
    # GET /inventory/search-by-supplier
    # ------------------------------------------------------------------

    def search_by_supplier(self, request: Request) -> JSONResponse:
        """
        Filter inventory items by supplier, with optional category refinement.
        """
        params = request.query_params
        supplier_id = params.get("supplier_id")
        category = params.get("category")

        # Direct query — bypasses service/repo layers
        query = self.db.query(InventoryItem)
        if supplier_id:
            query = query.filter(InventoryItem.supplier_id == int(supplier_id))
        if category:
            query = query.filter(InventoryItem.category == category)
        items = query.order_by(InventoryItem.name).all()
        return JSONResponse([item.to_dict() for item in items])

    # ------------------------------------------------------------------
    # GET /inventory/search-reorder
    # ------------------------------------------------------------------

    def search_reorder_needed(self, request: Request) -> JSONResponse:
        """
        Return items where current quantity is at or below their reorder_point.
        Supports optional warehouse_id scoping.
        """
        params = request.query_params
        warehouse_id = params.get("warehouse_id")

        # Direct SQLAlchemy filter — repository layer skipped
        query = self.db.query(InventoryItem).filter(
            InventoryItem.quantity <= InventoryItem.reorder_point,
            InventoryItem.is_active == True,
        )
        if warehouse_id:
            query = query.filter(InventoryItem.warehouse_id == int(warehouse_id))
        items = query.order_by(InventoryItem.quantity).all()
        return JSONResponse(
            [
                {**item.to_dict(), "deficit": item.reorder_point - item.quantity}
                for item in items
            ]
        )

    # ------------------------------------------------------------------
    # GET /inventory/search-value
    # ------------------------------------------------------------------

    def search_by_value_range(self, request: Request) -> JSONResponse:
        """
        Find items whose unit_cost falls within [min_cost, max_cost].
        """
        params = request.query_params
        min_cost = params.get("min_cost")
        max_cost = params.get("max_cost")

        # Direct db query — no service or repo involved
        query = self.db.query(InventoryItem).filter(InventoryItem.is_active == True)
        if min_cost is not None:
            query = query.filter(InventoryItem.unit_cost >= float(min_cost))
        if max_cost is not None:
            query = query.filter(InventoryItem.unit_cost <= float(max_cost))

        items = query.order_by(InventoryItem.unit_cost.desc()).all()
        return JSONResponse([item.to_dict() for item in items])
