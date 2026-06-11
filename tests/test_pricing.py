"""
tests/test_pricing.py

Unit tests for PricingEngine and ProductPricingCache.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, call, patch

import pytest

from catalog.models import (
    CartItem,
    CustomerTier,
    Product,
    ProductCategory,
    TIER_DISCOUNTS,
    get_tier_discount,
    tier_from_string,
)
from catalog.pricing_engine import PricingEngine, VOLUME_DISCOUNT_SCHEDULE
from catalog.product_cache import ProductPricingCache


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def sample_product() -> Product:
    return Product(
        id="prod-001",
        sku="SKU-ELEC-001",
        name="Wireless Headphones",
        base_price=Decimal("100.00"),
        category=ProductCategory.ELECTRONICS,
        active=True,
        weight_kg=0.35,
    )


@pytest.fixture
def apparel_product() -> Product:
    return Product(
        id="prod-002",
        sku="SKU-APP-001",
        name="Cotton T-Shirt",
        base_price=Decimal("25.00"),
        category=ProductCategory.APPAREL,
        active=True,
        weight_kg=0.2,
    )


@pytest.fixture
def inactive_product() -> Product:
    return Product(
        id="prod-inactive",
        sku="SKU-X",
        name="Discontinued Item",
        base_price=Decimal("50.00"),
        category=ProductCategory.BOOKS,
        active=False,
        weight_kg=0.1,
    )


@pytest.fixture
def engine() -> PricingEngine:
    return PricingEngine()


@pytest.fixture
def mock_redis():
    redis = MagicMock()
    redis.get.return_value = None
    redis.setex.return_value = True
    redis.delete.return_value = 1
    redis.scan_iter.return_value = iter([])
    redis.incr.return_value = 1
    pipe = MagicMock()
    pipe.execute.return_value = []
    redis.pipeline.return_value = pipe
    return redis


@pytest.fixture
def cache(mock_redis) -> ProductPricingCache:
    return ProductPricingCache(mock_redis, ttl_seconds=3600)


# ---------------------------------------------------------------------------
# Model tests
# ---------------------------------------------------------------------------

class TestProductModel:
    def test_base_price_coercion(self):
        p = Product(
            id="x", sku="S", name="N",
            base_price=99,  # int — should be coerced to Decimal
            category=ProductCategory.ELECTRONICS,
        )
        assert isinstance(p.base_price, Decimal)
        assert p.base_price == Decimal("99")

    def test_negative_base_price_raises(self):
        with pytest.raises(ValueError, match="non-negative"):
            Product(
                id="x", sku="S", name="N",
                base_price=Decimal("-1"),
                category=ProductCategory.FOOD,
            )

    def test_negative_weight_raises(self):
        with pytest.raises(ValueError, match="non-negative"):
            Product(
                id="x", sku="S", name="N",
                base_price=Decimal("10"),
                category=ProductCategory.FOOD,
                weight_kg=-0.1,
            )

    def test_default_active_true(self, sample_product):
        assert sample_product.active is True


class TestTierHelpers:
    def test_get_tier_discount_all_tiers(self):
        assert get_tier_discount(CustomerTier.RETAIL) == 0.0
        assert get_tier_discount(CustomerTier.SILVER) == 0.05
        assert get_tier_discount(CustomerTier.GOLD) == 0.10
        assert get_tier_discount(CustomerTier.WHOLESALE) == 0.20
        assert get_tier_discount(CustomerTier.DISTRIBUTOR) == 0.30

    def test_tier_from_string_case_insensitive(self):
        assert tier_from_string("retail") == CustomerTier.RETAIL
        assert tier_from_string("GOLD") == CustomerTier.GOLD
        assert tier_from_string("wholesale") == CustomerTier.WHOLESALE

    def test_tier_from_string_invalid(self):
        with pytest.raises(ValueError, match="Unknown tier"):
            tier_from_string("PLATINUM")


# ---------------------------------------------------------------------------
# PricingEngine tests
# ---------------------------------------------------------------------------

class TestPricingEngineCalculate:
    def test_retail_no_discount(self, engine, sample_product):
        price = engine.calculate(sample_product, CustomerTier.RETAIL, quantity=1)
        assert price == Decimal("100.00")

    def test_silver_five_pct_discount(self, engine, sample_product):
        price = engine.calculate(sample_product, CustomerTier.SILVER, quantity=1)
        assert price == Decimal("95.00")

    def test_gold_ten_pct_discount(self, engine, sample_product):
        price = engine.calculate(sample_product, CustomerTier.GOLD, quantity=1)
        assert price == Decimal("90.00")

    def test_wholesale_twenty_pct_discount(self, engine, sample_product):
        price = engine.calculate(sample_product, CustomerTier.WHOLESALE, quantity=1)
        assert price == Decimal("80.00")

    def test_distributor_thirty_pct_discount(self, engine, sample_product):
        price = engine.calculate(sample_product, CustomerTier.DISTRIBUTOR, quantity=1)
        assert price == Decimal("70.00")

    def test_inactive_product_raises(self, engine, inactive_product):
        with pytest.raises(ValueError, match="not active"):
            engine.calculate(inactive_product, CustomerTier.RETAIL, quantity=1)

    def test_result_is_decimal(self, engine, sample_product):
        result = engine.calculate(sample_product, CustomerTier.RETAIL)
        assert isinstance(result, Decimal)

    def test_two_decimal_places(self, engine):
        p = Product(
            id="x", sku="S", name="N",
            base_price=Decimal("33.333"),
            category=ProductCategory.HARDWARE,
        )
        result = engine.calculate(p, CustomerTier.RETAIL)
        assert result == result.quantize(Decimal("0.01"))

    def test_volume_discount_applied_for_large_quantity(self, engine, sample_product):
        # qty=100 triggers 7% volume discount on top of 0% tier discount
        base_after_tier = Decimal("100.00")
        vol_discount = base_after_tier * Decimal("0.07")
        expected = (base_after_tier - vol_discount).quantize(Decimal("0.01"))
        price = engine.calculate(sample_product, CustomerTier.RETAIL, quantity=100)
        assert price == expected


class TestGetVolumeDiscount:
    def test_no_discount_below_ten(self, engine):
        discount = engine.get_volume_discount(5, Decimal("100.00"))
        assert discount == Decimal("0")

    def test_one_pct_at_ten(self, engine):
        discount = engine.get_volume_discount(10, Decimal("100.00"))
        assert discount == Decimal("1.0000")

    def test_fifteen_pct_at_five_hundred(self, engine):
        discount = engine.get_volume_discount(500, Decimal("100.00"))
        assert discount == Decimal("15.0000")

    def test_volume_schedule_sorted(self):
        thresholds = [t for t, _ in VOLUME_DISCOUNT_SCHEDULE]
        assert thresholds == sorted(thresholds, reverse=True)


class TestCalculateTax:
    def test_known_region(self, engine):
        tax = engine.calculate_tax(Decimal("100.00"), "US-CA")
        assert tax == Decimal("7.25")

    def test_eu_region(self, engine):
        tax = engine.calculate_tax(Decimal("100.00"), "EU")
        assert tax == Decimal("20.00")

    def test_unknown_region_falls_back_to_default(self, engine):
        tax = engine.calculate_tax(Decimal("100.00"), "UNKNOWN")
        assert tax == Decimal("7.00")

    def test_case_insensitive_region(self, engine):
        tax_upper = engine.calculate_tax(Decimal("100.00"), "US-CA")
        tax_lower = engine.calculate_tax(Decimal("100.00"), "us-ca")
        assert tax_upper == tax_lower

    def test_inclusive_total(self, engine):
        total = engine.calculate_tax_inclusive_total(Decimal("100.00"), "US-CA")
        assert total == Decimal("107.25")


class TestApplyPromotion:
    def test_no_store_returns_original(self, engine, sample_product):
        price, msg = engine.apply_promotion(sample_product, "SAVE10", Decimal("100.00"))
        assert price == Decimal("100.00")
        assert "No promotion store" in msg

    def test_pct_promotion_applied(self, sample_product):
        store = MagicMock()
        store.get_promotion.return_value = {"type": "pct", "value": 10}
        engine = PricingEngine(promotion_store=store)
        price, msg = engine.apply_promotion(sample_product, "SAVE10", Decimal("100.00"))
        assert price == Decimal("90.00")

    def test_fixed_promotion_applied(self, sample_product):
        store = MagicMock()
        store.get_promotion.return_value = {"type": "fixed", "value": 15}
        engine = PricingEngine(promotion_store=store)
        price, msg = engine.apply_promotion(sample_product, "FLAT15", Decimal("100.00"))
        assert price == Decimal("85.00")

    def test_promo_not_found(self, sample_product):
        store = MagicMock()
        store.get_promotion.return_value = None
        engine = PricingEngine(promotion_store=store)
        price, msg = engine.apply_promotion(sample_product, "BADCODE", Decimal("100.00"))
        assert price == Decimal("100.00")
        assert "not found" in msg

    def test_promo_category_mismatch(self, sample_product):
        store = MagicMock()
        store.get_promotion.return_value = {
            "type": "pct", "value": 10,
            "categories": ["APPAREL"],
        }
        engine = PricingEngine(promotion_store=store)
        price, msg = engine.apply_promotion(sample_product, "APPAREL10", Decimal("100.00"))
        assert price == Decimal("100.00")
        assert "does not apply" in msg


class TestGetCompetitorPrice:
    def test_no_fetcher_returns_none(self, engine):
        assert engine.get_competitor_price("prod-001") is None

    def test_fetcher_returns_price(self):
        fetcher = MagicMock(return_value=Decimal("89.99"))
        engine = PricingEngine(competitor_price_fetcher=fetcher)
        result = engine.get_competitor_price("prod-001")
        assert result == Decimal("89.99")

    def test_fetcher_exception_returns_none(self):
        fetcher = MagicMock(side_effect=RuntimeError("network error"))
        engine = PricingEngine(competitor_price_fetcher=fetcher)
        result = engine.get_competitor_price("prod-001")
        assert result is None


# ---------------------------------------------------------------------------
# ProductPricingCache tests
# ---------------------------------------------------------------------------

class TestProductPricingCacheKeys:
    def test_product_key_format(self, cache):
        assert cache._product_key("prod-001") == "pricing:prod-001"

    def test_override_key_format(self, cache):
        assert cache._override_key("prod-001") == "pricing:override:prod-001"

    def test_key_does_not_include_tier(self, cache):
        """The cache key must NOT vary by tier — this is the shared-key behavior."""
        key_retail = cache._product_key("prod-001")
        # Tier is not passed to _product_key; the key is the same regardless
        assert "RETAIL" not in key_retail
        assert "WHOLESALE" not in key_retail


class TestCacheProductPrice:
    def test_stores_json_in_redis(self, cache, mock_redis):
        price_data = {"final_price": "80.00", "tier": "WHOLESALE"}
        cache.cache_product_price("prod-001", price_data, CustomerTier.WHOLESALE)
        mock_redis.setex.assert_called_once()
        args = mock_redis.setex.call_args[0]
        assert args[0] == "pricing:prod-001"
        assert args[1] == 3600
        stored = json.loads(args[2])
        assert stored["final_price"] == "80.00"

    def test_tier_not_in_key(self, cache, mock_redis):
        cache.cache_product_price("prod-001", {"final_price": "100.00"}, CustomerTier.RETAIL)
        key_used = mock_redis.setex.call_args[0][0]
        assert "RETAIL" not in key_used
        assert key_used == "pricing:prod-001"


class TestGetCachedPrice:
    def test_cache_miss_returns_none(self, cache, mock_redis):
        mock_redis.get.return_value = None
        result = cache.get_cached_price("prod-001", CustomerTier.RETAIL)
        assert result is None

    def test_cache_hit_returns_dict(self, cache, mock_redis):
        payload = json.dumps({"final_price": "95.00", "tier": "SILVER"})
        mock_redis.get.return_value = payload.encode()
        result = cache.get_cached_price("prod-001", CustomerTier.GOLD)
        assert result is not None
        assert result["final_price"] == "95.00"

    def test_corrupted_entry_returns_none(self, cache, mock_redis):
        mock_redis.get.return_value = b"not-json"
        result = cache.get_cached_price("prod-001", CustomerTier.RETAIL)
        assert result is None
        mock_redis.delete.assert_called_with("pricing:prod-001")

    def test_increments_miss_counter_on_miss(self, cache, mock_redis):
        mock_redis.get.return_value = None
        cache.get_cached_price("prod-001", CustomerTier.RETAIL)
        mock_redis.incr.assert_called_with(ProductPricingCache.MISS_COUNTER_KEY)

    def test_increments_hit_counter_on_hit(self, cache, mock_redis):
        payload = json.dumps({"final_price": "80.00"})
        mock_redis.get.return_value = payload.encode()
        cache.get_cached_price("prod-001", CustomerTier.RETAIL)
        mock_redis.incr.assert_called_with(ProductPricingCache.HIT_COUNTER_KEY)


class TestInvalidateProduct:
    def test_returns_true_when_key_existed(self, cache, mock_redis):
        mock_redis.delete.return_value = 1
        result = cache.invalidate_product("prod-001")
        assert result is True

    def test_returns_false_when_key_absent(self, cache, mock_redis):
        mock_redis.delete.return_value = 0
        result = cache.invalidate_product("prod-999")
        assert result is False

    def test_deletes_correct_key(self, cache, mock_redis):
        cache.invalidate_product("prod-007")
        mock_redis.delete.assert_called_with("pricing:prod-007")


class TestInvalidateAll:
    def test_deletes_all_pricing_keys(self, cache, mock_redis):
        keys = [b"pricing:prod-001", b"pricing:prod-002", b"pricing:prod-003"]
        mock_redis.scan_iter.return_value = iter(keys)
        pipe = mock_redis.pipeline.return_value
        pipe.execute.return_value = [1, 1, 1]
        count = cache.invalidate_all()
        assert count == 3

    def test_returns_zero_when_no_keys(self, cache, mock_redis):
        mock_redis.scan_iter.return_value = iter([])
        count = cache.invalidate_all()
        assert count == 0


class TestWarmCache:
    def test_warms_active_products(self, cache, mock_redis):
        pricing_engine = MagicMock()
        pricing_engine.calculate.return_value = Decimal("80.00")
        products = [
            Product("p1", "S1", "Prod1", Decimal("100"), ProductCategory.ELECTRONICS),
            Product("p2", "S2", "Prod2", Decimal("50"), ProductCategory.APPAREL),
        ]
        count = cache.warm_cache(products, CustomerTier.WHOLESALE, pricing_engine)
        assert count == 2
        assert mock_redis.setex.call_count == 2

    def test_skips_inactive_products(self, cache, mock_redis, inactive_product):
        pricing_engine = MagicMock()
        count = cache.warm_cache([inactive_product], CustomerTier.RETAIL, pricing_engine)
        assert count == 0
        pricing_engine.calculate.assert_not_called()

    def test_continues_on_engine_error(self, cache, mock_redis):
        pricing_engine = MagicMock()
        pricing_engine.calculate.side_effect = [RuntimeError("fail"), Decimal("50.00")]
        products = [
            Product("p1", "S1", "Prod1", Decimal("100"), ProductCategory.ELECTRONICS),
            Product("p2", "S2", "Prod2", Decimal("50"), ProductCategory.APPAREL),
        ]
        count = cache.warm_cache(products, CustomerTier.RETAIL, pricing_engine)
        assert count == 1


class TestGetCacheStats:
    def test_returns_correct_hit_rate(self, cache, mock_redis):
        mock_redis.get.side_effect = [b"8", b"2"]  # hits=8, misses=2
        stats = cache.get_cache_stats()
        assert stats["hit_count"] == 8
        assert stats["miss_count"] == 2
        assert stats["hit_rate"] == 0.8

    def test_zero_total_returns_zero_hit_rate(self, cache, mock_redis):
        mock_redis.get.side_effect = [None, None]
        stats = cache.get_cache_stats()
        assert stats["hit_rate"] == 0.0


class TestSetPriceOverride:
    def test_stores_with_correct_key(self, cache, mock_redis):
        expires = datetime.utcnow() + timedelta(hours=2)
        cache.set_price_override("prod-001", Decimal("49.99"), "Flash sale", expires)
        mock_redis.setex.assert_called_once()
        key = mock_redis.setex.call_args[0][0]
        assert key == "pricing:override:prod-001"

    def test_already_expired_not_stored(self, cache, mock_redis):
        past = datetime.utcnow() - timedelta(seconds=1)
        cache.set_price_override("prod-001", Decimal("49.99"), "Expired promo", past)
        mock_redis.setex.assert_not_called()


class TestBulkGetPrices:
    def test_returns_dict_for_all_ids(self, cache, mock_redis):
        pipe = mock_redis.pipeline.return_value
        pipe.execute.return_value = [
            json.dumps({"final_price": "80.00"}).encode(),
            None,
        ]
        result = cache.bulk_get_prices(["p1", "p2"], CustomerTier.WHOLESALE)
        assert "p1" in result
        assert "p2" in result
        assert result["p1"]["final_price"] == "80.00"
        assert result["p2"] is None

    def test_empty_list_returns_empty_dict(self, cache, mock_redis):
        result = cache.bulk_get_prices([], CustomerTier.RETAIL)
        assert result == {}


class TestGetAllCachedProductIds:
    def test_extracts_product_ids(self, cache, mock_redis):
        keys = [b"pricing:prod-001", b"pricing:prod-002"]
        mock_redis.scan_iter.return_value = iter(keys)
        ids = cache.get_all_cached_product_ids()
        assert set(ids) == {"prod-001", "prod-002"}

    def test_excludes_override_keys(self, cache, mock_redis):
        keys = [b"pricing:prod-001", b"pricing:override:prod-001", b"pricing:stats:hits"]
        mock_redis.scan_iter.return_value = iter(keys)
        ids = cache.get_all_cached_product_ids()
        assert ids == ["prod-001"]
