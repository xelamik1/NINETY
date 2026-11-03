"""Stored timestamps -> datetimes (one shared parser; the brain stores ISO-8601 text, sometimes with 'Z')."""
from datetime import datetime, timezone


def instant(text):
    """'2026-10-21T23:00:00Z' -> aware datetime, keeping the stored offset."""
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def instant_utc(text):
    """Same instant, converted to UTC."""
    return instant(text).astimezone(timezone.utc)


class Clock:
    """A run's clock: starts at `now` (real or a test's fixed time) and moves with real elapsed time, so a
    timestamp says when the work FINISHED or a response ARRIVED, not when the run began (AUDIT-3 F1/F2)."""

    def __init__(self, now=None):
        import time
        self._monotonic = time.monotonic
        self.start, self._t0 = now or datetime.now(timezone.utc), time.monotonic()

    def __call__(self):
        from datetime import timedelta
        return self.start + timedelta(seconds=self._monotonic() - self._t0)
