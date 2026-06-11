"""
Formatting utilities for the financial reporting pipeline.

All presentation-layer helpers live here so that callers (PDF generator,
email receipts, audit logger, etc.) share a single source of truth for how
values are rendered.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Optional

from .models import Currency


# ---------------------------------------------------------------------------
# Currency formatting
# ---------------------------------------------------------------------------

def format_currency(amount: Decimal, currency: Currency) -> str:
    """
    Format a currency amount for display.

    Changed in this PR: now includes currency code prefix for international support.
    Previously returned bare dollar amounts like '$1,234.56'.
    Now returns currency-prefixed amounts like 'USD 1,234.56'.

    Parameters
    ----------
    amount:
        The monetary value to format.
    currency:
        The ISO 4217 currency enum member indicating which currency the amount
        is denominated in.

    Returns
    -------
    str
        A human-readable string such as ``"USD 1,234.56"`` or ``"EUR 99.00"``.

    Examples
    --------
    >>> from decimal import Decimal
    >>> from reporting.models import Currency
    >>> format_currency(Decimal("1234.56"), Currency.USD)
    'USD 1,234.56'
    >>> format_currency(Decimal("99"), Currency.EUR)
    'EUR 99.00'
    """
    # NEW implementation (changed in this PR):
    return f"{currency.value} {amount:,.2f}"

    # OLD implementation that was here before (shown as comment for reference):
    # symbol_map = {
    #     Currency.USD: "$",
    #     Currency.EUR: "€",
    #     Currency.GBP: "£",
    #     Currency.CAD: "CA$",
    #     Currency.AUD: "AU$",
    #     Currency.JPY: "¥",
    # }
    # symbol = symbol_map.get(currency, currency.value)
    # return f"{symbol}{amount:,.2f}"


def format_currency_range(
    low: Decimal,
    high: Decimal,
    currency: Currency,
    separator: str = " – ",
) -> str:
    """Return a formatted range string, e.g. ``'USD 100.00 – USD 500.00'``."""
    return f"{format_currency(low, currency)}{separator}{format_currency(high, currency)}"


def parse_currency_code(formatted: str) -> Optional[Currency]:
    """
    Extract the Currency enum member from a formatted amount string.

    Works with the *new* format (``"USD 1,234.56"``) only.  Returns ``None``
    if the string does not begin with a known currency code.
    """
    if not formatted:
        return None
    code = formatted.split(" ", 1)[0].upper()
    try:
        return Currency(code)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Percentage formatting
# ---------------------------------------------------------------------------

def format_percentage(value: float, decimals: int = 1) -> str:
    """
    Format a floating-point ratio as a percentage string.

    Parameters
    ----------
    value:
        The numeric percentage value (e.g. ``12.5`` for 12.5 %).
    decimals:
        Number of decimal places to include (default ``1``).

    Returns
    -------
    str
        For example ``"12.5%"`` or ``"0.0%"``.

    Examples
    --------
    >>> format_percentage(12.5)
    '12.5%'
    >>> format_percentage(0.333, decimals=2)
    '0.33%'
    """
    return f"{value:.{decimals}f}%"


def format_percentage_change(old: float, new: float, decimals: int = 1) -> str:
    """
    Return a signed percentage-change string between *old* and *new*.

    Examples
    --------
    >>> format_percentage_change(100.0, 115.0)
    '+15.0%'
    >>> format_percentage_change(100.0, 85.0)
    '-15.0%'
    """
    if old == 0:
        return "N/A"
    change = ((new - old) / abs(old)) * 100
    sign = "+" if change >= 0 else ""
    return f"{sign}{change:.{decimals}f}%"


# ---------------------------------------------------------------------------
# Date / time formatting
# ---------------------------------------------------------------------------

def format_date(dt: datetime, fmt: str = "%Y-%m-%d") -> str:
    """
    Format a :class:`datetime` as a date string.

    Parameters
    ----------
    dt:
        The datetime to format.
    fmt:
        :func:`strftime` format string (default ``"%Y-%m-%d"``).

    Returns
    -------
    str
        Formatted date string.

    Examples
    --------
    >>> from datetime import datetime
    >>> format_date(datetime(2024, 3, 15))
    '2024-03-15'
    >>> format_date(datetime(2024, 3, 15), "%d/%m/%Y")
    '15/03/2024'
    """
    return dt.strftime(fmt)


def format_datetime(dt: datetime, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """Return a fully qualified datetime string including time-of-day."""
    return dt.strftime(fmt)


def format_date_range(start: datetime, end: datetime, fmt: str = "%Y-%m-%d") -> str:
    """Return a human-readable date range, e.g. ``'2024-01-01 to 2024-01-31'``."""
    return f"{format_date(start, fmt)} to {format_date(end, fmt)}"


# ---------------------------------------------------------------------------
# Numeric formatting
# ---------------------------------------------------------------------------

def format_number(n: float, decimals: int = 0) -> str:
    """
    Format a number with thousands separators.

    Parameters
    ----------
    n:
        The number to format.
    decimals:
        Number of decimal places (default ``0``).

    Returns
    -------
    str
        For example ``"1,234,567"`` or ``"1,234.56"``.

    Examples
    --------
    >>> format_number(1234567)
    '1,234,567'
    >>> format_number(1234.5678, decimals=2)
    '1,234.57'
    """
    return f"{n:,.{decimals}f}"


def format_bytes(num_bytes: int) -> str:
    """
    Return a human-readable byte count string.

    Examples
    --------
    >>> format_bytes(1024)
    '1.0 KB'
    >>> format_bytes(1_048_576)
    '1.0 MB'
    """
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num_bytes) < 1024.0:
            return f"{num_bytes:.1f} {unit}"
        num_bytes /= 1024.0  # type: ignore[assignment]
    return f"{num_bytes:.1f} PB"


# ---------------------------------------------------------------------------
# String formatting
# ---------------------------------------------------------------------------

def truncate_string(s: str, max_len: int, suffix: str = "...") -> str:
    """
    Truncate *s* to *max_len* characters, appending *suffix* if truncated.

    Parameters
    ----------
    s:
        Input string.
    max_len:
        Maximum allowed length of the returned string (including suffix).
    suffix:
        String appended when truncation occurs (default ``"..."``).

    Returns
    -------
    str
        The original string if it fits within *max_len*, otherwise a truncated
        version with *suffix* appended.

    Examples
    --------
    >>> truncate_string("Hello, World!", 8)
    'Hello...'
    >>> truncate_string("Hi", 10)
    'Hi'
    """
    if len(s) <= max_len:
        return s
    return s[: max_len - len(suffix)] + suffix


def format_name(first: str, last: str, style: str = "full") -> str:
    """
    Combine a first and last name according to *style*.

    Styles:
    - ``"full"``  → ``"Jane Doe"``
    - ``"last_first"`` → ``"Doe, Jane"``
    - ``"initials"`` → ``"J.D."``
    """
    if style == "last_first":
        return f"{last}, {first}"
    if style == "initials":
        fi = first[0].upper() + "." if first else ""
        li = last[0].upper() + "." if last else ""
        return f"{fi}{li}"
    return f"{first} {last}"


def format_id(id_str: str, prefix: str = "", pad_len: int = 8) -> str:
    """
    Return a zero-padded, optionally prefixed identifier string.

    Examples
    --------
    >>> format_id("42", prefix="TXN-", pad_len=6)
    'TXN-000042'
    """
    numeric_part = id_str.lstrip("0") or "0"
    try:
        return f"{prefix}{int(numeric_part):0{pad_len}d}"
    except ValueError:
        return f"{prefix}{id_str}"


# ---------------------------------------------------------------------------
# Duration formatting
# ---------------------------------------------------------------------------

def format_duration(seconds: int) -> str:
    """
    Convert a duration in seconds to a human-readable ``"Xh Ym Zs"`` string.

    Parameters
    ----------
    seconds:
        Total duration in whole seconds.

    Returns
    -------
    str
        Compact duration string, e.g. ``"2h 15m 30s"``.  Hours and minutes
        are omitted when they are zero, unless the entire duration is zero.

    Examples
    --------
    >>> format_duration(8130)
    '2h 15m 30s'
    >>> format_duration(75)
    '1m 15s'
    >>> format_duration(45)
    '45s'
    >>> format_duration(0)
    '0s'
    """
    if seconds < 0:
        raise ValueError("Duration must be non-negative.")

    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)

    parts = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")

    return " ".join(parts)


def format_timedelta(td: timedelta) -> str:
    """Wrapper around :func:`format_duration` that accepts a :class:`timedelta`."""
    return format_duration(int(td.total_seconds()))
