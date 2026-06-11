"""
catalog/product_cache.py

Redis-backed product pricing cache.

Prices are stored under a key that encodes only the product ID — not the
customer tier.  This means the first tier to populate a product's cache entry
wins, and subsequent requests for *different* tiers will receive the cached
price regardless of whether that price is appropriate for their tier.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from decimal import Decimal
from typing import Dict, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from catalog.models import CustomerTier, Product

logger = logging.getLogger(__name__)


class ProductPricingCache:
    """Redis-backed cache for computed product prices.

    Cache keys use the pattern ``pricing:<product_id>`` — note that the
    customer tier is **not** included in the key.  Consequently all tiers share
    a single cached value per product.

    Parameters
    ----------
    redis_client:
        A Redis client instance (e.g. from ``redis-py``).  Must support the
        standard ``get``, ``setex``, ``delete``, ``scan_iter``, ``pipeline``,
        ``incr``, and ``expire`` methods.
    ttl_seconds:
        Time-to-live for cached price entries in seconds.  Defaults to 3600
        (one hour).
    """

    #: Prefix for all price cache keys.
    KEY_PREFIX = "pricing:"
    #: Prefix for manual price override keys.
    OVERRIDE_PREFIX = "pricing:override:"
    #: Redis key for the cache hit counter.
    HIT_COUNTER_KEY = "pricing:stats:hits"
    #: Redis key for the cache miss counter.
    MISS_COUNTER_KEY = "pricing:stats:misses"

    def __init__(self, redis_client, ttl_seconds: int = 3600) -> None:
        self._redis = redis_client
        self.ttl_seconds = ttl_seconds

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _product_key(self, product_id: str) -> str:
        """Return the Redis key used to store a product's cached price.

        The key is ``pricing:<product_id>``.  The customer tier is intentionally
        omitted, which means that the cached value is shared across all tiers.
        """
        return f"{self.KEY_PREFIX}{product_id}"

    def _override_key(self, product_id: str) -> str:
        """Return the Redis key used to store a price override."""
        return f"{self.OVERRIDE_PREFIX}{product_id}"

    def _increment_hit(self) -> None:
        try:
            self._redis.incr(self.HIT_COUNTER_KEY)
        except Exception:
            logger.debug("Failed to increment hit counter", exc_info=True)

    def _increment_miss(self) -> None:
        try:
            self._redis.incr(self.MISS_COUNTER_KEY)
        except Exception:
            logger.debug("Failed to increment miss counter", exc_info=True)

    # ------------------------------------------------------------------
    # Core cache operations
    # ------------------------------------------------------------------

    def cache_product_price(
        self,
        product_id: str,
        price_data: dict,
        user_tier: "CustomerTier",
    ) -> None:
        """Serialize *price_data* to JSON and store it in Redis.

        Cache key: ``pricing:<product_id>``

        Note: the *user_tier* parameter is accepted for call-site compatibility
        but is **not** incorporated into the cache key.  All tiers therefore
        share the same cached entry for a given product.

        Parameters
        ----------
        product_id:
            Identifier of the product being cached.
        price_data:
            Dictionary of price-related fields to cache.  Must be JSON-serialisable.
        user_tier:
            The tier of the user whose price is being cached.  Ignored when
            constructing the Redis key.
        """
        key = self._product_key(product_id)
        payload = json.dumps(price_data, default=str)
        try:
            self._redis.setex(key, self.ttl_seconds, payload)
            logger.debug("Cached price for product %s (tier=%s)", product_id, user_tier)
        except Exception:
            logger.warning(
                "Failed to cache price for product %s", product_id, exc_info=True
            )

    def get_cached_price(
        self,
        product_id: str,
        user_tier: "CustomerTier",
    ) -> Optional[dict]:
        """Return the cached price data for *product_id*, or ``None`` on a miss.

        Cache key: ``pricing:<product_id>``

        The *user_tier* parameter is accepted for call-site compatibility but is
        **not** used when constructing the Redis key.  The returned value may
        therefore belong to a different tier than *user_tier*.

        Parameters
        ----------
        product_id:
            Identifier of the product whose cached price is requested.
        user_tier:
            The tier of the requesting user.  Not used to look up the key.

        Returns
        -------
        dict or None
            Deserialized price data, or ``None`` if no entry exists.
        """
        key = self._product_key(product_id)
        try:
            raw = self._redis.get(key)
        except Exception:
            logger.warning(
                "Redis error fetching cached price for product %s", product_id, exc_info=True
            )
            self._increment_miss()
            return None

        if raw is None:
            logger.debug("Cache miss for product %s (tier=%s)", product_id, user_tier)
            self._increment_miss()
            return None

        logger.debug("Cache hit for product %s (tier=%s)", product_id, user_tier)
        self._increment_hit()
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Corrupted cache entry for product %s; evicting", product_id)
            self._redis.delete(key)
            return None

    def invalidate_product(self, product_id: str) -> bool:
        """Delete the cached price for *product_id*.

        Parameters
        ----------
        product_id:
            Identifier of the product whose cache entry should be removed.

        Returns
        -------
        bool
            ``True`` if a key was deleted, ``False`` if it did not exist.
        """
        key = self._product_key(product_id)
        try:
            deleted = self._redis.delete(key)
            return bool(deleted)
        except Exception:
            logger.warning(
                "Failed to invalidate cache for product %s", product_id, exc_info=True
            )
            return False

    def invalidate_all(self) -> int:
        """Scan for and delete all ``pricing:*`` keys.

        Returns
        -------
        int
            Number of keys deleted.
        """
        pattern = f"{self.KEY_PREFIX}*"
        deleted = 0
        try:
            keys = list(self._redis.scan_iter(pattern))
            if keys:
                pipe = self._redis.pipeline()
                for key in keys:
                    pipe.delete(key)
                results = pipe.execute()
                deleted = sum(bool(r) for r in results)
        except Exception:
            logger.warning("Failed to invalidate all pricing keys", exc_info=True)
        logger.info("Invalidated %d pricing cache keys", deleted)
        return deleted

    # ------------------------------------------------------------------
    # Cache warming
    # ------------------------------------------------------------------

    def warm_cache(
        self,
        products: List["Product"],
        tier: "CustomerTier",
        pricing_engine,
    ) -> int:
        """Pre-populate the cache for a list of products.

        For each product in *products* the price is computed via
        ``pricing_engine.calculate(product, tier, quantity=1)`` and stored
        under the tier-agnostic key ``pricing:<product_id>``.

        Parameters
        ----------
        products:
            Products to pre-warm.
        tier:
            Customer tier passed to ``pricing_engine.calculate``.
        pricing_engine:
            An object with a ``calculate(product, tier, quantity) -> Decimal``
            method.

        Returns
        -------
        int
            Number of products successfully cached.
        """
        cached_count = 0
        for product in products:
            if not product.active:
                continue
            try:
                price = pricing_engine.calculate(product, tier, quantity=1)
                price_data = {
                    "final_price": str(price),
                    "tier": tier.value,
                    "product_id": product.id,
                    "warmed_at": datetime.utcnow().isoformat(),
                }
                self.cache_product_price(product.id, price_data, tier)
                cached_count += 1
            except Exception:
                logger.warning(
                    "Failed to warm cache for product %s", product.id, exc_info=True
                )
        logger.info("Warmed cache for %d / %d products", cached_count, len(products))
        return cached_count

    # ------------------------------------------------------------------
    # Statistics
    # ------------------------------------------------------------------

    def get_cache_stats(self) -> dict:
        """Return cache hit/miss statistics.

        Returns
        -------
        dict
            Keys: ``hit_count`` (int), ``miss_count`` (int), ``hit_rate`` (float).
        """
        try:
            raw_hits = self._redis.get(self.HIT_COUNTER_KEY)
            raw_misses = self._redis.get(self.MISS_COUNTER_KEY)
        except Exception:
            logger.warning("Failed to fetch cache stats from Redis", exc_info=True)
            return {"hit_count": 0, "miss_count": 0, "hit_rate": 0.0}

        hit_count = int(raw_hits) if raw_hits else 0
        miss_count = int(raw_misses) if raw_misses else 0
        total = hit_count + miss_count
        hit_rate = hit_count / total if total > 0 else 0.0
        return {
            "hit_count": hit_count,
            "miss_count": miss_count,
            "hit_rate": round(hit_rate, 4),
        }

    def reset_stats(self) -> None:
        """Reset the hit and miss counters to zero."""
        try:
            self._redis.delete(self.HIT_COUNTER_KEY)
            self._redis.delete(self.MISS_COUNTER_KEY)
        except Exception:
            logger.warning("Failed to reset cache stats", exc_info=True)

    # ------------------------------------------------------------------
    # Price overrides
    # ------------------------------------------------------------------

    def set_price_override(
        self,
        product_id: str,
        price: Decimal,
        override_reason: str,
        expires_at: datetime,
    ) -> None:
        """Store a manual price override with a specific expiry time.

        Cache key: ``pricing:override:<product_id>``

        Parameters
        ----------
        product_id:
            Product whose price is being overridden.
        price:
            The override price (exact Decimal).
        override_reason:
            Human-readable reason for the override (e.g. ``"Flash sale"``).
        expires_at:
            Absolute UTC datetime at which the override expires.
        """
        key = self._override_key(product_id)
        ttl_remaining = int((expires_at - datetime.utcnow()).total_seconds())
        if ttl_remaining <= 0:
            logger.warning(
                "Price override for product %s has already expired; not stored",
                product_id,
            )
            return
        payload = json.dumps(
            {
                "price": str(price),
                "override_reason": override_reason,
                "expires_at": expires_at.isoformat(),
                "product_id": product_id,
            }
        )
        try:
            self._redis.setex(key, ttl_remaining, payload)
            logger.info(
                "Set price override for product %s: %s (reason=%r, expires=%s)",
                product_id,
                price,
                override_reason,
                expires_at,
            )
        except Exception:
            logger.warning(
                "Failed to set price override for product %s", product_id, exc_info=True
            )

    def get_price_override(self, product_id: str) -> Optional[dict]:
        """Return the active price override for *product_id*, or ``None``."""
        key = self._override_key(product_id)
        try:
            raw = self._redis.get(key)
        except Exception:
            logger.warning(
                "Redis error fetching override for product %s", product_id, exc_info=True
            )
            return None
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Corrupted override for product %s; evicting", product_id)
            self._redis.delete(key)
            return None

    # ------------------------------------------------------------------
    # Bulk / utility operations
    # ------------------------------------------------------------------

    def get_all_cached_product_ids(self) -> List[str]:
        """Return all product IDs that currently have a cached price.

        Scans for keys matching ``pricing:*`` (excluding override and stats
        keys) and extracts the product ID from each key.

        Returns
        -------
        list of str
        """
        pattern = f"{self.KEY_PREFIX}*"
        product_ids: List[str] = []
        try:
            for key in self._redis.scan_iter(pattern):
                key_str = key.decode("utf-8") if isinstance(key, bytes) else key
                # Exclude sub-namespaces: "pricing:override:..." and "pricing:stats:..."
                suffix = key_str[len(self.KEY_PREFIX):]
                if not suffix.startswith("override:") and not suffix.startswith("stats:"):
                    product_ids.append(suffix)
        except Exception:
            logger.warning("Failed to scan product cache keys", exc_info=True)
        return product_ids

    def bulk_get_prices(
        self,
        product_ids: List[str],
        user_tier: "CustomerTier",
    ) -> Dict[str, Optional[dict]]:
        """Fetch cached prices for multiple products in one round-trip.

        Uses a Redis pipeline to retrieve all keys simultaneously.  For each
        product ID the returned dictionary maps to the deserialized price dict
        or ``None`` on a cache miss.

        Parameters
        ----------
        product_ids:
            List of product identifiers to look up.
        user_tier:
            The requesting user's tier.  Not used in key construction — all
            tiers share the same cached entry per product.

        Returns
        -------
        dict mapping product_id -> price_data or None
        """
        if not product_ids:
            return {}

        keys = [self._product_key(pid) for pid in product_ids]
        results: Dict[str, Optional[dict]] = {}

        try:
            pipe = self._redis.pipeline()
            for key in keys:
                pipe.get(key)
            raw_values = pipe.execute()
        except Exception:
            logger.warning("Pipeline bulk_get_prices failed; falling back to misses", exc_info=True)
            return {pid: None for pid in product_ids}

        for product_id, raw in zip(product_ids, raw_values):
            if raw is None:
                self._increment_miss()
                results[product_id] = None
            else:
                self._increment_hit()
                try:
                    results[product_id] = json.loads(raw)
                except json.JSONDecodeError:
                    logger.warning(
                        "Corrupted bulk cache entry for product %s; treating as miss",
                        product_id,
                    )
                    self._redis.delete(self._product_key(product_id))
                    results[product_id] = None

        return results
