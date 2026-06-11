"""
Tests for InventoryService and InventoryController.
Uses unittest.mock to isolate the service from the repository layer.
"""
import pytest
from unittest.mock import MagicMock, patch, call
from types import SimpleNamespace


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------

def make_item(**kwargs):
    """Return a mock InventoryItem with sensible defaults."""
    defaults = dict(
        id=1,
        sku="SKU-001",
        name="Widget A",
        description="A standard widget",
        category="widgets",
        sub_category=None,
        unit_of_measure="each",
        unit_cost=5.00,
        unit_price=9.99,
        quantity=100,
        reserved_quantity=10,
        available_quantity=90,
        reorder_point=20,
        reorder_quantity=50,
        max_stock_level=500,
        warehouse_id=1,
        supplier_id=1,
        is_active=True,
        notes=None,
        created_at=None,
        updated_at=None,
    )
    defaults.update(kwargs)
    item = MagicMock()
    for k, v in defaults.items():
        setattr(item, k, v)
    item.to_dict.return_value = {k: v for k, v in defaults.items()}
    return item


def make_repository(item=None):
    """Return a mock InventoryRepository."""
    repo = MagicMock()
    _item = item or make_item()
    repo.get_by_id.return_value = _item
    repo.get_by_sku.return_value = _item
    repo.list_by_warehouse.return_value = ([_item], 1)
    repo.list_all.return_value = ([_item], 1)
    repo.update_quantity.return_value = _item
    repo.find_low_stock.return_value = [_item]
    repo.bulk_update.return_value = 1
    repo.search.return_value = ([_item], 1)
    repo.get_warehouse_summary.return_value = [
        SimpleNamespace(warehouse_id=1, item_count=5, total_qty=250)
    ]
    repo.get_category_summary.return_value = [
        SimpleNamespace(category="widgets", item_count=3, total_qty=150)
    ]
    repo.get_ordered_for_export.return_value = [_item]
    repo.create_stock_movement.return_value = MagicMock()
    repo.db = MagicMock()
    return repo


# ---------------------------------------------------------------------------
# InventoryService — get_item
# ---------------------------------------------------------------------------

class TestInventoryServiceGetItem:

    def setup_method(self):
        from app.services.inventory_service import InventoryService
        self.item = make_item()
        self.repo = make_repository(self.item)
        self.service = InventoryService(self.repo)

    def test_returns_dict_for_valid_id(self):
        result = self.service.get_item(1)
        assert isinstance(result, dict)
        assert result["id"] == 1

    def test_calls_repo_get_by_id(self):
        self.service.get_item(1)
        self.repo.get_by_id.assert_called_once_with(1)

    def test_raises_item_not_found_when_repo_returns_none(self):
        from app.services.inventory_service import ItemNotFoundError
        self.repo.get_by_id.return_value = None
        with pytest.raises(ItemNotFoundError):
            self.service.get_item(999)

    def test_returned_dict_contains_sku(self):
        result = self.service.get_item(1)
        assert result["sku"] == "SKU-001"


# ---------------------------------------------------------------------------
# InventoryService — list_items
# ---------------------------------------------------------------------------

class TestInventoryServiceListItems:

    def setup_method(self):
        from app.services.inventory_service import InventoryService
        self.item = make_item()
        self.repo = make_repository(self.item)
        self.service = InventoryService(self.repo)

    def test_returns_pagination_envelope(self):
        result = self.service.list_items(warehouse_id=1, page=1, page_size=20)
        assert "items" in result
        assert "total" in result
        assert "page" in result
        assert "total_pages" in result

    def test_delegates_to_list_by_warehouse_when_warehouse_id_given(self):
        self.service.list_items(warehouse_id=1, page=1, page_size=10)
        self.repo.list_by_warehouse.assert_called_once_with(
            warehouse_id=1, page=1, page_size=10
        )
        self.repo.list_all.assert_not_called()

    def test_delegates_to_list_all_when_no_warehouse(self):
        self.service.list_items(warehouse_id=None, page=1, page_size=10)
        self.repo.list_all.assert_called_once_with(page=1, page_size=10)
        self.repo.list_by_warehouse.assert_not_called()

    def test_clamps_page_to_minimum_1(self):
        result = self.service.list_items(warehouse_id=None, page=-5, page_size=20)
        assert result["page"] == 1

    def test_clamps_page_size_to_default_on_zero(self):
        result = self.service.list_items(warehouse_id=None, page=1, page_size=0)
        assert result["page_size"] == 20


# ---------------------------------------------------------------------------
# InventoryService — adjust_stock
# ---------------------------------------------------------------------------

class TestInventoryServiceAdjustStock:

    def setup_method(self):
        from app.services.inventory_service import InventoryService
        self.item = make_item(quantity=100)
        self.repo = make_repository(self.item)
        self.service = InventoryService(self.repo)

    def test_calls_update_quantity_with_correct_delta(self):
        self.service.adjust_stock(
            item_id=1, delta=-10, reason="sale", adjusted_by="user@example.com"
        )
        self.repo.update_quantity.assert_called_once_with(1, -10)

    def test_creates_stock_movement(self):
        self.service.adjust_stock(
            item_id=1, delta=20, reason="restock", adjusted_by="admin"
        )
        self.repo.create_stock_movement.assert_called_once()

    def test_raises_item_not_found_when_item_missing(self):
        from app.services.inventory_service import ItemNotFoundError
        self.repo.get_by_id.return_value = None
        with pytest.raises(ItemNotFoundError):
            self.service.adjust_stock(
                item_id=999, delta=-5, reason="shrinkage", adjusted_by="system"
            )

    def test_raises_insufficient_stock_on_value_error(self):
        from app.services.inventory_service import InsufficientStockError
        self.repo.update_quantity.side_effect = ValueError("Insufficient stock")
        with pytest.raises(InsufficientStockError):
            self.service.adjust_stock(
                item_id=1, delta=-999, reason="error", adjusted_by="system"
            )

    def test_commits_session_after_adjustment(self):
        self.service.adjust_stock(
            item_id=1, delta=5, reason="cycle count", adjusted_by="warehouse_mgr"
        )
        self.repo.db.commit.assert_called_once()

    def test_result_contains_movement_info(self):
        result = self.service.adjust_stock(
            item_id=1, delta=10, reason="receipt", adjusted_by="rcvr"
        )
        assert "movement" in result
        assert result["movement"]["delta"] == 10


# ---------------------------------------------------------------------------
# InventoryService — search_inventory
# ---------------------------------------------------------------------------

class TestInventoryServiceSearch:

    def setup_method(self):
        from app.services.inventory_service import InventoryService
        self.item = make_item()
        self.repo = make_repository(self.item)
        self.service = InventoryService(self.repo)

    def test_delegates_to_repo_search(self):
        self.service.search_inventory("widget", {"warehouse_id": 1}, page=1, page_size=10)
        self.repo.search.assert_called_once_with(
            query="widget", filters={"warehouse_id": 1}, page=1, page_size=10
        )

    def test_returns_pagination_envelope(self):
        result = self.service.search_inventory("widget", {}, page=1, page_size=20)
        assert "items" in result
        assert "total" in result
        assert "query" in result

    def test_handles_none_filters_gracefully(self):
        result = self.service.search_inventory("widget", None, page=1, page_size=20)
        # Should not raise; filters defaults to {}
        assert isinstance(result, dict)

    def test_items_are_serialised_to_dicts(self):
        result = self.service.search_inventory("", {})
        for item in result["items"]:
            assert isinstance(item, dict)


# ---------------------------------------------------------------------------
# InventoryService — get_low_stock_report
# ---------------------------------------------------------------------------

class TestInventoryServiceLowStock:

    def setup_method(self):
        from app.services.inventory_service import InventoryService
        self.item = make_item(quantity=5, reorder_point=20)
        self.repo = make_repository(self.item)
        self.service = InventoryService(self.repo)

    def test_delegates_to_find_low_stock(self):
        self.service.get_low_stock_report(threshold=10)
        self.repo.find_low_stock.assert_called_once_with(10)

    def test_result_includes_urgency_field(self):
        result = self.service.get_low_stock_report(threshold=10)
        assert len(result) == 1
        assert "urgency" in result[0]

    def test_critical_urgency_for_zero_quantity(self):
        zero_item = make_item(quantity=0, reorder_point=10)
        self.repo.find_low_stock.return_value = [zero_item]
        result = self.service.get_low_stock_report(threshold=5)
        assert result[0]["urgency"] == "critical"

    def test_low_urgency_for_nonzero_quantity(self):
        result = self.service.get_low_stock_report(threshold=10)
        assert result[0]["urgency"] == "low"

    def test_clamps_negative_threshold_to_zero(self):
        self.service.get_low_stock_report(threshold=-5)
        self.repo.find_low_stock.assert_called_once_with(0)


# ---------------------------------------------------------------------------
# InventoryService — bulk_adjust
# ---------------------------------------------------------------------------

class TestInventoryServiceBulkAdjust:

    def setup_method(self):
        from app.services.inventory_service import InventoryService
        self.item = make_item()
        self.repo = make_repository(self.item)
        self.service = InventoryService(self.repo)

    def test_delegates_to_repo_bulk_update(self):
        adjustments = [{"item_id": 1, "delta": 5, "reason": "recount", "adjusted_by": "admin"}]
        self.service.bulk_adjust(adjustments)
        self.repo.bulk_update.assert_called_once_with(adjustments)

    def test_returns_summary_with_updated_count(self):
        self.repo.bulk_update.return_value = 3
        result = self.service.bulk_adjust(
            [
                {"item_id": 1, "delta": 1},
                {"item_id": 2, "delta": 2},
                {"item_id": 3, "delta": -1},
            ]
        )
        assert result["updated_count"] == 3

    def test_empty_list_returns_zero_without_calling_repo(self):
        result = self.service.bulk_adjust([])
        assert result["updated_count"] == 0
        self.repo.bulk_update.assert_not_called()

    def test_raises_value_error_on_missing_item_id(self):
        with pytest.raises(ValueError, match="item_id"):
            self.service.bulk_adjust([{"delta": 5}])

    def test_raises_value_error_on_missing_delta(self):
        with pytest.raises(ValueError, match="delta"):
            self.service.bulk_adjust([{"item_id": 1}])


# ---------------------------------------------------------------------------
# InventoryController — unit tests via mock service
# ---------------------------------------------------------------------------

class TestInventoryControllerGetItem:

    def setup_method(self):
        from app.controllers.inventory_controller import InventoryController
        self.mock_service = MagicMock()
        self.mock_service.get_item.return_value = {"id": 1, "sku": "SKU-001"}
        self.controller = InventoryController(self.mock_service)

    def _make_request(self, item_id):
        req = MagicMock()
        req.path_params = {"item_id": item_id}
        return req

    def test_returns_200_for_valid_item(self):
        from starlette.responses import JSONResponse
        request = self._make_request(1)
        response = self.controller.get_item(request)
        assert isinstance(response, JSONResponse)
        assert response.status_code == 200

    def test_calls_service_get_item(self):
        request = self._make_request(42)
        self.controller.get_item(request)
        self.mock_service.get_item.assert_called_once_with(42)

    def test_returns_404_when_item_not_found(self):
        from app.services.inventory_service import ItemNotFoundError
        self.mock_service.get_item.side_effect = ItemNotFoundError("not found")
        request = self._make_request(999)
        response = self.controller.get_item(request)
        assert response.status_code == 404


class TestInventoryControllerListItems:

    def setup_method(self):
        from app.controllers.inventory_controller import InventoryController
        self.mock_service = MagicMock()
        self.mock_service.list_items.return_value = {
            "items": [], "total": 0, "page": 1, "page_size": 20, "total_pages": 1
        }
        self.controller = InventoryController(self.mock_service)

    def _make_request(self, params=None):
        req = MagicMock()
        req.query_params = params or {}
        return req

    def test_returns_200(self):
        request = self._make_request()
        response = self.controller.list_items(request)
        assert response.status_code == 200

    def test_passes_warehouse_id_to_service(self):
        request = self._make_request({"warehouse_id": "3", "page": "1"})
        self.controller.list_items(request)
        self.mock_service.list_items.assert_called_once_with(3, 1, 20)

    def test_passes_none_warehouse_id_when_omitted(self):
        request = self._make_request({})
        self.controller.list_items(request)
        call_args = self.mock_service.list_items.call_args
        assert call_args[0][0] is None


class TestInventoryControllerSearch:

    def setup_method(self):
        from app.controllers.inventory_controller import InventoryController
        self.mock_service = MagicMock()
        self.mock_service.search_inventory.return_value = {
            "items": [], "total": 0, "page": 1, "page_size": 20,
            "total_pages": 1, "query": "widget", "filters": {},
        }
        self.controller = InventoryController(self.mock_service)

    def _make_request(self, params=None):
        req = MagicMock()
        req.query_params = params or {}
        return req

    def test_passes_query_string_to_service(self):
        request = self._make_request({"q": "bolt", "page": "1", "page_size": "10"})
        self.controller.search(request)
        call_args = self.mock_service.search_inventory.call_args[0]
        assert call_args[0] == "bolt"

    def test_passes_category_filter(self):
        request = self._make_request({"category": "fasteners"})
        self.controller.search(request)
        call_args = self.mock_service.search_inventory.call_args[0]
        assert call_args[1].get("category") == "fasteners"

    def test_returns_400_on_invalid_warehouse_id(self):
        request = self._make_request({"warehouse_id": "not-an-int"})
        response = self.controller.search(request)
        assert response.status_code == 400
