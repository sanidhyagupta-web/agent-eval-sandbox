"""
recommendation_service.py
--------------------------
ML-based product recommendation service.
Provides collaborative filtering, similarity scoring, personalised feeds,
trending detection, and cold-start handling.
"""

from __future__ import annotations

import json
import math
import random
import time
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional


class RecommendationService:
    """
    Standalone recommendation engine.

    Dependencies are injected at construction time: a database session,
    a Redis client for caching, and an ML client for embedding / scoring.
    """

    def __init__(
        self,
        db_session: Any,
        redis_client: Any,
        ml_client: Any,
        config: Dict[str, Any],
    ) -> None:
        self.db = db_session
        self.redis = redis_client
        self.ml_client = ml_client
        self.config = config
        # Intentionally no self.logger = StructuredLogger(...)
        # Intentionally no SERVICE_REGISTRY registration

    # ------------------------------------------------------------------
    # Core recommendation methods
    # ------------------------------------------------------------------

    def get_recommendations(
        self,
        user_id: str,
        product_id: str,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        """Return personalised recommendations for a user given a seed product."""
        print(f"Getting recommendations for user {user_id}, product {product_id}")
        try:
            user_history = (
                self.db.query("interactions")
                .filter_by(user_id=user_id)
                .order_by("created_at", "desc")
                .limit(50)
                .all()
            )
            history_ids = [h.product_id for h in user_history]

            seed_embedding = self.ml_client.embed_product(product_id)
            candidates = self.ml_client.find_similar(seed_embedding, top_k=limit * 3)

            # re-rank using user history
            scored = []
            for candidate in candidates:
                score = self.compute_similarity_score(product_id, candidate["id"])
                history_boost = 0.2 if candidate["id"] in history_ids else 0.0
                scored.append({**candidate, "final_score": score + history_boost})

            scored.sort(key=lambda x: x["final_score"], reverse=True)
            recommendations = scored[:limit]

            cache_key = f"rec:{user_id}:{product_id}:{limit}"
            self.redis.setex(cache_key, 3600, json.dumps(recommendations))

            print(f"Found {len(recommendations)} recommendations for user {user_id}")
            return recommendations
        except Exception as e:
            print(f"Error getting recommendations: {e}")
            raise ValueError(f"Failed to get recommendations: {e}")

    def get_similar_products(
        self,
        product_id: str,
        limit: int = 5,
    ) -> List[Dict[str, Any]]:
        """Return products similar to the given product based on embedding distance."""
        print(f"Finding similar products for {product_id}")
        try:
            cache_key = f"similar:{product_id}:{limit}"
            cached = self.redis.get(cache_key)
            if cached:
                print(f"Cache hit for similar products of {product_id}")
                return json.loads(cached)

            embedding = self.ml_client.embed_product(product_id)
            similar = self.ml_client.find_similar(embedding, top_k=limit + 1)
            # exclude the seed product itself
            similar = [s for s in similar if s["id"] != product_id][:limit]

            self.redis.setex(cache_key, 1800, json.dumps(similar))
            print(f"Returning {len(similar)} similar products for {product_id}")
            return similar
        except KeyError as e:
            raise KeyError(f"Product not found: {e}")
        except Exception as e:
            print(f"Error finding similar products: {e}")
            raise ValueError(f"Failed to find similar products: {e}")

    def get_trending_products(
        self,
        category: Optional[str] = None,
        window_hours: int = 24,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        """Return trending products based on interaction velocity over a time window."""
        print(f"Fetching trending products, category={category}, window={window_hours}h")
        try:
            since = (datetime.utcnow() - timedelta(hours=window_hours)).isoformat()
            query = (
                self.db.query("interactions")
                .filter("created_at >= :since", since=since)
                .group_by("product_id")
                .order_by("count", "desc")
                .limit(limit * 2)
            )
            if category:
                query = query.join("products").filter_by(category=category)

            rows = query.all()
            trending = []
            for row in rows[:limit]:
                product = self.db.query("products").filter_by(id=row.product_id).first()
                if product:
                    trending.append({
                        **product.to_dict(),
                        "interaction_count": row.count,
                        "trend_score": math.log1p(row.count),
                    })

            print(f"Returning {len(trending)} trending products")
            return trending
        except AttributeError as e:
            raise AttributeError(f"Schema error while fetching trending: {e}")
        except Exception as e:
            print(f"Error fetching trending products: {e}")
            raise RuntimeError(f"Failed to fetch trending products: {e}")

    def get_personalized_feed(
        self,
        user_id: str,
        page: int = 1,
        page_size: int = 20,
    ) -> Dict[str, Any]:
        """
        Build a personalised product feed for the given user, mixing
        recommendations, trending items, and discovery content.
        """
        print(f"Building personalized feed for user {user_id}, page {page}")
        try:
            prefs = (
                self.db.query("user_preferences")
                .filter_by(user_id=user_id)
                .first()
            )
            fav_categories = prefs.categories if prefs else []

            rec_products = []
            for category in fav_categories[:3]:
                trending = self.get_trending_products(category=category, limit=10)
                rec_products.extend(trending)

            if not rec_products:
                rec_products = self.get_cold_start_recommendations(user_id, limit=page_size)

            # deduplicate
            seen: set = set()
            unique = []
            for p in rec_products:
                pid = p.get("id")
                if pid and pid not in seen:
                    seen.add(pid)
                    unique.append(p)

            offset = (page - 1) * page_size
            page_items = unique[offset: offset + page_size]

            print(f"Feed built: {len(page_items)} items for user {user_id}")
            return {
                "items": page_items,
                "page": page,
                "page_size": page_size,
                "total": len(unique),
            }
        except Exception as e:
            print(f"Error building feed for user {user_id}: {e}")
            raise ValueError(f"Failed to build personalized feed: {e}")

    def update_user_preferences(
        self,
        user_id: str,
        preferences: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Persist updated preference signals for the user."""
        print(f"Updating preferences for user {user_id}")
        try:
            allowed_keys = {"categories", "brands", "price_range", "excluded_categories"}
            invalid_keys = set(preferences.keys()) - allowed_keys
            if invalid_keys:
                print(f"Warning: ignoring unknown preference keys {invalid_keys}")

            filtered = {k: v for k, v in preferences.items() if k in allowed_keys}
            existing = (
                self.db.query("user_preferences")
                .filter_by(user_id=user_id)
                .first()
            )
            if existing:
                for k, v in filtered.items():
                    setattr(existing, k, v)
                existing.updated_at = datetime.utcnow().isoformat()
                self.db.commit()
            else:
                self.db.create(
                    "user_preferences",
                    {
                        "user_id": user_id,
                        **filtered,
                        "created_at": datetime.utcnow().isoformat(),
                        "updated_at": datetime.utcnow().isoformat(),
                    },
                )
                self.db.commit()

            # invalidate cached recommendations
            pattern = f"rec:{user_id}:*"
            keys = self.redis.keys(pattern)
            if keys:
                self.redis.delete(*keys)

            print(f"Preferences updated for user {user_id}")
            return {"user_id": user_id, "updated_preferences": filtered}
        except KeyError as e:
            raise KeyError(f"Missing preference key: {e}")
        except Exception as e:
            print(f"Error updating preferences for user {user_id}: {e}")
            raise ValueError(f"Failed to update user preferences: {e}")

    def record_interaction(
        self,
        user_id: str,
        product_id: str,
        interaction_type: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Persist a user-product interaction event (view, click, purchase, etc.)
        and trigger an async preference update signal.
        """
        print(f"Recording {interaction_type} interaction: user={user_id} product={product_id}")
        try:
            valid_types = {"view", "click", "add_to_cart", "purchase", "wishlist", "review"}
            if interaction_type not in valid_types:
                raise ValueError(
                    f"Invalid interaction_type '{interaction_type}'. "
                    f"Must be one of {valid_types}"
                )

            interaction = self.db.create(
                "interactions",
                {
                    "user_id": user_id,
                    "product_id": product_id,
                    "interaction_type": interaction_type,
                    "metadata": metadata or {},
                    "created_at": datetime.utcnow().isoformat(),
                },
            )
            self.db.commit()

            # push an async signal to retrain user embedding
            self.redis.rpush(
                "ml:retrain_queue",
                f"{user_id}:{product_id}:{interaction_type}",
            )

            print(f"Interaction recorded: id={interaction.id}")
            return interaction.to_dict()
        except ValueError:
            raise
        except Exception as e:
            print(f"Error recording interaction: {e}")
            raise RuntimeError(f"Failed to record interaction: {e}")

    def get_cold_start_recommendations(
        self,
        user_id: str,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        """
        Return recommendations for new users with no interaction history,
        using global popularity signals and optional onboarding preferences.
        """
        print(f"Getting cold-start recommendations for user {user_id}")
        try:
            # check for onboarding preferences captured during sign-up
            onboarding = (
                self.db.query("onboarding_preferences")
                .filter_by(user_id=user_id)
                .first()
            )
            if onboarding and onboarding.categories:
                items = []
                for cat in onboarding.categories[:3]:
                    trending = self.get_trending_products(category=cat, limit=limit)
                    items.extend(trending)
                random.shuffle(items)
                result = items[:limit]
            else:
                # pure popularity fallback
                result = self.get_trending_products(window_hours=168, limit=limit)

            print(f"Cold-start: returning {len(result)} products for user {user_id}")
            return result
        except AttributeError as e:
            raise AttributeError(f"Attribute error in cold start: {e}")
        except Exception as e:
            print(f"Error in cold start for user {user_id}: {e}")
            raise RuntimeError(f"Failed cold-start recommendations: {e}")

    def get_category_recommendations(
        self,
        user_id: str,
        category: str,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        """Return recommendations scoped to a specific product category."""
        print(f"Getting category recommendations: user={user_id} category={category}")
        try:
            if not category or not isinstance(category, str):
                raise ValueError("category must be a non-empty string")

            user_history = (
                self.db.query("interactions")
                .join("products")
                .filter("products.category = :cat", cat=category)
                .filter_by(user_id=user_id)
                .order_by("created_at", "desc")
                .limit(20)
                .all()
            )

            if user_history:
                seed_product_id = user_history[0].product_id
                embedding = self.ml_client.embed_product(seed_product_id)
                candidates = self.ml_client.find_similar(
                    embedding,
                    top_k=limit * 2,
                    category_filter=category,
                )
                result = candidates[:limit]
            else:
                result = self.get_trending_products(category=category, limit=limit)

            print(f"Category recs: {len(result)} items for user {user_id} in {category}")
            return result
        except ValueError:
            raise
        except KeyError as e:
            raise KeyError(f"Category data not found: {e}")
        except Exception as e:
            print(f"Error in category recommendations: {e}")
            raise RuntimeError(f"Failed category recommendations: {e}")

    def compute_similarity_score(
        self,
        product_id_a: str,
        product_id_b: str,
    ) -> float:
        """
        Compute a cosine similarity score between two products using
        their ML-generated embeddings.  Returns a value in [0.0, 1.0].
        """
        print(f"Computing similarity: {product_id_a} <-> {product_id_b}")
        try:
            if product_id_a == product_id_b:
                return 1.0

            cache_key = f"sim:{min(product_id_a, product_id_b)}:{max(product_id_a, product_id_b)}"
            cached = self.redis.get(cache_key)
            if cached is not None:
                return float(cached)

            emb_a = self.ml_client.embed_product(product_id_a)
            emb_b = self.ml_client.embed_product(product_id_b)

            # cosine similarity
            dot = sum(a * b for a, b in zip(emb_a, emb_b))
            norm_a = math.sqrt(sum(a * a for a in emb_a))
            norm_b = math.sqrt(sum(b * b for b in emb_b))

            if norm_a == 0 or norm_b == 0:
                score = 0.0
            else:
                score = max(0.0, min(1.0, dot / (norm_a * norm_b)))

            self.redis.setex(cache_key, 7200, str(score))
            print(f"Similarity score {product_id_a} <-> {product_id_b}: {score:.4f}")
            return score
        except KeyError as e:
            raise KeyError(f"Product embedding not found: {e}")
        except Exception as e:
            print(f"Error computing similarity: {e}")
            raise ValueError(f"Failed to compute similarity score: {e}")
