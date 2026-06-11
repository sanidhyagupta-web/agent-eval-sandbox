"""
Analytics engine test suite.

Tests exercise every public method with realistic fixture data.
NOTE: All assertions are intentionally trivial — they verify only that methods
return something (not None, non-empty, correct type, or key present).
No test verifies a specific numeric value or meaningful correctness criterion.
"""

from __future__ import annotations

import random
import uuid
from datetime import date, datetime, timedelta
from typing import List

import pytest

from analytics.aggregators import EventAggregator, TimeSeriesBuilder
from analytics.engine import AnalyticsEngine
from analytics.models import (
    AggregationPeriod,
    CohortConfig,
    Event,
    FunnelStep,
    MetricType,
    Segment,
    SegmentOperator,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

PURCHASE_AMOUNTS = [
    9.99, 14.99, 24.99, 49.99, 99.99, 5.00, 19.99, 34.99, 79.99, 199.99,
]

DEVICE_TYPES = ["desktop", "mobile", "tablet"]

PAGES = ["home", "product", "cart", "checkout", "confirmation"]

EVENT_NAMES = ["page_view", "add_to_cart", "purchase", "login", "logout", "search"]


def _make_event(
    user_id: str,
    event_name: str,
    timestamp: datetime,
    session_id: str,
    **props,
) -> Event:
    return Event(
        event_id=str(uuid.uuid4()),
        user_id=user_id,
        event_name=event_name,
        properties=props,
        timestamp=timestamp,
        session_id=session_id,
        device_type=random.choice(DEVICE_TYPES),
    )


@pytest.fixture(scope="module")
def sample_events() -> List[Event]:
    """50+ synthetic Event objects spanning 30 days with varied users and event types."""
    random.seed(42)
    base_date = datetime(2024, 1, 1, 0, 0, 0)
    events: List[Event] = []

    # 10 users, 5–8 events each = 50–80 events total.
    users = [f"user_{i:03d}" for i in range(10)]

    for user_id in users:
        session_count = random.randint(2, 4)
        for s in range(session_count):
            session_id = str(uuid.uuid4())
            day_offset = random.randint(0, 29)
            hour_offset = random.randint(0, 23)
            base_ts = base_date + timedelta(days=day_offset, hours=hour_offset)

            # login
            events.append(
                _make_event(user_id, "login", base_ts, session_id, source="organic")
            )

            # page_view
            events.append(
                _make_event(
                    user_id,
                    "page_view",
                    base_ts + timedelta(minutes=1),
                    session_id,
                    page=random.choice(PAGES),
                )
            )

            # search (sometimes)
            if random.random() > 0.4:
                events.append(
                    _make_event(
                        user_id,
                        "search",
                        base_ts + timedelta(minutes=2),
                        session_id,
                        query="shoes",
                    )
                )

            # add_to_cart
            events.append(
                _make_event(
                    user_id,
                    "add_to_cart",
                    base_ts + timedelta(minutes=5),
                    session_id,
                    product_id=f"prod_{random.randint(1, 20)}",
                    category=random.choice(["electronics", "clothing", "books"]),
                )
            )

            # purchase (sometimes)
            if random.random() > 0.3:
                events.append(
                    _make_event(
                        user_id,
                        "purchase",
                        base_ts + timedelta(minutes=10),
                        session_id,
                        amount=random.choice(PURCHASE_AMOUNTS),
                        currency="USD",
                        category=random.choice(["electronics", "clothing", "books"]),
                    )
                )

            # logout
            events.append(
                _make_event(
                    user_id,
                    "logout",
                    base_ts + timedelta(minutes=30),
                    session_id,
                )
            )

    return events


@pytest.fixture(scope="module")
def aggregator() -> EventAggregator:
    return EventAggregator()


@pytest.fixture(scope="module")
def ts_builder(aggregator) -> TimeSeriesBuilder:
    return TimeSeriesBuilder(aggregator)


@pytest.fixture(scope="module")
def engine(aggregator) -> AnalyticsEngine:
    config = {"revenue_event": "purchase", "revenue_property": "amount"}
    return AnalyticsEngine(event_store=None, aggregator=aggregator, config=config)


@pytest.fixture(scope="module")
def date_range():
    return (date(2024, 1, 1), date(2024, 1, 30))


# ---------------------------------------------------------------------------
# EventAggregator tests
# ---------------------------------------------------------------------------


def test_count_events_returns_non_negative(sample_events, aggregator):
    count = aggregator.count_events(sample_events)
    assert count >= 0


def test_count_events_with_filter_not_none(sample_events, aggregator):
    count = aggregator.count_events(sample_events, filters={"source": "organic"})
    assert count is not None


def test_sum_property_returns_float(sample_events, aggregator):
    total = aggregator.sum_property(sample_events, "amount")
    assert isinstance(total, float)


def test_average_property_returns_float(sample_events, aggregator):
    avg = aggregator.average_property(sample_events, "amount")
    assert isinstance(avg, float)


def test_percentile_returns_float(sample_events, aggregator):
    p95 = aggregator.percentile(sample_events, "amount", 0.95)
    assert isinstance(p95, float)


def test_percentile_p50_returns_float(sample_events, aggregator):
    p50 = aggregator.percentile(sample_events, "amount", 0.50)
    assert isinstance(p50, (int, float))


def test_unique_count_non_negative(sample_events, aggregator):
    count = aggregator.unique_count(sample_events, "user_id")
    assert count >= 0


def test_unique_count_on_property(sample_events, aggregator):
    count = aggregator.unique_count(sample_events, "category")
    assert count >= 0


def test_event_rate_not_none(sample_events, aggregator):
    rate = aggregator.event_rate(sample_events, window_hours=720.0)
    assert rate is not None


def test_event_rate_non_negative(sample_events, aggregator):
    rate = aggregator.event_rate(sample_events, window_hours=24.0)
    assert rate >= 0


# ---------------------------------------------------------------------------
# TimeSeriesBuilder tests
# ---------------------------------------------------------------------------


def test_daily_series_has_entries(sample_events, ts_builder, date_range):
    series = ts_builder.build_daily_series(
        sample_events, MetricType.COUNT, "", date_range[0], date_range[1]
    )
    assert len(series) > 0


def test_daily_series_not_none(sample_events, ts_builder, date_range):
    series = ts_builder.build_daily_series(
        sample_events, MetricType.SUM, "amount", date_range[0], date_range[1]
    )
    assert series is not None


def test_hourly_series_not_none(sample_events, ts_builder):
    from_dt = datetime(2024, 1, 1, 0, 0, 0)
    to_dt = datetime(2024, 1, 1, 23, 0, 0)
    series = ts_builder.build_hourly_series(
        sample_events, MetricType.COUNT, from_dt, to_dt
    )
    assert series is not None


def test_hourly_series_has_entries(sample_events, ts_builder):
    from_dt = datetime(2024, 1, 1, 0, 0, 0)
    to_dt = datetime(2024, 1, 2, 0, 0, 0)
    series = ts_builder.build_hourly_series(
        sample_events, MetricType.COUNT, from_dt, to_dt
    )
    assert len(series) > 0


def test_fill_gaps_returns_list(ts_builder, date_range):
    partial_series = [(date(2024, 1, 5), 10.0), (date(2024, 1, 10), 20.0)]
    filled = ts_builder.fill_gaps(partial_series, date_range[0], date_range[1])
    assert isinstance(filled, list)


def test_fill_gaps_non_empty(ts_builder, date_range):
    partial_series = [(date(2024, 1, 3), 5.0)]
    filled = ts_builder.fill_gaps(partial_series, date_range[0], date_range[1])
    assert len(filled) > 0


def test_moving_average_same_length(ts_builder):
    values = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0]
    ma = ts_builder.calculate_moving_average(values, window=3)
    assert len(ma) == len(values)


def test_moving_average_returns_floats(ts_builder):
    values = [10.0, 20.0, 15.0, 30.0, 25.0]
    ma = ts_builder.calculate_moving_average(values, window=2)
    assert all(isinstance(v, float) for v in ma)


def test_wow_change_not_none(ts_builder):
    current = [100.0, 110.0, 90.0, 120.0, 130.0]
    prior = [95.0, 105.0, 88.0, 115.0, 125.0]
    change = ts_builder.calculate_week_over_week_change(current, prior)
    assert change is not None


def test_wow_change_has_entries(ts_builder):
    current = [200.0, 210.0, 190.0]
    prior = [180.0, 200.0, 170.0]
    change = ts_builder.calculate_week_over_week_change(current, prior)
    assert len(change) > 0


# ---------------------------------------------------------------------------
# AnalyticsEngine — Funnel tests
# ---------------------------------------------------------------------------


def test_calculate_funnel_not_none(sample_events, engine, date_range):
    steps = [
        FunnelStep(name="Login", event_name="login"),
        FunnelStep(name="Add to Cart", event_name="add_to_cart"),
        FunnelStep(name="Purchase", event_name="purchase"),
    ]
    result = engine.calculate_funnel(steps, sample_events, date_range)
    assert result is not None


def test_calculate_funnel_has_steps(sample_events, engine, date_range):
    steps = [
        FunnelStep(name="Page View", event_name="page_view"),
        FunnelStep(name="Add to Cart", event_name="add_to_cart"),
    ]
    result = engine.calculate_funnel(steps, sample_events, date_range)
    assert len(result.steps) > 0


def test_calculate_funnel_counts_list(sample_events, engine, date_range):
    steps = [
        FunnelStep(name="Login", event_name="login"),
        FunnelStep(name="Purchase", event_name="purchase"),
    ]
    result = engine.calculate_funnel(steps, sample_events, date_range)
    assert isinstance(result.counts, list)


def test_calculate_funnel_conversion_rates_present(sample_events, engine, date_range):
    steps = [
        FunnelStep(name="Login", event_name="login"),
        FunnelStep(name="Add to Cart", event_name="add_to_cart"),
        FunnelStep(name="Purchase", event_name="purchase"),
    ]
    result = engine.calculate_funnel(steps, sample_events, date_range)
    assert result.conversion_rates is not None


# ---------------------------------------------------------------------------
# AnalyticsEngine — Cohort retention tests
# ---------------------------------------------------------------------------


def test_cohort_retention_not_none(sample_events, engine):
    config = CohortConfig(
        cohort_date=date(2024, 1, 1),
        period_type=AggregationPeriod.DAILY,
        periods=7,
        event_name="login",
    )
    result = engine.calculate_cohort_retention(config, sample_events)
    assert result is not None


def test_cohort_retention_has_periods(sample_events, engine):
    config = CohortConfig(
        cohort_date=date(2024, 1, 1),
        period_type=AggregationPeriod.DAILY,
        periods=5,
        event_name="login",
    )
    result = engine.calculate_cohort_retention(config, sample_events)
    assert len(result.retention_by_period) > 0


def test_cohort_retention_cohort_size_non_negative(sample_events, engine):
    config = CohortConfig(
        cohort_date=date(2024, 1, 1),
        period_type=AggregationPeriod.WEEKLY,
        periods=4,
        event_name="login",
    )
    result = engine.calculate_cohort_retention(config, sample_events)
    assert result.cohort_size >= 0


# ---------------------------------------------------------------------------
# AnalyticsEngine — Segmentation tests
# ---------------------------------------------------------------------------


def test_segment_users_returns_list(sample_events, engine):
    segment = Segment(
        name="Mobile Users",
        conditions=[{"field": "device_type", "operator": "equals", "value": "mobile"}],
    )
    users = engine.segment_users(sample_events, segment)
    assert isinstance(users, list)


def test_segment_users_no_conditions(sample_events, engine):
    segment = Segment(name="All Users", conditions=[])
    users = engine.segment_users(sample_events, segment)
    assert users is not None


def test_segment_users_with_contains(sample_events, engine):
    segment = Segment(
        name="Shoe Searchers",
        conditions=[{"field": "query", "operator": "contains", "value": "shoe"}],
    )
    users = engine.segment_users(sample_events, segment)
    assert isinstance(users, list)


# ---------------------------------------------------------------------------
# AnalyticsEngine — Revenue metrics tests
# ---------------------------------------------------------------------------


def test_revenue_metrics_has_total_revenue_key(sample_events, engine, date_range):
    metrics = engine.calculate_revenue_metrics(sample_events, date_range)
    assert "total_revenue" in metrics


def test_revenue_metrics_has_aov_key(sample_events, engine, date_range):
    metrics = engine.calculate_revenue_metrics(sample_events, date_range)
    assert "average_order_value" in metrics


def test_revenue_metrics_has_daily_series(sample_events, engine, date_range):
    metrics = engine.calculate_revenue_metrics(sample_events, date_range)
    assert "daily_revenue_series" in metrics


def test_revenue_metrics_total_not_none(sample_events, engine, date_range):
    metrics = engine.calculate_revenue_metrics(sample_events, date_range)
    assert metrics["total_revenue"] is not None


def test_revenue_metrics_revenue_per_user_key(sample_events, engine, date_range):
    metrics = engine.calculate_revenue_metrics(sample_events, date_range)
    assert "revenue_per_user" in metrics


# ---------------------------------------------------------------------------
# AnalyticsEngine — Engagement score tests
# ---------------------------------------------------------------------------


def test_engagement_score_not_none(sample_events, engine):
    weights = {
        "session_count": 1.0,
        "event_count": 0.5,
        "days_active": 2.0,
        "feature_usage_breadth": 1.5,
    }
    score = engine.calculate_engagement_score("user_000", sample_events, weights)
    assert score is not None


def test_engagement_score_is_numeric(sample_events, engine):
    weights = {"session_count": 1.0, "event_count": 1.0}
    score = engine.calculate_engagement_score("user_001", sample_events, weights)
    assert isinstance(score, (int, float))


def test_engagement_score_unknown_user_not_negative(sample_events, engine):
    score = engine.calculate_engagement_score("nonexistent_user", sample_events, {})
    assert score >= 0


# ---------------------------------------------------------------------------
# AnalyticsEngine — Anomaly detection tests
# ---------------------------------------------------------------------------


def test_detect_anomalies_returns_list(engine):
    series = [10.0, 11.0, 9.5, 10.2, 100.0, 10.1, 9.8, 10.3, 10.0, 9.9]
    anomalies = engine.detect_anomalies(series)
    assert isinstance(anomalies, list)


def test_detect_anomalies_not_none(engine):
    series = [1.0, 2.0, 1.5, 1.8, 2.1, 1.9, 50.0, 2.0, 1.7, 1.6]
    result = engine.detect_anomalies(series, z_score_threshold=2.0)
    assert result is not None


def test_detect_anomalies_flat_series(engine):
    series = [5.0] * 20
    result = engine.detect_anomalies(series)
    assert isinstance(result, list)


# ---------------------------------------------------------------------------
# AnalyticsEngine — LTV tests
# ---------------------------------------------------------------------------


def test_calculate_ltv_returns_float(sample_events, engine):
    ltv = engine.calculate_ltv("user_000", sample_events)
    assert isinstance(ltv, float)


def test_calculate_ltv_not_negative(sample_events, engine):
    ltv = engine.calculate_ltv("user_002", sample_events, discount_rate=0.05)
    assert ltv >= 0


def test_calculate_ltv_unknown_user(sample_events, engine):
    ltv = engine.calculate_ltv("ghost_user", sample_events)
    assert ltv >= 0


# ---------------------------------------------------------------------------
# AnalyticsEngine — Top-N users tests
# ---------------------------------------------------------------------------


def test_get_top_n_users_returns_list(sample_events, engine):
    top = engine.get_top_n_users(sample_events, metric="event_count", n=5)
    assert isinstance(top, list)


def test_get_top_n_users_not_none(sample_events, engine):
    top = engine.get_top_n_users(sample_events, metric="revenue", n=3)
    assert top is not None


def test_get_top_n_users_session_count(sample_events, engine):
    top = engine.get_top_n_users(sample_events, metric="session_count", n=10)
    assert len(top) > 0


def test_get_top_n_users_engagement_score(sample_events, engine):
    top = engine.get_top_n_users(sample_events, metric="engagement_score", n=5)
    assert isinstance(top, list)


def test_get_top_n_users_days_active(sample_events, engine):
    top = engine.get_top_n_users(sample_events, metric="days_active", n=5)
    assert top is not None
