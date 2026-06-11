"""
product_service.py
------------------
Product catalogue service.  Extends BaseService and follows the same
repository-wide pattern as UserService.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from .base_service import BaseService, ServiceException


# ---------------------------------------------------------------------------
# ProductService
# ---------------------------------------------------------------------------

class ProductService(BaseService):
    """
    Full CRUD and search capabilities for the product catalogue.

    All methods use:
      * super().__init__ called from __init__
      * self.logger.info / .error / .warning for all log output
      * self._wrap_error(...) for all application errors
      * try/except blocks that re-raise ServiceException and wrap every other
        exception as ServiceException
    """

    def __init__(self, db_session: Any, config: Dict[str, Any]) -> None:
        super().__init__(db_session, config)
        self._index: Dict[str, Any] = {}
        self.logger.info("ProductService ready")

    # ------------------------------------------------------------------
    # Read operations
    # ------------------------------------------------------------------

    def get_product(self, product_id: str) -> Dict[str, Any]:
        """Fetch a single product by primary key."""
        try:
            self.logger.info("Fetching product", product_id=product_id)
            if not product_id or not isinstance(product_id, str):
                raise self._wrap_error(
                    "INVALID_PRODUCT_ID",
                    "product_id must be a non-empty string",
                    {"product_id": str(product_id)},
                    http_status=422,
                )
            product = self.db.query("products").filter_by(id=product_id).first()
            if not product:
                raise self._not_found_error("Product", product_id)
            self.logger.debug("Product found", product_id=product_id)
            return product.to_dict()
        except ServiceException:
            raise
        except Exception as exc:
            self.logger.error(
                "Failed to fetch product", product_id=product_id, error=str(exc)
            )
            raise self._wrap_error(
                "DB_ERROR",
                "Database error while fetching product",
                {"original": str(exc)},
            )

    def list_products(
        self,
        page: int = 1,
        page_size: int = 20,
        category: Optional[str] = None,
        active_only: bool = True,
    ) -> Dict[str, Any]:
        """Return a paginated list of products with optional category filter."""
        try:
            self.logger.info(
                "Listing products",
                page=page,
                page_size=page_size,
                category=category,
                active_only=active_only,
            )
            if page < 1:
                raise self._wrap_error(
                    "INVALID_PAGE", "Page must be >= 1", {"page": page}, http_status=422
                )
            if page_size < 1 or page_size > 200:
                raise self._wrap_error(
                    "INVALID_PAGE_SIZE",
                    "page_size must be between 1 and 200",
                    {"page_size": page_size},
                    http_status=422,
                )
            offset = (page - 1) * page_size
            query = self.db.query("products")
            if active_only:
                query = query.filter_by(is_active=True)
            if category:
                query = query.filter_by(category=category)
            total = query.count()
            products = query.offset(offset).limit(page_size).all()
            self.logger.info(
                "Products listed",
                page=page,
                page_size=page_size,
                total=total,
                returned=len(products),
            )
            return {
                "products": [p.to_dict() for p in products],
                "total": total,
                "page": page,
                "page_size": page_size,
                "pages": max(1, -(-total // page_size)),
            }
        except ServiceException:
            raise
        except Exception as exc:
            self.logger.error("Failed to list products", error=str(exc))
            raise self._wrap_error(
                "DB_ERROR",
                "Database error while listing products",
                {"original": str(exc)},
            )

    def search_products(
        self,
        query_str: str,
        filters: Optional[Dict[str, Any]] = None,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        """Full-text search over product name, SKU, and description."""
        try:
            self.logger.info(
                "Searching products",
                query=query_str,
                limit=limit,
                filters=str(filters),
            )
            if not query_str or not query_str.strip():
                raise self._wrap_error(
                    "EMPTY_QUERY",
                    "Search query must not be empty",
                    {},
                    http_status=422,
                )
            if limit < 1 or limit > 500:
                raise self._wrap_error(
                    "INVALID_LIMIT",
                    "limit must be between 1 and 500",
                    {"limit": limit},
                    http_status=422,
                )
            results = self.db.full_text_search(
                "products",
                query_str.strip(),
                filters=filters or {},
                limit=limit,
            )
            self.logger.info(
                "Product search complete",
                query=query_str,
                returned=len(results),
            )
            return [r.to_dict() for r in results]
        except ServiceException:
            raise
        except Exception as exc:
            self.logger.error(
                "Failed to search products", query=query_str, error=str(exc)
            )
            raise self._wrap_error(
                "SEARCH_ERROR",
                "Error during product search",
                {"original": str(exc)},
            )

    def get_product_inventory(self, product_id: str) -> Dict[str, Any]:
        """Return current inventory levels and reservation data for a product."""
        try:
            self.logger.info(
                "Fetching product inventory", product_id=product_id
            )
            product = self.db.query("products").filter_by(id=product_id).first()
            if not product:
                raise self._not_found_error("Product", product_id)
            inventory = (
                self.db.query("inventory").filter_by(product_id=product_id).first()
            )
            if not inventory:
                raise self._wrap_error(
                    "INVENTORY_NOT_FOUND",
                    f"No inventory record for product '{product_id}'",
                    {"product_id": product_id},
                    http_status=404,
                )
            self.logger.debug(
                "Inventory fetched",
                product_id=product_id,
                available=inventory.available,
            )
            return inventory.to_dict()
        except ServiceException:
            raise
        except Exception as exc:
            self.logger.error(
                "Failed to fetch inventory",
                product_id=product_id,
                error=str(exc),
            )
            raise self._wrap_error(
                "DB_ERROR",
                "Database error while fetching inventory",
                {"original": str(exc)},
            )

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------

    def create_product(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Validate payload and insert a new product record."""
        try:
            self.logger.info(
                "Creating product", sku=payload.get("sku", "<none>")
            )
            required = {"name", "sku", "price", "category"}
            missing = required - set(payload.keys())
            if missing:
                raise self._wrap_error(
                    "MISSING_FIELDS",
                    f"Required fields missing: {', '.join(sorted(missing))}",
                    {"missing_fields": list(missing)},
                    http_status=422,
                )
            if not isinstance(payload["price"], (int, float)) or payload["price"] < 0:
                raise self._wrap_error(
                    "INVALID_PRICE",
                    "price must be a non-negative number",
                    {"price": payload["price"]},
                    http_status=422,
                )
            existing = (
                self.db.query("products")
                .filter_by(sku=payload["sku"])
                .first()
            )
            if existing:
                raise self._wrap_error(
                    "SKU_TAKEN",
                    f"A product with SKU '{payload['sku']}' already exists",
                    {"sku": payload["sku"]},
                    http_status=409,
                )
            product_id = str(uuid.uuid4())
            new_product = self.db.create(
                "products",
                {
                    "id": product_id,
                    "name": payload["name"],
                    "sku": payload["sku"],
                    "price": float(payload["price"]),
                    "category": payload["category"],
                    "description": payload.get("description", ""),
                    "tags": payload.get("tags", []),
                    "is_active": True,
                    "created_at": datetime.utcnow().isoformat(),
                },
            )
            self.db.commit()
            self.logger.info(
                "Product created", product_id=product_id, sku=payload["sku"]
            )
            return new_product.to_dict()
        except ServiceException:
            raise
        except Exception as exc:
            self.logger.error(
                "Failed to create product",
                sku=payload.get("sku"),
                error=str(exc),
            )
            raise self._wrap_error(
                "DB_ERROR",
                "Database error while creating product",
                {"original": str(exc)},
            )

    def update_product(
        self, product_id: str, updates: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Apply a partial update to an existing product."""
        try:
            self.logger.info(
                "Updating product",
                product_id=product_id,
                fields=list(updates.keys()),
            )
            product = (
                self.db.query("products").filter_by(id=product_id).first()
            )
            if not product:
                raise self._not_found_error("Product", product_id)
            read_only = {"id", "sku", "created_at"}
            illegal = read_only & set(updates.keys())
            if illegal:
                raise self._wrap_error(
                    "READ_ONLY_FIELDS",
                    f"Fields cannot be updated: {', '.join(sorted(illegal))}",
                    {"fields": list(illegal)},
                    http_status=422,
                )
            if "price" in updates:
                if (
                    not isinstance(updates["price"], (int, float))
                    or updates["price"] < 0
                ):
                    raise self._wrap_error(
                        "INVALID_PRICE",
                        "price must be a non-negative number",
                        {"price": updates["price"]},
                        http_status=422,
                    )
            updates["updated_at"] = datetime.utcnow().isoformat()
            for field_name, value in updates.items():
                setattr(product, field_name, value)
            self.db.commit()
            self.logger.info("Product updated", product_id=product_id)
            return product.to_dict()
        except ServiceException:
            raise
        except Exception as exc:
            self.logger.error(
                "Failed to update product",
                product_id=product_id,
                error=str(exc),
            )
            raise self._wrap_error(
                "DB_ERROR",
                "Database error while updating product",
                {"original": str(exc)},
            )

    def delete_product(
        self, product_id: str, hard_delete: bool = False
    ) -> Dict[str, Any]:
        """Soft-delete (default) or hard-delete a product."""
        try:
            self.logger.info(
                "Deleting product",
                product_id=product_id,
                hard_delete=hard_delete,
            )
            product = (
                self.db.query("products").filter_by(id=product_id).first()
            )
            if not product:
                raise self._not_found_error("Product", product_id)
            if hard_delete:
                self.db.delete(product)
                self.db.commit()
                self.logger.info("Product hard-deleted", product_id=product_id)
                return {
                    "deleted": True,
                    "product_id": product_id,
                    "hard_delete": True,
                }
            product.is_active = False
            product.deleted_at = datetime.utcnow().isoformat()
            self.db.commit()
            self.logger.info("Product soft-deleted", product_id=product_id)
            return {
                "deleted": True,
                "product_id": product_id,
                "hard_delete": False,
            }
        except ServiceException:
            raise
        except Exception as exc:
            self.logger.error(
                "Failed to delete product",
                product_id=product_id,
                error=str(exc),
            )
            raise self._wrap_error(
                "DB_ERROR",
                "Database error while deleting product",
                {"original": str(exc)},
            )

    # ------------------------------------------------------------------
    # Health override
    # ------------------------------------------------------------------

    def health_check(self) -> Dict[str, Any]:
        base = super().health_check()
        try:
            count = self.db.query("products").filter_by(is_active=True).count()
            base["active_products"] = count
        except Exception as exc:
            self.logger.warning("Health check DB query failed", error=str(exc))
            base["status"] = "degraded"
        return base
