"""
AnalyticsEngine — high-level analytics computations.

Combines EventAggregator / TimeSeriesBuilder primitives with business-logic
calculations: funnel analysis, cohort retention, user segmentation, revenue
metrics, engagement scoring, anomaly detection, LTV, and leaderboards.
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from analytics.aggregators import EventAggregator, TimeSeriesBuilder, _filtered
from analytics.models import (
    AggregationPeriod,
    CohortConfig,
    CohortResult,
    Event,
    FunnelResult,
    FunnelStep,
    MetricType,
    Segment,
    SegmentOperator,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _date_to_period_index(
    reference: date,
    target: date,
    period_type: AggregationPeriod,
) -> int:
    """Return how many *period_type* units *target* is after *reference*."""
    delta = target - reference
    if period_type == AggregationPeriod.DAILY:
        return delta.days
    elif period_type == AggregationPeriod.WEEKLY:
        return delta.days // 7
    elif period_type == AggregationPeriod.MONTHLY:
        months = (target.year - reference.year) * 12 + (target.month - reference.month)
        return months
    else:  # HOURLY — treat as days for date inputs
        return delta.days


def _median_optional(values: List[float]) -> Optional[float]:
    """Return median of *values*, or None if the list is empty."""
    if not values:
        return None
    return statistics.median(values)


def _matches_condition(event: Event, condition: Dict[str, Any]) -> bool:
    """Evaluate a single segment condition against *event*."""
    field = condition.get("field", "")
    operator = condition.get("operator", SegmentOperator.EQUALS)
    value = condition.get("value")

    # Resolve field from top-level attribute or properties dict.
    if hasattr(event, field):
        actual = getattr(event, field)
    else:
        actual = event.properties.get(field)

    if actual is None:
        return False

    if operator == SegmentOperator.EQUALS or operator == "equals":
        return actual == value
    elif operator == SegmentOperator.IN or operator == "in":
        return actual in (value or [])
    elif operator == SegmentOperator.GREATER_THAN or operator == "greater_than":
        try:
            return float(actual) > float(value)
        except (TypeError, ValueError):
            return False
    elif operator == SegmentOperator.LESS_THAN or operator == "less_than":
        try:
            return float(actual) < float(value)
        except (TypeError, ValueError):
            return False
    elif operator == SegmentOperator.CONTAINS or operator == "contains":
        try:
            return str(value) in str(actual)
        except TypeError:
            return False
    return False


# ---------------------------------------------------------------------------
# AnalyticsEngine
# ---------------------------------------------------------------------------


class AnalyticsEngine:
    """
    High-level analytics engine.

    Args:
        event_store: An object with a ``get_events(**kwargs)`` method, or any
                     store abstraction.  Not used internally when events are
                     passed directly; kept for dependency-injection patterns.
        aggregator:  An ``EventAggregator`` instance.
        config:      Engine-level configuration dict.  Recognised keys:
                     ``revenue_event`` (str, default ``"purchase"``),
                     ``revenue_property`` (str, default ``"amount"``).
    """

    def __init__(
        self,
        event_store: Any,
        aggregator: EventAggregator,
        config: Dict[str, Any],
    ) -> None:
        self._store = event_store
        self._agg = aggregator
        self._config = config or {}
        self._ts_builder = TimeSeriesBuilder(aggregator)

    # ------------------------------------------------------------------
    # Funnel analysis
    # ------------------------------------------------------------------

    def calculate_funnel(
        self,
        steps: List[FunnelStep],
        events: List[Event],
        date_range: Tuple[date, date],
    ) -> FunnelResult:
        """Compute a sequential funnel over *events* for the given *steps*.

        Algorithm:
        1. Filter events to *date_range* (inclusive).
        2. For each user, walk through steps in order.  A user "completes" step N
           if they have at least one matching event *after* their step N-1 event
           and within ``max_gap_hours`` of it (if set).
        3. ``counts[i]`` = number of users who completed step i.
        4. ``conversion_rates[i]`` = counts[i] / counts[0].
        5. ``drop_offs[i]`` = counts[i] - counts[i+1]  (last step drop_off = 0).
        6. ``median_time_to_convert[i]`` = median seconds between step 0 and step i.

        Args:
            steps:      Ordered list of FunnelStep definitions.
            events:     Full event list to analyse.
            date_range: (start_date, end_date) inclusive filter.

        Returns:
            FunnelResult with per-step statistics.
        """
        if not steps:
            return FunnelResult(
                steps=[], counts=[], conversion_rates=[], drop_offs=[],
                median_time_to_convert=[],
            )

        start_dt = datetime.combine(date_range[0], datetime.min.time())
        end_dt = datetime.combine(date_range[1], datetime.max.time())

        # Filter events to date range.
        in_range = [e for e in events if start_dt <= e.timestamp <= end_dt]

        # Build per-user event lookup grouped by event_name.
        user_events: Dict[str, List[Event]] = defaultdict(list)
        for event in in_range:
            user_events[event.user_id].append(event)

        # Sort each user's events by timestamp.
        for uid in user_events:
            user_events[uid].sort(key=lambda e: e.timestamp)

        def _step_matches(event: Event, step: FunnelStep) -> bool:
            if event.event_name != step.event_name:
                return False
            for k, v in (step.filters or {}).items():
                if event.properties.get(k) != v:
                    return False
            return True

        num_steps = len(steps)
        # per-user: list of (step_index completed, timestamp)
        user_completions: Dict[str, List[Tuple[int, datetime]]] = {}

        for uid, u_events in user_events.items():
            completions: List[Tuple[int, datetime]] = []
            # Walk steps greedily.
            step_idx = 0
            last_ts: Optional[datetime] = None
            for event in u_events:
                if step_idx >= num_steps:
                    break
                step = steps[step_idx]
                if _step_matches(event, step):
                    # Check gap constraint.
                    if last_ts is not None and step.max_gap_hours is not None:
                        gap_seconds = (event.timestamp - last_ts).total_seconds()
                        if gap_seconds > step.max_gap_hours * 3600:
                            # Gap exceeded — restart from step 0.
                            completions = []
                            step_idx = 0
                            last_ts = None
                            if _step_matches(event, steps[0]):
                                completions.append((0, event.timestamp))
                                last_ts = event.timestamp
                                step_idx = 1
                            continue
                    completions.append((step_idx, event.timestamp))
                    last_ts = event.timestamp
                    step_idx += 1
            user_completions[uid] = completions

        # Aggregate counts.
        step_user_sets: List[set] = [set() for _ in steps]
        # first_ts_by_user: first step timestamp per user
        first_ts_by_user: Dict[str, datetime] = {}
        step_convert_times: List[List[float]] = [[] for _ in steps]

        for uid, completions in user_completions.items():
            if not completions:
                continue
            reached_steps = {s for s, _ in completions}
            completed_count = 0
            ts_step0: Optional[datetime] = None
            for s_idx, ts in sorted(completions, key=lambda x: x[0]):
                completed_count += 1
                step_user_sets[s_idx].add(uid)
                if s_idx == 0:
                    ts_step0 = ts
                if ts_step0 is not None and s_idx > 0:
                    step_convert_times[s_idx].append(
                        (ts - ts_step0).total_seconds()
                    )

        counts = [len(s) for s in step_user_sets]
        base = counts[0] if counts[0] > 0 else 1
        conversion_rates = [c / base for c in counts]

        drop_offs: List[int] = []
        for i in range(len(counts)):
            if i < len(counts) - 1:
                drop_offs.append(max(0, counts[i] - counts[i + 1]))
            else:
                drop_offs.append(0)

        median_times: List[Optional[float]] = [None]
        for i in range(1, num_steps):
            median_times.append(_median_optional(step_convert_times[i]))

        return FunnelResult(
            steps=[s.name for s in steps],
            counts=counts,
            conversion_rates=conversion_rates,
            drop_offs=drop_offs,
            median_time_to_convert=median_times,
        )

    # ------------------------------------------------------------------
    # Cohort retention
    # ------------------------------------------------------------------

    def calculate_cohort_retention(
        self,
        config: CohortConfig,
        events: List[Event],
    ) -> CohortResult:
        """Compute cohort retention for users acquired on *config.cohort_date*.

        A user belongs to the cohort if their first occurrence of
        ``config.event_name`` falls on ``config.cohort_date``.

        For each period offset 0..config.periods, a user is counted as
        "retained" if they fired ``config.event_name`` during that period.
        ``retention_by_period[0]`` is always 1.0.

        Args:
            config: CohortConfig specifying the cohort date, event, and periods.
            events: Full event list.

        Returns:
            CohortResult with per-period retention rates.
        """
        target_event = config.event_name
        cohort_date = config.cohort_date

        # Find each user's first event date.
        first_date_by_user: Dict[str, date] = {}
        for event in events:
            if event.event_name == target_event:
                ev_date = event.timestamp.date()
                uid = event.user_id
                if uid not in first_date_by_user or ev_date < first_date_by_user[uid]:
                    first_date_by_user[uid] = ev_date

        # Cohort: users whose first event date == cohort_date.
        cohort_users = {
            uid for uid, d in first_date_by_user.items() if d == cohort_date
        }
        cohort_size = len(cohort_users)

        if cohort_size == 0:
            return CohortResult(
                cohort_date=cohort_date,
                cohort_size=0,
                retention_by_period=[1.0] + [0.0] * config.periods,
            )

        # Build activity sets: period_index -> set of active users.
        period_active: Dict[int, set] = defaultdict(set)
        for event in events:
            if event.event_name == target_event and event.user_id in cohort_users:
                period_idx = _date_to_period_index(
                    cohort_date, event.timestamp.date(), config.period_type
                )
                if 0 <= period_idx <= config.periods:
                    period_active[period_idx].add(event.user_id)

        retention: List[float] = []
        for p in range(config.periods + 1):
            if p == 0:
                retention.append(1.0)
            else:
                active = len(period_active.get(p, set()))
                retention.append(active / cohort_size)

        return CohortResult(
            cohort_date=cohort_date,
            cohort_size=cohort_size,
            retention_by_period=retention,
        )

    # ------------------------------------------------------------------
    # User segmentation
    # ------------------------------------------------------------------

    def segment_users(
        self,
        events: List[Event],
        segment: Segment,
    ) -> List[str]:
        """Return the list of user IDs whose events satisfy all conditions in *segment*.

        A user matches the segment if at least one of their events satisfies
        every condition in ``segment.conditions``.

        Args:
            events:  Full event list.
            segment: Segment definition with conditions.

        Returns:
            Sorted list of matching user IDs (deduplicated).
        """
        if not segment.conditions:
            # No conditions — return all users.
            return sorted({e.user_id for e in events})

        matching_users: set = set()
        for event in events:
            if all(_matches_condition(event, cond) for cond in segment.conditions):
                matching_users.add(event.user_id)

        return sorted(matching_users)

    # ------------------------------------------------------------------
    # Revenue metrics
    # ------------------------------------------------------------------

    def calculate_revenue_metrics(
        self,
        events: List[Event],
        date_range: Tuple[date, date],
    ) -> Dict[str, Any]:
        """Compute revenue-focused metrics over *date_range*.

        Only events named ``revenue_event`` (config key, default ``"purchase"``)
        contribute to revenue.  The revenue amount is read from the
        ``revenue_property`` (config key, default ``"amount"``).

        Returns a dict with:
            total_revenue          (float)
            average_order_value    (float)
            revenue_per_user       (float)
            daily_revenue_series   (List[Tuple[date, float]])

        Args:
            events:     Full event list.
            date_range: (start_date, end_date) inclusive.

        Returns:
            Dictionary of computed revenue metrics.
        """
        revenue_event = self._config.get("revenue_event", "purchase")
        revenue_property = self._config.get("revenue_property", "amount")

        start_dt = datetime.combine(date_range[0], datetime.min.time())
        end_dt = datetime.combine(date_range[1], datetime.max.time())

        purchase_events = [
            e
            for e in events
            if e.event_name == revenue_event and start_dt <= e.timestamp <= end_dt
        ]

        amounts: List[float] = []
        revenue_by_user: Dict[str, float] = defaultdict(float)
        for e in purchase_events:
            try:
                amt = float(e.properties.get(revenue_property, 0))
            except (TypeError, ValueError):
                amt = 0.0
            amounts.append(amt)
            revenue_by_user[e.user_id] += amt

        total_revenue = sum(amounts)
        aov = (total_revenue / len(amounts)) if amounts else 0.0
        num_users = len(revenue_by_user)
        revenue_per_user = (total_revenue / num_users) if num_users > 0 else 0.0

        daily_series = self._ts_builder.build_daily_series(
            purchase_events,
            MetricType.SUM,
            revenue_property,
            date_range[0],
            date_range[1],
        )

        return {
            "total_revenue": total_revenue,
            "average_order_value": aov,
            "revenue_per_user": revenue_per_user,
            "daily_revenue_series": daily_series,
        }

    # ------------------------------------------------------------------
    # Engagement score
    # ------------------------------------------------------------------

    def calculate_engagement_score(
        self,
        user_id: str,
        events: List[Event],
        weights: Dict[str, float],
    ) -> float:
        """Compute a weighted engagement score for *user_id*.

        Component metrics:
            session_count          — number of distinct sessions.
            event_count            — total events fired.
            days_active            — distinct calendar days with at least one event.
            feature_usage_breadth  — number of distinct event_name values.

        Each component is multiplied by its weight (default 1.0 if not in *weights*).

        Args:
            user_id: User to score.
            events:  Full event list.
            weights: Dict mapping component name to weight multiplier.

        Returns:
            Weighted engagement score as a float.
        """
        user_evts = [e for e in events if e.user_id == user_id]
        if not user_evts:
            return 0.0

        session_count = float(len({e.session_id for e in user_evts}))
        event_count = float(len(user_evts))
        days_active = float(len({e.timestamp.date() for e in user_evts}))
        feature_usage_breadth = float(len({e.event_name for e in user_evts}))

        components = {
            "session_count": session_count,
            "event_count": event_count,
            "days_active": days_active,
            "feature_usage_breadth": feature_usage_breadth,
        }

        score = 0.0
        for component, value in components.items():
            w = weights.get(component, 1.0)
            score += w * value
        return score

    # ------------------------------------------------------------------
    # Anomaly detection
    # ------------------------------------------------------------------

    def detect_anomalies(
        self,
        series: List[float],
        z_score_threshold: float = 3.0,
    ) -> List[int]:
        """Detect anomalous indices in *series* using a rolling z-score.

        For each index i, compute the z-score of series[i] relative to the
        mean and standard deviation of all preceding values (minimum window of 2).
        If |z| > z_score_threshold, i is flagged as anomalous.

        Args:
            series:             Ordered list of numeric values.
            z_score_threshold:  Number of standard deviations to flag.

        Returns:
            Sorted list of 0-indexed positions flagged as anomalies.
        """
        anomalies: List[int] = []
        if len(series) < 3:
            return anomalies

        for i in range(2, len(series)):
            window = series[:i]
            mean = statistics.mean(window)
            try:
                std = statistics.stdev(window)
            except statistics.StatisticsError:
                std = 0.0
            if std == 0.0:
                continue
            z = abs((series[i] - mean) / std)
            if z > z_score_threshold:
                anomalies.append(i)

        return anomalies

    # ------------------------------------------------------------------
    # LTV
    # ------------------------------------------------------------------

    def calculate_ltv(
        self,
        user_id: str,
        events: List[Event],
        discount_rate: float = 0.1,
    ) -> float:
        """Estimate the lifetime value for *user_id* with time-discounting.

        Groups revenue events by calendar month (period 0 = earliest purchase
        month).  Each period's revenue is discounted:
            discounted_revenue = revenue / (1 + discount_rate) ^ period_index

        Args:
            user_id:       User whose LTV to compute.
            events:        Full event list.
            discount_rate: Discount rate per period (e.g. 0.1 = 10 %).

        Returns:
            Discounted LTV as a float.  Returns 0.0 if user has no revenue events.
        """
        revenue_event = self._config.get("revenue_event", "purchase")
        revenue_property = self._config.get("revenue_property", "amount")

        user_purchase_events = [
            e
            for e in events
            if e.user_id == user_id and e.event_name == revenue_event
        ]

        if not user_purchase_events:
            return 0.0

        # Find earliest month.
        all_dates = [e.timestamp.date() for e in user_purchase_events]
        min_date = min(all_dates)
        base_month = (min_date.year, min_date.month)

        def _month_index(d: date) -> int:
            return (d.year - base_month[0]) * 12 + (d.month - base_month[1])

        revenue_by_period: Dict[int, float] = defaultdict(float)
        for e in user_purchase_events:
            period = _month_index(e.timestamp.date())
            try:
                amt = float(e.properties.get(revenue_property, 0))
            except (TypeError, ValueError):
                amt = 0.0
            revenue_by_period[period] += amt

        ltv = 0.0
        for period, revenue in revenue_by_period.items():
            ltv += revenue / ((1.0 + discount_rate) ** period)
        return ltv

    # ------------------------------------------------------------------
    # Top-N users
    # ------------------------------------------------------------------

    def get_top_n_users(
        self,
        events: List[Event],
        metric: str,
        n: int = 10,
    ) -> List[Tuple[str, float]]:
        """Return the top *n* users ranked by *metric*.

        Supported metric names:
            ``event_count``       — total events per user.
            ``session_count``     — distinct sessions per user.
            ``days_active``       — distinct active days per user.
            ``revenue``           — total purchase amount per user.
            ``engagement_score``  — default-weight engagement score.

        Args:
            events: Full event list.
            metric: Metric name (see above).
            n:      Number of top users to return.

        Returns:
            List of (user_id, score) tuples sorted descending by score,
            length min(n, total_users).
        """
        revenue_event = self._config.get("revenue_event", "purchase")
        revenue_property = self._config.get("revenue_property", "amount")

        all_users = list({e.user_id for e in events})
        scores: List[Tuple[str, float]] = []

        if metric == "event_count":
            counts: Dict[str, int] = defaultdict(int)
            for e in events:
                counts[e.user_id] += 1
            scores = [(uid, float(counts.get(uid, 0))) for uid in all_users]

        elif metric == "session_count":
            sessions: Dict[str, set] = defaultdict(set)
            for e in events:
                sessions[e.user_id].add(e.session_id)
            scores = [(uid, float(len(sessions[uid]))) for uid in all_users]

        elif metric == "days_active":
            days: Dict[str, set] = defaultdict(set)
            for e in events:
                days[e.user_id].add(e.timestamp.date())
            scores = [(uid, float(len(days[uid]))) for uid in all_users]

        elif metric == "revenue":
            rev: Dict[str, float] = defaultdict(float)
            for e in events:
                if e.event_name == revenue_event:
                    try:
                        amt = float(e.properties.get(revenue_property, 0))
                    except (TypeError, ValueError):
                        amt = 0.0
                    rev[e.user_id] += amt
            scores = [(uid, rev.get(uid, 0.0)) for uid in all_users]

        elif metric == "engagement_score":
            default_weights = {
                "session_count": 1.0,
                "event_count": 0.5,
                "days_active": 2.0,
                "feature_usage_breadth": 1.5,
            }
            scores = [
                (uid, self.calculate_engagement_score(uid, events, default_weights))
                for uid in all_users
            ]

        else:
            raise ValueError(f"Unknown metric: {metric!r}")

        scores.sort(key=lambda x: x[1], reverse=True)
        return scores[:n]
