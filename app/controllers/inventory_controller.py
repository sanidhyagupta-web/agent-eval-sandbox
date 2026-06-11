"""
HTTP controller for standard inventory CRUD and stock management.
This controller follows the correct architecture: it calls the service layer only
and never accesses the database directly.
"""
import json

from starlette.requests import Request
from starlette.responses import JSONResponse

from app.services.inventory_service import (
    InventoryService,
    ItemNotFoundError,
    InsufficientStockError,
)


class InventoryController:
    """
    Handles HTTP requests for the inventory resource.
    Receives an InventoryService instance; never holds a DB session.
    """

    def __init__(self, inventory_service: InventoryService):
        self.service = inventory_service

    # ------------------------------------------------------------------
    # GET /inventory/{item_id}
    # ------------------------------------------------------------------

    def get_item(self, request: Request) -> JSONResponse:
        """Return a single inventory item by its integer ID."""
        try:
            item_id = int(request.path_params["item_id"])
        except (KeyError, ValueError):
            return JSONResponse({"error": "Invalid item_id."}, status_code=400)

        try:
            result = self.service.get_item(item_id)
        except ItemNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

        return JSONResponse(result)

    # ------------------------------------------------------------------
    # GET /inventory
    # ------------------------------------------------------------------

    def list_items(self, request: Request) -> JSONResponse:
        """
        Return a paginated list of inventory items.
        Accepts optional query params: warehouse_id, page, page_size.
        """
        params = request.query_params
        warehouse_id = params.get("warehouse_id")
        if warehouse_id is not None:
            try:
                warehouse_id = int(warehouse_id)
            except ValueError:
                return JSONResponse({"error": "warehouse_id must be an integer."}, status_code=400)

        try:
            page = int(params.get("page", 1))
            page_size = int(params.get("page_size", 20))
        except ValueError:
            return JSONResponse({"error": "page and page_size must be integers."}, status_code=400)

        result = self.service.list_items(warehouse_id, page, page_size)
        return JSONResponse(result)

    # ------------------------------------------------------------------
    # POST /inventory/{item_id}/adjust
    # ------------------------------------------------------------------

    async def adjust_stock(self, request: Request) -> JSONResponse:
        """
        Adjust the stock level of an item.
        Expects JSON body: {delta, reason, adjusted_by, movement_type?}
        """
        try:
            item_id = int(request.path_params["item_id"])
        except (KeyError, ValueError):
            return JSONResponse({"error": "Invalid item_id."}, status_code=400)

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body."}, status_code=400)

        delta = body.get("delta")
        if delta is None:
            return JSONResponse({"error": "'delta' is required."}, status_code=400)
        try:
            delta = int(delta)
        except (TypeError, ValueError):
            return JSONResponse({"error": "'delta' must be an integer."}, status_code=400)

        try:
            result = self.service.adjust_stock(
                item_id=item_id,
                delta=delta,
                reason=body.get("reason"),
                adjusted_by=body.get("adjusted_by"),
                movement_type=body.get("movement_type", "adjustment"),
                reference_number=body.get("reference_number"),
            )
        except ItemNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except InsufficientStockError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        return JSONResponse(result)

    # ------------------------------------------------------------------
    # GET /inventory/low-stock
    # ------------------------------------------------------------------

    def get_low_stock(self, request: Request) -> JSONResponse:
        """Return items at or below the given quantity threshold."""
        try:
            threshold = int(request.query_params.get("threshold", 10))
        except ValueError:
            return JSONResponse({"error": "threshold must be an integer."}, status_code=400)

        items = self.service.get_low_stock_report(threshold)
        return JSONResponse({"items": items, "count": len(items), "threshold": threshold})

    # ------------------------------------------------------------------
    # POST /inventory/bulk-adjust
    # ------------------------------------------------------------------

    async def bulk_adjust(self, request: Request) -> JSONResponse:
        """
        Bulk stock adjustment.
        Expects JSON body: {adjustments: [{item_id, delta, reason, adjusted_by}]}
        """
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body."}, status_code=400)

        adjustments = body.get("adjustments")
        if not isinstance(adjustments, list):
            return JSONResponse({"error": "'adjustments' must be a list."}, status_code=400)

        try:
            result = self.service.bulk_adjust(adjustments)
        except (ItemNotFoundError, InsufficientStockError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        return JSONResponse(result)

    # ------------------------------------------------------------------
    # GET /inventory/search
    # ------------------------------------------------------------------

    def search(self, request: Request) -> JSONResponse:
        """
        Search inventory via query params.
        Delegates to service.search_inventory — no DB access here.
        """
        params = request.query_params
        query_str = params.get("q", "")

        filters = {}
        warehouse_id = params.get("warehouse_id")
        if warehouse_id:
            try:
                filters["warehouse_id"] = int(warehouse_id)
            except ValueError:
                return JSONResponse({"error": "warehouse_id must be an integer."}, status_code=400)

        category = params.get("category")
        if category:
            filters["category"] = category

        min_qty = params.get("min_qty")
        if min_qty:
            try:
                filters["min_qty"] = int(min_qty)
            except ValueError:
                return JSONResponse({"error": "min_qty must be an integer."}, status_code=400)

        try:
            page = int(params.get("page", 1))
            page_size = int(params.get("page_size", 20))
        except ValueError:
            return JSONResponse({"error": "page and page_size must be integers."}, status_code=400)

        result = self.service.search_inventory(query_str, filters, page, page_size)
        return JSONResponse(result)

    # ------------------------------------------------------------------
    # GET /inventory/summary/warehouse
    # ------------------------------------------------------------------

    def warehouse_summary(self, request: Request) -> JSONResponse:
        """Return per-warehouse stock summary."""
        summary = self.service.get_warehouse_summary()
        return JSONResponse({"summary": summary})

    # ------------------------------------------------------------------
    # GET /inventory/summary/category
    # ------------------------------------------------------------------

    def category_summary(self, request: Request) -> JSONResponse:
        """Return per-category stock summary."""
        summary = self.service.get_category_summary()
        return JSONResponse({"summary": summary})
