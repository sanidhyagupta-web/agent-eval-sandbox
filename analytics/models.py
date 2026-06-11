"""
Analytics data models for the analytics engine.

Defines enums, dataclasses, and result types used throughout the analytics pipeline.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Dict, List, Optional, Any


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class MetricType(str, Enum):
    """Supported metric aggregation types."""

    COUNT = "count"
    SUM = "sum"
    AVERAGE = "average"
    PERCENTILE = "percentile"
    UNIQUE = "unique"
    RATE = "rate"


class AggregationPeriod(str, Enum):
    """Time granularity for aggregations and cohort analysis."""

    HOURLY = "hourly"
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"


class SegmentOperator(str, Enum):
    """Operators for segment condition matching."""

    EQUALS = "equals"
    IN = "in"
    GREATER_THAN = "greater_than"
    LESS_THAN = "less_than"
    CONTAINS = "contains"


# ---------------------------------------------------------------------------
# Core Event
# ---------------------------------------------------------------------------


@dataclass
class Event:
    """
    Represents a single analytics event emitted by a user.

    Attributes:
        event_id:    Unique identifier for this event.
        user_id:     Identifier of the user who triggered the event.
        event_name:  Name / type of the event (e.g. "page_view", "purchase").
        properties:  Arbitrary key-value payload attached to the event.
        timestamp:   UTC datetime when the event occurred.
        session_id:  Identifier of the session in which the event occurred.
        device_type: Device category (e.g. "mobile", "desktop", "tablet").
    """

    event_id: str
    user_id: str
    event_name: str
    properties: Dict[str, Any]
    timestamp: datetime
    session_id: str
    device_type: str

    @classmethod
    def create(
        cls,
        user_id: str,
        event_name: str,
        properties: Optional[Dict[str, Any]] = None,
        timestamp: Optional[datetime] = None,
        session_id: Optional[str] = None,
        device_type: str = "desktop",
    ) -> "Event":
        """Convenience factory that fills in defaults for optional fields."""
        return cls(
            event_id=str(uuid.uuid4()),
            user_id=user_id,
            event_name=event_name,
            properties=properties or {},
            timestamp=timestamp or datetime.utcnow(),
            session_id=session_id or str(uuid.uuid4()),
            device_type=device_type,
        )


# ---------------------------------------------------------------------------
# Funnel models
# ---------------------------------------------------------------------------


@dataclass
class FunnelStep:
    """
    Defines a single step within a funnel analysis.

    Attributes:
        name:          Human-readable label for this step.
        event_name:    The event name that counts as completing this step.
        filters:       Key-value pairs that must match the event's properties.
        max_gap_hours: Maximum hours allowed between consecutive steps.
                       ``None`` means no gap enforcement.
    """

    name: str
    event_name: str
    filters: Dict[str, Any] = field(default_factory=dict)
    max_gap_hours: Optional[int] = None


@dataclass
class FunnelResult:
    """
    Result of a funnel analysis.

    Attributes:
        steps:                    Ordered step names.
        counts:                   Number of users who reached each step.
        conversion_rates:         Fraction of step-1 users who reached each step.
        drop_offs:                Users lost between consecutive steps.
        median_time_to_convert:   Median seconds from step 1 to each step.
                                  ``None`` for step 1 (baseline).
    """

    steps: List[str]
    counts: List[int]
    conversion_rates: List[float]
    drop_offs: List[int]
    median_time_to_convert: List[Optional[float]]


# ---------------------------------------------------------------------------
# Cohort models
# ---------------------------------------------------------------------------


@dataclass
class CohortConfig:
    """
    Configuration for cohort retention analysis.

    Attributes:
        cohort_date:  The date that defines cohort membership (first event date).
        period_type:  Granularity of retention periods (daily, weekly, monthly).
        periods:      Number of periods to track after the cohort date.
        event_name:   The event used to determine activity / return.
    """

    cohort_date: date
    period_type: AggregationPeriod
    periods: int
    event_name: str


@dataclass
class CohortResult:
    """
    Result of cohort retention analysis.

    Attributes:
        cohort_date:         The anchor date for the cohort.
        cohort_size:         Total number of users in the cohort.
        retention_by_period: Retention rates indexed by period offset.
                             Index 0 is always 1.0 (100% baseline).
    """

    cohort_date: date
    cohort_size: int
    retention_by_period: List[float]


# ---------------------------------------------------------------------------
# Segmentation models
# ---------------------------------------------------------------------------


@dataclass
class Segment:
    """
    Defines a user segment via a list of property conditions.

    Attributes:
        name:        Human-readable segment name.
        conditions:  List of condition dicts.  Each dict should contain:
                     ``field``, ``operator`` (SegmentOperator value), ``value``.
    """

    name: str
    conditions: List[Dict[str, Any]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Generic metric result
# ---------------------------------------------------------------------------


@dataclass
class MetricResult:
    """
    A single computed metric value with metadata.

    Attributes:
        metric_name:  Name of the metric.
        value:        Computed numeric value.
        period:       The time period this metric covers (ISO string or label).
        dimensions:   Slice/group-by dimensions applied when computing the metric.
        computed_at:  UTC datetime when the metric was computed.
    """

    metric_name: str
    value: float
    period: str
    dimensions: Dict[str, Any]
    computed_at: datetime
