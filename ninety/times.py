"""Stored timestamps -> datetimes (one shared parser; the brain stores ISO-8601 text, sometimes with 'Z')."""
from datetime import datetime, timezone


def instant(text):
    """'2026-10-21T23:00:00Z' -> aware datetime, keeping the stored offset."""
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def instant_utc(text):
    """Same instant, converted to UTC."""
    return instant(text).astimezone(timezone.utc)
