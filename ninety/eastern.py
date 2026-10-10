"""US Eastern time without a time-zone database (Windows Python ships without tzdata).

US rule since 2007: daylight time from the second Sunday of March 02:00 local
to the first Sunday of November 02:00 local.
"""
from datetime import datetime, timedelta, timezone

EST = timezone(timedelta(hours=-5), "EST")
EDT = timezone(timedelta(hours=-4), "EDT")


def _nth_sunday(year, month, n):
    first = datetime(year, month, 1)
    return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))


def to_eastern(moment):
    """Aware datetime -> the same instant in US Eastern (EST or EDT)."""
    if moment.tzinfo is None:
        raise ValueError("timezone-aware datetime required")
    instant = moment.astimezone(timezone.utc)
    year = instant.year
    starts = _nth_sunday(year, 3, 2).replace(hour=7, tzinfo=timezone.utc)   # 02:00 EST
    ends = _nth_sunday(year, 11, 1).replace(hour=6, tzinfo=timezone.utc)    # 02:00 EDT
    return instant.astimezone(EDT if starts <= instant < ends else EST)


def today_eastern(now=None):
    """Calendar date in US Eastern, as YYYY-MM-DD."""
    return to_eastern(now or datetime.now(timezone.utc)).date().isoformat()
