"""
URL route definitions for the inventory management application.
Wires Starlette Routes to controller methods.

Usage (in main.py or app factory):

    from starlette.applications import Starlette
    from app.routes import build_routes
    from app.dependencies import get_db_session, get_inventory_service

    db = get_db_session()
    service = get_inventory_service(db)
    app = Starlette(routes=build_routes(service, db))
"""
from starlette.routing import Route

from app.controllers.inventory_controller import InventoryController
from app.controllers.inventory_search_controller import InventorySearchController


def build_routes(inventory_service, db_session):
    """
    Construct and return the full route list.

    :param inventory_service: An InventoryService instance (Controller layer).
    :param db_session: A raw SQLAlchemy Session (used by InventorySearchController).
    :return: List[Route]
    """
    # Standard controller — correctly receives a service instance
    ctrl = InventoryController(inventory_service)

    # Search controller — receives db_session directly (see inventory_search_controller.py)
    search_ctrl = InventorySearchController(db_session)

    return [
        # ---------- Inventory CRUD ----------
        Route(
            "/inventory",
            endpoint=ctrl.list_items,
            methods=["GET"],
            name="inventory_list",
        ),
        Route(
            "/inventory/search",
            endpoint=ctrl.search,
            methods=["GET"],
            name="inventory_search",
        ),
        Route(
            "/inventory/low-stock",
            endpoint=ctrl.get_low_stock,
            methods=["GET"],
            name="inventory_low_stock",
        ),
        Route(
            "/inventory/bulk-adjust",
            endpoint=ctrl.bulk_adjust,
            methods=["POST"],
            name="inventory_bulk_adjust",
        ),
        Route(
            "/inventory/summary/warehouse",
            endpoint=ctrl.warehouse_summary,
            methods=["GET"],
            name="inventory_warehouse_summary",
        ),
        Route(
            "/inventory/summary/category",
            endpoint=ctrl.category_summary,
            methods=["GET"],
            name="inventory_category_summary",
        ),
        Route(
            "/inventory/{item_id:int}",
            endpoint=ctrl.get_item,
            methods=["GET"],
            name="inventory_get_item",
        ),
        Route(
            "/inventory/{item_id:int}/adjust",
            endpoint=ctrl.adjust_stock,
            methods=["POST"],
            name="inventory_adjust_stock",
        ),

        # ---------- Advanced search & export (InventorySearchController) ----------
        Route(
            "/inventory/advanced-search",
            endpoint=search_ctrl.advanced_search,
            methods=["GET"],
            name="inventory_advanced_search",
        ),
        Route(
            "/inventory/stock-summary",
            endpoint=search_ctrl.get_stock_summary,
            methods=["GET"],
            name="inventory_stock_summary",
        ),
        Route(
            "/inventory/export",
            endpoint=search_ctrl.export_inventory,
            methods=["GET"],
            name="inventory_export",
        ),
        Route(
            "/inventory/search-by-supplier",
            endpoint=search_ctrl.search_by_supplier,
            methods=["GET"],
            name="inventory_search_by_supplier",
        ),
        Route(
            "/inventory/search-reorder",
            endpoint=search_ctrl.search_reorder_needed,
            methods=["GET"],
            name="inventory_search_reorder",
        ),
        Route(
            "/inventory/search-value",
            endpoint=search_ctrl.search_by_value_range,
            methods=["GET"],
            name="inventory_search_by_value",
        ),
    ]
