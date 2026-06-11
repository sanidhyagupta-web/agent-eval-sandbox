"""
Low-level aggregation primitives and time-series builders.

``EventAggregator`` performs statistical aggregations over lists of Event objects.
``TimeSeriesBuilder`` constructs time-indexed series and applies transformations.
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from analytics.models import Event, MetricType


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _matches_filters(event: Event, filters: Optional[Dict[str, Any]]) -> bool:
    """Return True if *event* matches every key-value pair in *filters*."""
    if not filters:
        return True
    for key, value in filters.items():
        if event.properties.get(key) != value:
            return False
    return True


def _filtered(events: List[Event], filters: Optional[Dict[str, Any]]) -> List[Event]:
    """Return the subset of *events* that match *filters*."""
    if not filters:
        return events
    return [e for e in events if _matches_filters(e, filters)]


def _numeric_values(
    events: List[Event],
    property_name: str,
    filters: Optional[Dict[str, Any]] = None,
) -> List[float]:
    """Extract numeric property values from filtered events, skipping missing/non-numeric entries."""
    result: List[float] = []
    for event in _filtered(events, filters):
        raw = event.properties.get(property_name)
        if raw is not None:
            try:
                result.append(float(raw))
            except (TypeError, ValueError):
                pass
    return result


# ---------------------------------------------------------------------------
# EventAggregator
# ---------------------------------------------------------------------------


class EventAggregator:
    """
    Provides statistical aggregation operations over collections of Event objects.

    All methods accept an optional *filters* dict; only events whose properties
    contain every key-value pair in *filters* are included in the computation.
    """

    # ------------------------------------------------------------------
    # Count
    # ------------------------------------------------------------------

    def count_events(
        self,
        events: List[Event],
        filters: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Return the number of events that match *filters*.

        Args:
            events:  Event list to aggregate.
            filters: Optional property-equality filters.

        Returns:
            Integer count of matching events.
        """
        return len(_filtered(events, filters))

    # ------------------------------------------------------------------
    # Sum
    # ------------------------------------------------------------------

    def sum_property(
        self,
        events: List[Event],
        property_name: str,
        filters: Optional[Dict[str, Any]] = None,
    ) -> float:
        """Return the sum of *property_name* across matching events.

        Args:
            events:        Event list.
            property_name: Numeric property key to sum.
            filters:       Optional property-equality filters.

        Returns:
            Sum as a float.  Returns 0.0 if no matching events or property absent.
        """
        values = _numeric_values(events, property_name, filters)
        return float(sum(values)) if values else 0.0

    # ------------------------------------------------------------------
    # Average
    # ------------------------------------------------------------------

    def average_property(
        self,
        events: List[Event],
        property_name: str,
        filters: Optional[Dict[str, Any]] = None,
    ) -> float:
        """Return the mean of *property_name* across matching events.

        Args:
            events:        Event list.
            property_name: Numeric property key.
            filters:       Optional property-equality filters.

        Returns:
            Arithmetic mean as a float.  Returns 0.0 if no values found.
        """
        values = _numeric_values(events, property_name, filters)
        if not values:
            return 0.0
        return statistics.mean(values)

    # ------------------------------------------------------------------
    # Percentile
    # ------------------------------------------------------------------

    def percentile(
        self,
        events: List[Event],
        property_name: str,
        p: float,
        filters: Optional[Dict[str, Any]] = None,
    ) -> float:
        """Return the p-th percentile of *property_name* using the nearest-rank method.

        Args:
            events:        Event list.
            property_name: Numeric property key.
            p:             Percentile as a value in [0.0, 1.0].
            filters:       Optional property-equality filters.

        Returns:
            The nearest-rank percentile value.  Returns 0.0 if no values found.

        Raises:
            ValueError: If *p* is not in [0.0, 1.0].
        """
        if not (0.0 <= p <= 1.0):
            raise ValueError(f"p must be in [0.0, 1.0], got {p!r}")

        values = sorted(_numeric_values(events, property_name, filters))
        if not values:
            return 0.0

        n = len(values)
        if n == 1:
            return values[0]

        # Nearest-rank method: rank = ceil(p * n), 1-indexed.
        rank = math.ceil(p * n)
        rank = max(1, min(rank, n))  # clamp to valid range
        return values[rank - 1]

    # ------------------------------------------------------------------
    # Unique count
    # ------------------------------------------------------------------

    def unique_count(
        self,
        events: List[Event],
        field: str,
        filters: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Return the number of distinct values of *field* across matching events.

        *field* can be a top-level Event attribute (e.g. ``"user_id"``) or a
        key inside ``event.properties``.

        Args:
            events:  Event list.
            field:   Attribute or property key to count distinct values of.
            filters: Optional property-equality filters.

        Returns:
            Count of unique non-None values.
        """
        seen = set()
        for event in _filtered(events, filters):
            # Try top-level attribute first, then properties dict.
            if hasattr(event, field):
                value = getattr(event, field)
            else:
                value = event.properties.get(field)
            if value is not None:
                seen.add(value)
        return len(seen)

    # ------------------------------------------------------------------
    # Rate
    # ------------------------------------------------------------------

    def event_rate(
        self,
        events: List[Event],
        window_hours: float,
    ) -> float:
        """Return the average event rate in events-per-hour over *window_hours*.

        Args:
            events:       Event list (no filtering applied).
            window_hours: Duration of the observation window in hours.

        Returns:
            Events per hour.  Returns 0.0 if *window_hours* <= 0 or no events.
        """
        if window_hours <= 0 or not events:
            return 0.0
        return len(events) / window_hours


# ---------------------------------------------------------------------------
# TimeSeriesBuilder
# ---------------------------------------------------------------------------


class TimeSeriesBuilder:
    """
    Constructs time-indexed metric series from Event lists, and provides
    helper transforms (gap-fill, moving average, week-over-week change).
    """

    def __init__(self, aggregator: Optional[EventAggregator] = None) -> None:
        self._agg = aggregator or EventAggregator()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _bucket_events_by_date(
        self, events: List[Event]
    ) -> Dict[date, List[Event]]:
        buckets: Dict[date, List[Event]] = defaultdict(list)
        for event in events:
            buckets[event.timestamp.date()].append(event)
        return buckets

    def _bucket_events_by_hour(
        self, events: List[Event]
    ) -> Dict[datetime, List[Event]]:
        buckets: Dict[datetime, List[Event]] = defaultdict(list)
        for event in events:
            hour_key = event.timestamp.replace(minute=0, second=0, microsecond=0)
            buckets[hour_key].append(event)
        return buckets

    def _aggregate_bucket(
        self,
        bucket: List[Event],
        metric: MetricType,
        property_name: str,
    ) -> float:
        if metric == MetricType.COUNT:
            return float(self._agg.count_events(bucket))
        elif metric == MetricType.SUM:
            return self._agg.sum_property(bucket, property_name)
        elif metric == MetricType.AVERAGE:
            return self._agg.average_property(bucket, property_name)
        elif metric == MetricType.UNIQUE:
            return float(self._agg.unique_count(bucket, property_name))
        elif metric == MetricType.PERCENTILE:
            # Default to p95 when called from time-series context.
            return self._agg.percentile(bucket, property_name, 0.95)
        elif metric == MetricType.RATE:
            return self._agg.event_rate(bucket, 24.0)
        else:
            raise ValueError(f"Unsupported MetricType: {metric!r}")

    # ------------------------------------------------------------------
    # Daily series
    # ------------------------------------------------------------------

    def build_daily_series(
        self,
        events: List[Event],
        metric: MetricType,
        property_name: str,
        from_date: date,
        to_date: date,
    ) -> List[Tuple[date, float]]:
        """Build a daily metric series between *from_date* and *to_date* (inclusive).

        Each bucket contains events whose timestamp falls on that calendar day.
        Days with no events receive a value of 0.0.

        Args:
            events:        Raw event list.
            metric:        Aggregation type.
            property_name: Property key used for SUM / AVERAGE / PERCENTILE metrics.
            from_date:     Inclusive start date.
            to_date:       Inclusive end date.

        Returns:
            List of (date, value) tuples in ascending date order.
        """
        buckets = self._bucket_events_by_date(events)
        result: List[Tuple[date, float]] = []
        current = from_date
        while current <= to_date:
            bucket = buckets.get(current, [])
            value = self._aggregate_bucket(bucket, metric, property_name)
            result.append((current, value))
            current += timedelta(days=1)
        return result

    # ------------------------------------------------------------------
    # Hourly series
    # ------------------------------------------------------------------

    def build_hourly_series(
        self,
        events: List[Event],
        metric: MetricType,
        from_dt: datetime,
        to_dt: datetime,
    ) -> List[Tuple[datetime, float]]:
        """Build an hourly metric series between *from_dt* and *to_dt* (inclusive).

        Each bucket groups events by the top-of-the-hour timestamp.

        Args:
            events:   Raw event list.
            metric:   Aggregation type (COUNT only; property_name is empty string).
            from_dt:  Inclusive start datetime (floored to hour).
            to_dt:    Inclusive end datetime (floored to hour).

        Returns:
            List of (datetime, value) tuples in ascending order.
        """
        buckets = self._bucket_events_by_hour(events)
        result: List[Tuple[datetime, float]] = []
        start = from_dt.replace(minute=0, second=0, microsecond=0)
        end = to_dt.replace(minute=0, second=0, microsecond=0)
        current = start
        while current <= end:
            bucket = buckets.get(current, [])
            value = self._aggregate_bucket(bucket, metric, "")
            result.append((current, value))
            current += timedelta(hours=1)
        return result

    # ------------------------------------------------------------------
    # Gap fill
    # ------------------------------------------------------------------

    def fill_gaps(
        self,
        series: List[Tuple],
        start: Any,
        end: Any,
        fill_value: float = 0.0,
    ) -> List[Tuple]:
        """Fill missing time periods between *start* and *end* with *fill_value*.

        Works for both ``date`` and ``datetime`` keys.  The step size is inferred
        from the existing entries (1 day for ``date``, 1 hour for ``datetime``).

        Args:
            series:     Existing (timestamp, value) list; may have gaps.
            start:      Inclusive start key.
            end:        Inclusive end key.
            fill_value: Value to insert for missing periods.

        Returns:
            Complete series with no gaps, sorted by timestamp.
        """
        existing = {ts: val for ts, val in series}

        if isinstance(start, datetime):
            step = timedelta(hours=1)
        else:
            step = timedelta(days=1)

        result: List[Tuple] = []
        current = start
        while current <= end:
            result.append((current, existing.get(current, fill_value)))
            current += step
        return result

    # ------------------------------------------------------------------
    # Moving average
    # ------------------------------------------------------------------

    def calculate_moving_average(
        self,
        series: List[float],
        window: int,
    ) -> List[float]:
        """Compute a simple moving average over *series* with the given *window*.

        For positions where the full window is not yet available (i.e. i < window),
        the average of the available preceding values (including the current one) is used.

        Args:
            series: Ordered list of numeric values.
            window: Number of periods to include in each average.

        Returns:
            List of smoothed values of the same length as *series*.
        """
        if not series:
            return []
        result: List[float] = []
        for i, _ in enumerate(series):
            start_idx = max(0, i - window + 1)
            window_vals = series[start_idx : i + 1]
            result.append(statistics.mean(window_vals))
        return result

    # ------------------------------------------------------------------
    # Week-over-week change
    # ------------------------------------------------------------------

    def calculate_week_over_week_change(
        self,
        current_series: List[float],
        prior_series: List[float],
    ) -> List[float]:
        """Compute the week-over-week percentage change for each aligned period.

        change[i] = (current[i] - prior[i]) / prior[i]  when prior[i] != 0
        change[i] = 0.0  when prior[i] == 0 (avoids division by zero)

        Both series are aligned by index; the shorter series determines the output length.

        Args:
            current_series: Metric values for the current week.
            prior_series:   Metric values for the prior week.

        Returns:
            List of fractional changes (e.g. 0.25 = +25 %).
        """
        result: List[float] = []
        length = min(len(current_series), len(prior_series))
        for i in range(length):
            prior = prior_series[i]
            current = current_series[i]
            if prior == 0.0:
                result.append(0.0)
            else:
                result.append((current - prior) / prior)
        return result
