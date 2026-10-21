"""Storage watch (C11): how full the brain is and how fast it grows.

Each check is appended to runtime/storage-history.json (local, tiny). Growth = change between the
oldest check in the last 7 days and now, per day. The Supabase free plan stops at 500 MB.
"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

LIMIT_BYTES = 500 * 1024 * 1024
WARN_AT = 0.8
HISTORY = Path("runtime/storage-history.json")


def _instant(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def check(store, now=None, history_path=HISTORY):
    """-> dict with size, top tables, MB/day (None until two checks a few hours apart), days left."""
    now = now or datetime.now(timezone.utc)
    report = store.storage_report()
    path = Path(history_path)
    try:
        history = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        history = []
    history = [h for h in history if now - _instant(h["at"]) <= timedelta(days=30)]
    history.append({"at": now.isoformat(), "bytes": report["database_bytes"]})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(history), encoding="utf-8")
    window = [h for h in history if now - _instant(h["at"]) <= timedelta(days=7)]
    first = window[0]
    hours = (now - _instant(first["at"])).total_seconds() / 3600
    per_day = (report["database_bytes"] - first["bytes"]) / hours * 24 if hours >= 6 else None
    used = report["database_bytes"]
    left = None if not per_day or per_day <= 0 else (LIMIT_BYTES - used) / per_day
    top = sorted(report["tables"].items(), key=lambda kv: -kv[1])[:6]
    return {"bytes": used, "share": used / LIMIT_BYTES, "per_day": per_day, "days_left": left, "top": top,
            "warn": used / LIMIT_BYTES >= WARN_AT or (left is not None and left < 14)}


def describe(r):
    mb = lambda b: f"{b / 1024 / 1024:.0f} MB"
    lines = [f"Brain size: {mb(r['bytes'])} of 500 MB ({r['share']:.0%})."]
    lines.append("Biggest: " + ", ".join(f"{name} {mb(size)}" for name, size in r["top"]))
    if r["per_day"] is None:
        lines.append("Growth: not known yet (needs two checks at least 6 hours apart; the autopilot checks daily).")
    else:
        lines.append(f"Growth: {r['per_day'] / 1024 / 1024:.1f} MB/day over the last checks"
                     + (f" -> about {r['days_left']:.0f} days until 500 MB." if r["days_left"] else "."))
    if r["warn"]:
        lines.append("WARNING: plan for it now - trim old data or move to Supabase Pro (8 GB).")
    return "\n".join(lines)
