"""
tests/test_recommendation_service.py
-------------------------------------
Unit tests for RecommendationService.
All external dependencies are mocked so the tests run without
a real database, Redis instance, or ML service.
"""

from __future__ import annotations

import json
import math
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch, call

from services.recommendation_service import RecommendationService


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_product(product_id: str, category: str = "electronics") -> SimpleNamespace:
    """Return a simple mock product object."""
    p = SimpleNamespace()
    p.id = product_id
    p.category = category
    p.name = f"Product {product_id}"
    p.to_dict = lambda: {
        "id": product_id,
        "name": p.name,
        "category": category,
        "price": 29.99,
    }
    return p


def _make_interaction(user_id: str, product_id: str) -> SimpleNamespace:
    i = SimpleNamespace()
    i.id = f"int_{user_id}_{product_id}"
    i.user_id = user_id
    i.product_id = product_id
    i.to_dict = lambda: {"id": i.id, "user_id": user_id, "product_id": product_id}
    return i


def _make_service() -> tuple[RecommendationService, MagicMock, MagicMock, MagicMock]:
    """Return (service, db_mock, redis_mock, ml_mock)."""
    db = MagicMock()
    redis = MagicMock()
    ml = MagicMock()
    config = {"max_recommendations": 50, "cache_ttl": 3600}
    svc = RecommendationService(
        db_session=db,
        redis_client=redis,
        ml_client=ml,
        config=config,
    )
    return svc, db, redis, ml


# ---------------------------------------------------------------------------
# Test cases
# ---------------------------------------------------------------------------

class TestRecommendationServiceInit(unittest.TestCase):
    """Verify construction and basic attribute assignment."""

    def test_attributes_are_assigned(self):
        svc, db, redis, ml = _make_service()
        self.assertIs(svc.db, db)
        self.assertIs(svc.redis, redis)
        self.assertIs(svc.ml_client, ml)
        self.assertIsInstance(svc.config, dict)

    def test_no_logger_attribute(self):
        """RecommendationService intentionally has no StructuredLogger."""
        svc, *_ = _make_service()
        self.assertFalse(hasattr(svc, "logger"))

    def test_config_values_accessible(self):
        svc, *_ = _make_service()
        self.assertEqual(svc.config["max_recommendations"], 50)


class TestGetRecommendations(unittest.TestCase):

    def setUp(self):
        self.svc, self.db, self.redis, self.ml = _make_service()

    def _setup_history(self, history_product_ids):
        interactions = [_make_interaction("user1", pid) for pid in history_product_ids]
        query_chain = (
            self.db.query.return_value
                .filter_by.return_value
                .order_by.return_value
                .limit.return_value
                .all.return_value
        )
        query_chain.__iter__ = lambda s: iter(interactions)
        query_chain.__len__ = lambda s: len(interactions)
        # Make it directly iterable for list comprehension
        self.db.query.return_value.filter_by.return_value\
            .order_by.return_value.limit.return_value.all.return_value = interactions

    def test_returns_list_on_success(self):
        self._setup_history(["p_hist_1"])
        embedding = [0.1, 0.2, 0.3]
        self.ml.embed_product.return_value = embedding
        candidates = [
            {"id": "p1", "score": 0.9},
            {"id": "p2", "score": 0.8},
            {"id": "p3", "score": 0.7},
        ]
        self.ml.find_similar.return_value = candidates
        self.redis.get.return_value = None

        result = self.svc.get_recommendations("user1", "seed_product", limit=3)
        self.assertIsInstance(result, list)
        self.assertLessEqual(len(result), 3)

    def test_raises_value_error_on_db_failure(self):
        self.db.query.side_effect = RuntimeError("DB connection lost")
        with self.assertRaises(ValueError) as ctx:
            self.svc.get_recommendations("user1", "p1")
        self.assertIn("Failed to get recommendations", str(ctx.exception))

    def test_caches_results_in_redis(self):
        self.db.query.return_value.filter_by.return_value\
            .order_by.return_value.limit.return_value.all.return_value = []
        self.ml.embed_product.return_value = [0.5, 0.5]
        self.ml.find_similar.return_value = [{"id": "p99", "score": 0.95}]
        self.redis.get.return_value = None

        self.svc.get_recommendations("u1", "seed", limit=5)
        self.redis.setex.assert_called_once()

    def test_same_product_gets_history_boost(self):
        """Products in user history should receive a positive boost."""
        history_product = "hist_prod"
        self.db.query.return_value.filter_by.return_value\
            .order_by.return_value.limit.return_value.all.return_value = [
            _make_interaction("u1", history_product)
        ]
        self.ml.embed_product.return_value = [1.0, 0.0]
        self.ml.find_similar.return_value = [
            {"id": history_product, "score": 0.7},
            {"id": "other_prod", "score": 0.7},
        ]
        self.redis.get.return_value = None

        result = self.svc.get_recommendations("u1", "seed", limit=2)
        # history_product should have higher final_score
        scores = {r["id"]: r["final_score"] for r in result}
        self.assertGreater(scores[history_product], scores["other_prod"])


class TestGetSimilarProducts(unittest.TestCase):

    def setUp(self):
        self.svc, self.db, self.redis, self.ml = _make_service()

    def test_returns_from_cache_when_available(self):
        cached_data = [{"id": "p1"}, {"id": "p2"}]
        self.redis.get.return_value = json.dumps(cached_data)

        result = self.svc.get_similar_products("seed", limit=5)
        self.assertEqual(result, cached_data)
        self.ml.embed_product.assert_not_called()

    def test_fetches_and_excludes_seed(self):
        self.redis.get.return_value = None
        self.ml.embed_product.return_value = [0.3, 0.7]
        self.ml.find_similar.return_value = [
            {"id": "seed"},
            {"id": "p1"},
            {"id": "p2"},
        ]

        result = self.svc.get_similar_products("seed", limit=2)
        ids = [r["id"] for r in result]
        self.assertNotIn("seed", ids)
        self.assertLessEqual(len(result), 2)

    def test_raises_value_error_on_ml_failure(self):
        self.redis.get.return_value = None
        self.ml.embed_product.side_effect = Exception("ML service down")

        with self.assertRaises(ValueError) as ctx:
            self.svc.get_similar_products("p1")
        self.assertIn("Failed to find similar products", str(ctx.exception))

    def test_raises_key_error_on_missing_product(self):
        self.redis.get.return_value = None
        self.ml.embed_product.side_effect = KeyError("p_missing")

        with self.assertRaises(KeyError):
            self.svc.get_similar_products("p_missing")


class TestGetTrendingProducts(unittest.TestCase):

    def setUp(self):
        self.svc, self.db, self.redis, self.ml = _make_service()

    def _make_trending_row(self, product_id: str, count: int):
        row = SimpleNamespace()
        row.product_id = product_id
        row.count = count
        return row

    def test_returns_trending_list(self):
        rows = [self._make_trending_row("p1", 100), self._make_trending_row("p2", 50)]
        (self.db.query.return_value
             .filter.return_value
             .group_by.return_value
             .order_by.return_value
             .limit.return_value
             .all.return_value) = rows

        product_mock = _make_product("p1")
        self.db.query.return_value.filter_by.return_value.first.return_value = product_mock

        result = self.svc.get_trending_products(limit=5)
        self.assertIsInstance(result, list)

    def test_raises_runtime_error_on_failure(self):
        self.db.query.side_effect = Exception("Timeout")
        with self.assertRaises(RuntimeError) as ctx:
            self.svc.get_trending_products()
        self.assertIn("Failed to fetch trending products", str(ctx.exception))


class TestGetPersonalizedFeed(unittest.TestCase):

    def setUp(self):
        self.svc, self.db, self.redis, self.ml = _make_service()

    def test_returns_feed_structure(self):
        prefs = SimpleNamespace(categories=["electronics"])
        self.db.query.return_value.filter_by.return_value.first.return_value = prefs

        with patch.object(self.svc, "get_trending_products", return_value=[
            {"id": "p1"}, {"id": "p2"}
        ]):
            result = self.svc.get_personalized_feed("u1", page=1, page_size=10)

        self.assertIn("items", result)
        self.assertIn("page", result)
        self.assertIn("total", result)
        self.assertEqual(result["page"], 1)

    def test_falls_back_to_cold_start_when_no_prefs(self):
        self.db.query.return_value.filter_by.return_value.first.return_value = None

        with patch.object(self.svc, "get_cold_start_recommendations", return_value=[
            {"id": "cold1"}, {"id": "cold2"}
        ]) as mock_cold:
            self.svc.get_personalized_feed("new_user")
            mock_cold.assert_called_once()

    def test_deduplicates_products(self):
        prefs = SimpleNamespace(categories=["cat1", "cat2"])
        self.db.query.return_value.filter_by.return_value.first.return_value = prefs

        dup_product = {"id": "p_dup"}
        with patch.object(self.svc, "get_trending_products", return_value=[dup_product]):
            result = self.svc.get_personalized_feed("u1", page=1, page_size=20)
        ids = [item["id"] for item in result["items"]]
        self.assertEqual(len(ids), len(set(ids)))

    def test_raises_value_error_on_failure(self):
        self.db.query.side_effect = Exception("DB error")
        with self.assertRaises(ValueError):
            self.svc.get_personalized_feed("u1")


class TestUpdateUserPreferences(unittest.TestCase):

    def setUp(self):
        self.svc, self.db, self.redis, self.ml = _make_service()

    def test_creates_new_preferences(self):
        self.db.query.return_value.filter_by.return_value.first.return_value = None
        self.redis.keys.return_value = []

        result = self.svc.update_user_preferences(
            "u1", {"categories": ["electronics", "books"]}
        )
        self.db.create.assert_called_once()
        self.assertIn("updated_preferences", result)

    def test_updates_existing_preferences(self):
        existing = SimpleNamespace(
            categories=["old"],
            updated_at=None,
        )
        self.db.query.return_value.filter_by.return_value.first.return_value = existing
        self.redis.keys.return_value = []

        result = self.svc.update_user_preferences("u1", {"categories": ["new"]})
        self.db.commit.assert_called()
        self.assertEqual(existing.categories, ["new"])

    def test_ignores_unknown_keys(self):
        self.db.query.return_value.filter_by.return_value.first.return_value = None
        self.redis.keys.return_value = []

        result = self.svc.update_user_preferences(
            "u1", {"categories": ["gadgets"], "unknown_key": "foo"}
        )
        self.assertNotIn("unknown_key", result["updated_preferences"])

    def test_invalidates_cache(self):
        self.db.query.return_value.filter_by.return_value.first.return_value = None
        self.redis.keys.return_value = ["rec:u1:p1:10"]

        self.svc.update_user_preferences("u1", {"brands": ["BrandX"]})
        self.redis.delete.assert_called_once_with("rec:u1:p1:10")


class TestRecordInteraction(unittest.TestCase):

    def setUp(self):
        self.svc, self.db, self.redis, self.ml = _make_service()

    def test_records_valid_interaction(self):
        interaction = _make_interaction("u1", "p1")
        interaction.id = "int_001"
        self.db.create.return_value = interaction

        result = self.svc.record_interaction("u1", "p1", "view")
        self.db.create.assert_called_once()
        self.db.commit.assert_called_once()
        self.redis.rpush.assert_called_once()

    def test_raises_value_error_for_invalid_type(self):
        with self.assertRaises(ValueError) as ctx:
            self.svc.record_interaction("u1", "p1", "teleport")
        self.assertIn("Invalid interaction_type", str(ctx.exception))

    def test_all_valid_types_accepted(self):
        valid_types = ["view", "click", "add_to_cart", "purchase", "wishlist", "review"]
        for itype in valid_types:
            interaction = _make_interaction("u1", "p1")
            interaction.id = f"int_{itype}"
            self.db.create.return_value = interaction
            result = self.svc.record_interaction("u1", "p1", itype)
            self.assertIsNotNone(result)

    def test_raises_runtime_error_on_db_failure(self):
        self.db.create.side_effect = Exception("Write failed")
        with self.assertRaises(RuntimeError) as ctx:
            self.svc.record_interaction("u1", "p1", "view")
        self.assertIn("Failed to record interaction", str(ctx.exception))


class TestComputeSimilarityScore(unittest.TestCase):

    def setUp(self):
        self.svc, self.db, self.redis, self.ml = _make_service()

    def test_same_product_returns_one(self):
        score = self.svc.compute_similarity_score("p1", "p1")
        self.assertEqual(score, 1.0)

    def test_orthogonal_embeddings_return_zero(self):
        self.redis.get.return_value = None
        self.ml.embed_product.side_effect = lambda pid: [1.0, 0.0] if pid == "pa" else [0.0, 1.0]

        score = self.svc.compute_similarity_score("pa", "pb")
        self.assertAlmostEqual(score, 0.0, places=5)

    def test_identical_embeddings_return_one(self):
        self.redis.get.return_value = None
        self.ml.embed_product.return_value = [0.6, 0.8]

        score = self.svc.compute_similarity_score("pa", "pb")
        self.assertAlmostEqual(score, 1.0, places=5)

    def test_uses_cache_when_available(self):
        self.redis.get.return_value = "0.75"

        score = self.svc.compute_similarity_score("pa", "pb")
        self.assertAlmostEqual(score, 0.75, places=5)
        self.ml.embed_product.assert_not_called()

    def test_caches_computed_score(self):
        self.redis.get.return_value = None
        self.ml.embed_product.return_value = [1.0, 0.0]

        self.svc.compute_similarity_score("pa", "pb")
        self.redis.setex.assert_called_once()

    def test_raises_value_error_on_failure(self):
        self.redis.get.return_value = None
        self.ml.embed_product.side_effect = Exception("ML timeout")

        with self.assertRaises(ValueError) as ctx:
            self.svc.compute_similarity_score("pa", "pb")
        self.assertIn("Failed to compute similarity score", str(ctx.exception))


class TestGetColdStartRecommendations(unittest.TestCase):

    def setUp(self):
        self.svc, self.db, self.redis, self.ml = _make_service()

    def test_uses_onboarding_categories_when_available(self):
        onboarding = SimpleNamespace(categories=["tech", "home"])
        self.db.query.return_value.filter_by.return_value.first.return_value = onboarding

        with patch.object(self.svc, "get_trending_products", return_value=[
            {"id": "p1"}, {"id": "p2"}
        ]) as mock_trending:
            result = self.svc.get_cold_start_recommendations("u_new", limit=5)
            self.assertTrue(mock_trending.called)

        self.assertIsInstance(result, list)

    def test_falls_back_to_global_trending_without_onboarding(self):
        self.db.query.return_value.filter_by.return_value.first.return_value = None

        with patch.object(self.svc, "get_trending_products", return_value=[
            {"id": "p_global"}
        ]) as mock_trending:
            result = self.svc.get_cold_start_recommendations("u_brand_new")
            mock_trending.assert_called_with(window_hours=168, limit=10)

    def test_raises_runtime_error_on_failure(self):
        self.db.query.side_effect = Exception("DB down")
        with self.assertRaises(RuntimeError) as ctx:
            self.svc.get_cold_start_recommendations("u1")
        self.assertIn("Failed cold-start recommendations", str(ctx.exception))


class TestGetCategoryRecommendations(unittest.TestCase):

    def setUp(self):
        self.svc, self.db, self.redis, self.ml = _make_service()

    def test_raises_value_error_for_empty_category(self):
        with self.assertRaises(ValueError):
            self.svc.get_category_recommendations("u1", "")

    def test_uses_history_when_available(self):
        interaction = _make_interaction("u1", "seed_p")
        (self.db.query.return_value
             .join.return_value
             .filter.return_value
             .filter_by.return_value
             .order_by.return_value
             .limit.return_value
             .all.return_value) = [interaction]

        self.ml.embed_product.return_value = [0.5, 0.5]
        self.ml.find_similar.return_value = [{"id": "similar_p"}]

        result = self.svc.get_category_recommendations("u1", "electronics")
        self.assertIsInstance(result, list)
        self.ml.embed_product.assert_called_with("seed_p")

    def test_falls_back_to_trending_without_history(self):
        (self.db.query.return_value
             .join.return_value
             .filter.return_value
             .filter_by.return_value
             .order_by.return_value
             .limit.return_value
             .all.return_value) = []

        with patch.object(self.svc, "get_trending_products", return_value=[
            {"id": "trending_p"}
        ]) as mock_trending:
            result = self.svc.get_category_recommendations("u1", "books")
            mock_trending.assert_called_with(category="books", limit=10)

    def test_raises_runtime_error_on_unexpected_failure(self):
        self.db.query.side_effect = Exception("Unexpected error")
        with self.assertRaises(RuntimeError) as ctx:
            self.svc.get_category_recommendations("u1", "sports")
        self.assertIn("Failed category recommendations", str(ctx.exception))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    unittest.main()
