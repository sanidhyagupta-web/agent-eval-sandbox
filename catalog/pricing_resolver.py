"""
catalog/pricing_resolver.py

Checkout pricing resolver — resolves final prices for products and cart items
by consulting the cache first, then falling back to the pricing engine.

Known issue: the cache key used in :class:`ProductPricingCache` is
``pricing:<product_id>`` and does **not** encode the customer tier.  This
means that if a WHOLESALE user's price ($80) is cached first and then a RETAIL
user requests the same product, the resolver will return $80 to the RETAIL
user instead of the correct $100.  The fix is to include the tier in the cache
key (e.g. ``pricing:<product_id>:<tier>``).
"""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from typing import Dict, List, Optional, Tuple, TYPE_CHECKING

if TYPE_CHECKING:
    from catalog.models import CartItem, CustomerTier, Product
    from catalog.product_cache import ProductPricingCache

logger = logging.getLogger(__name__)


class PricingResolver:
    """Resolves final product prices for checkout.

    Resolution order:

    1. Check for an active price override (``pricing:override:<product_id>``).
    2. Check the shared price cache (``pricing:<product_id>``).  **Because the
       key does not encode the tier, a cached price for one tier may be
       returned to a user of a different tier.**
    3. On a cache miss, compute the price via the pricing engine and store the
       result in the cache.

    Parameters
    ----------
    cache:
        A :class:`~catalog.product_cache.ProductPricingCache` instance.
    pricing_engine:
        An object with a ``calculate(product, tier, quantity) -> Decimal``
        method (e.g. :class:`~catalog.pricing_engine.PricingEngine`).
    db_session:
        SQLAlchemy (or similar) session used for product lookups and price
        history queries.
    """

    def __init__(self, cache: "ProductPricingCache", pricing_engine, db_session) -> None:
        self.cache = cache
        self.pricing_engine = pricing_engine
        self.db = db_session

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _fetch_product(self, product_id: str) -> Optional["Product"]:
        """Load a :class:`~catalog.models.Product` from the database."""
        try:
            return self.db.query_product(product_id)
        except Exception:
            logger.warning("DB error fetching product %s", product_id, exc_info=True)
            return None

    def _fetch_recent_cart_product_ids(self, user_id: str) -> List[str]:
        """Return product IDs from the user's most recent cart."""
        try:
            return self.db.get_recent_cart_product_ids(user_id) or []
        except Exception:
            logger.warning(
                "DB error fetching cart for user %s", user_id, exc_info=True
            )
            return []

    # ------------------------------------------------------------------
    # Core resolution
    # ------------------------------------------------------------------

    def resolve_price(
        self,
        product_id: str,
        user_id: str,
        user_tier: "CustomerTier",
        quantity: int = 1,
    ) -> Decimal:
        """Resolve the final price for a single product.

        Steps:

        1. Check for an active price override in the cache.
        2. Check the shared price cache using key ``pricing:<product_id>``.
           **The tier is NOT part of the key**, so a price cached for one tier
           (e.g. WHOLESALE at $80) will be returned to any other tier
           (e.g. RETAIL, which should pay $100).
        3. On a cache miss: load the product from the database, compute the
           price via the pricing engine, store it in the cache, and return it.

        Parameters
        ----------
        product_id:
            Product to price.
        user_id:
            Identifier of the requesting user (used for logging and audit).
        user_tier:
            Customer tier of the requesting user.  Determines the discount
            applied when computing (but NOT when looking up the cached value).
        quantity:
            Number of units ordered.

        Returns
        -------
        Decimal
            Resolved per-unit price.
        """
        # Step 1 — check for a manual price override
        override = self.cache.get_price_override(product_id)
        if override is not None:
            logger.debug(
                "Using price override for product %s (user=%s, tier=%s): %s",
                product_id,
                user_id,
                user_tier,
                override["price"],
            )
            return Decimal(override["price"])

        # Step 2 — check the tier-agnostic cache
        # BUG: key is "pricing:<product_id>" with no tier component.
        # A price cached for WHOLESALE will be returned to RETAIL users.
        price_data = self.cache.get_cached_price(product_id, user_tier)
        if price_data is not None:
            logger.debug(
                "Cache hit for product %s (user=%s, requested_tier=%s, cached_tier=%s)",
                product_id,
                user_id,
                user_tier.value,
                price_data.get("tier", "unknown"),
            )
            return Decimal(price_data["final_price"])

        # Step 3 — cache miss: compute and store
        logger.debug(
            "Cache miss for product %s; computing price for tier=%s, qty=%d",
            product_id,
            user_tier,
            quantity,
        )
        product = self._fetch_product(product_id)
        if product is None:
            raise ValueError(f"Product not found: {product_id}")

        computed_price = self.pricing_engine.calculate(product, user_tier, quantity)

        price_data_to_cache = {
            "final_price": str(computed_price),
            "tier": user_tier.value,
            "product_id": product_id,
            "quantity": quantity,
            "cached_at": datetime.utcnow().isoformat(),
        }
        # Store under tier-agnostic key — future callers of any tier will hit this entry.
        self.cache.cache_product_price(product_id, price_data_to_cache, user_tier)

        return computed_price

    # ------------------------------------------------------------------
    # Cart operations
    # ------------------------------------------------------------------

    def resolve_cart_prices(
        self,
        items: List["CartItem"],
        user_id: str,
    ) -> List[Tuple["CartItem", Decimal]]:
        """Resolve prices for every item in a cart.

        Parameters
        ----------
        items:
            Cart line items.  Each item carries its own tier (which may differ
            from *user_id*'s tier in multi-account scenarios).
        user_id:
            Identifier of the requesting user.

        Returns
        -------
        list of (CartItem, Decimal)
            Each tuple pairs the original cart item with its resolved per-unit price.
        """
        resolved: List[Tuple["CartItem", Decimal]] = []
        for item in items:
            try:
                price = self.resolve_price(
                    product_id=item.product.id,
                    user_id=user_id,
                    user_tier=item.tier,
                    quantity=item.quantity,
                )
            except Exception:
                logger.error(
                    "Failed to resolve price for product %s (user=%s); using base_price",
                    item.product.id,
                    user_id,
                    exc_info=True,
                )
                price = item.product.base_price
            resolved.append((item, price))
        return resolved

    # ------------------------------------------------------------------
    # Price breakdown
    # ------------------------------------------------------------------

    def get_price_breakdown(
        self,
        product_id: str,
        user_tier: "CustomerTier",
        quantity: int,
    ) -> dict:
        """Return a detailed price breakdown for a product.

        Parameters
        ----------
        product_id:
            Product to analyse.
        user_tier:
            Customer tier for the discount calculation.
        quantity:
            Number of units (affects volume discount).

        Returns
        -------
        dict with keys:
            - ``base_price`` – list price before discounts
            - ``tier_discount_pct`` – tier discount as a percentage string
            - ``tier_discount_amount`` – absolute monetary discount
            - ``quantity_discount`` – additional volume discount
            - ``final_unit_price`` – per-unit price after all discounts
            - ``line_total`` – final_unit_price * quantity
        """
        product = self._fetch_product(product_id)
        if product is None:
            raise ValueError(f"Product not found: {product_id}")

        base = product.base_price
        tier_pct = self.pricing_engine.get_tier_discount_pct(user_tier)
        tier_discount_amount = (base * Decimal(str(tier_pct))).quantize(Decimal("0.01"))
        after_tier = base - tier_discount_amount

        volume_discount = self.pricing_engine.get_volume_discount(quantity, after_tier)
        final_unit_price = (after_tier - volume_discount).quantize(Decimal("0.01"))
        line_total = (final_unit_price * quantity).quantize(Decimal("0.01"))

        return {
            "base_price": str(base),
            "tier_discount_pct": f"{tier_pct * 100:.2f}%",
            "tier_discount_amount": str(tier_discount_amount),
            "quantity_discount": str(volume_discount),
            "final_unit_price": str(final_unit_price),
            "line_total": str(line_total),
        }

    # ------------------------------------------------------------------
    # Batch resolution
    # ------------------------------------------------------------------

    def batch_resolve(
        self,
        product_ids: List[str],
        user_tier: "CustomerTier",
    ) -> Dict[str, Decimal]:
        """Resolve prices for multiple products in bulk.

        Uses :meth:`~catalog.product_cache.ProductPricingCache.bulk_get_prices`
        for a single Redis round-trip, then computes prices for cache misses.

        Parameters
        ----------
        product_ids:
            Products to price.
        user_tier:
            Customer tier applied to all products.  Due to the tier-agnostic
            cache key the returned prices may not match *user_tier* for products
            that were previously cached under a different tier.

        Returns
        -------
        dict mapping product_id -> resolved Decimal price
        """
        cached_map = self.cache.bulk_get_prices(product_ids, user_tier)
        resolved: Dict[str, Decimal] = {}

        miss_ids: List[str] = []
        for product_id, price_data in cached_map.items():
            if price_data is not None:
                resolved[product_id] = Decimal(price_data["final_price"])
            else:
                miss_ids.append(product_id)

        for product_id in miss_ids:
            try:
                product = self._fetch_product(product_id)
                if product is None:
                    logger.warning("batch_resolve: product not found: %s", product_id)
                    continue
                computed = self.pricing_engine.calculate(product, user_tier, quantity=1)
                price_data_to_cache = {
                    "final_price": str(computed),
                    "tier": user_tier.value,
                    "product_id": product_id,
                    "cached_at": datetime.utcnow().isoformat(),
                }
                self.cache.cache_product_price(product_id, price_data_to_cache, user_tier)
                resolved[product_id] = computed
            except Exception:
                logger.error(
                    "batch_resolve: failed to compute price for %s", product_id, exc_info=True
                )

        return resolved

    # ------------------------------------------------------------------
    # Cache invalidation
    # ------------------------------------------------------------------

    def invalidate_user_price_cache(self, user_id: str) -> None:
        """Invalidate cached prices for all products in a user's recent cart.

        This is a best-effort operation; individual failures are logged but do
        not raise.

        Parameters
        ----------
        user_id:
            The user whose recent cart products should be evicted from cache.
        """
        product_ids = self._fetch_recent_cart_product_ids(user_id)
        if not product_ids:
            logger.debug("No recent cart products found for user %s; nothing to invalidate", user_id)
            return

        evicted = 0
        for product_id in product_ids:
            try:
                if self.cache.invalidate_product(product_id):
                    evicted += 1
            except Exception:
                logger.warning(
                    "Failed to invalidate cache for product %s (user=%s)",
                    product_id,
                    user_id,
                    exc_info=True,
                )
        logger.info(
            "Invalidated %d / %d price cache entries for user %s",
            evicted,
            len(product_ids),
            user_id,
        )

    # ------------------------------------------------------------------
    # Price history
    # ------------------------------------------------------------------

    def get_historical_price(
        self,
        product_id: str,
        at_datetime: datetime,
    ) -> Optional[Decimal]:
        """Return the effective price for a product at a specific point in time.

        Queries the ``price_history`` table (via ``db_session``) for the most
        recent entry at or before *at_datetime*.

        Parameters
        ----------
        product_id:
            Product to look up.
        at_datetime:
            The point in time for which the historical price is requested.

        Returns
        -------
        Decimal or None
            The historical price, or ``None`` if no record is found.
        """
        try:
            record = self.db.get_price_at(product_id, at_datetime)
            if record is None:
                return None
            return Decimal(str(record.price))
        except Exception:
            logger.warning(
                "Failed to fetch historical price for product %s at %s",
                product_id,
                at_datetime,
                exc_info=True,
            )
            return None

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------

    def explain_price(
        self,
        product_id: str,
        user_tier: "CustomerTier",
        quantity: int = 1,
    ) -> dict:
        """Return a human-readable explanation of how a price will be resolved.

        Useful for support tooling and debugging.

        Returns
        -------
        dict with keys ``cache_status``, ``tier_used``, ``computed_price``,
        ``breakdown``, and ``warnings``.
        """
        warnings: List[str] = []
        cached = self.cache.get_cached_price(product_id, user_tier)
        override = self.cache.get_price_override(product_id)

        if override:
            cache_status = "override"
            cached_tier = "N/A"
        elif cached:
            cache_status = "hit"
            cached_tier = cached.get("tier", "unknown")
            if cached_tier != user_tier.value:
                warnings.append(
                    f"Cached price was stored for tier '{cached_tier}' but requested "
                    f"for tier '{user_tier.value}'.  Prices may be incorrect."
                )
        else:
            cache_status = "miss"
            cached_tier = "N/A"

        try:
            breakdown = self.get_price_breakdown(product_id, user_tier, quantity)
        except Exception:
            breakdown = {}

        return {
            "cache_status": cache_status,
            "tier_used": user_tier.value,
            "cached_tier": cached_tier,
            "breakdown": breakdown,
            "warnings": warnings,
        }
