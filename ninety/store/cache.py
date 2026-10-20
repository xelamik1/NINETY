"""Local cache of append-only evidence rows (roadmap A7).

Why: reading every NBA game and player line from Supabase on each forecast run is slow and, on
opening night 2026-10-20, timed out. Evidence tables never change a stored row (triggers forbid
it), so a copy kept on this PC stays correct; each run only asks for rows CREATED since the last
sync. created_at is the server's insert time, so a late backfill of an old game is still picked up.

Safety:
- every sync re-asks for a 15-minute overlap (rows committed slightly out of order) and merges by
  primary key, so a row is never counted twice;
- the file is rebuilt from scratch weekly, or whenever it is missing, unreadable or for a
  different query;
- writes are atomic (temp file + rename), so a crash never leaves half a file.
Only stores given a `cache_dir` use it (open_store sets one for Supabase); otherwise it is a plain read.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import threading
from .base import StoreError
from .schema import table

VERSION = 1
OVERLAP = timedelta(minutes=15)
REBUILD_AFTER = timedelta(days=7)
EARLIEST = datetime.min.replace(tzinfo=timezone.utc)


def _instant(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


def _path(cache_dir, table_name, where):
    key = json.dumps({"table": table_name, "where": where or {}}, sort_keys=True)
    return Path(cache_dir) / f"{table_name}-{hashlib.sha256(key.encode()).hexdigest()[:12]}.json"


def _load(path, table_name, where, now):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (data.get("version") != VERSION or data.get("table") != table_name or data.get("where") != (where or {})
            or not data.get("synced_until") or now - _instant(data["built_at"]) > REBUILD_AFTER):
        return None
    return data


def _save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}-{threading.get_ident()}.tmp")   # web server threads too
    tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def cached_rows(store, table_name, where=None, order_by="observed_at", now=None):
    """-> every row of an append-only table matching `where` (equality filters), sorted by order_by."""
    spec = table(table_name)
    if spec.rule != "append_only" or "created_at" not in spec.columns:
        raise StoreError(f"{table_name}: only append-only evidence tables can be cached")
    cache_dir = getattr(store, "cache_dir", None)
    if not cache_dir:
        return store.select_all(table_name, where, order_by=order_by)
    now = now or datetime.now(timezone.utc)
    path = _path(cache_dir, table_name, where)
    data = _load(path, table_name, where, now)
    key = lambda r: tuple(r[c] for c in spec.primary_key)
    timed = spec.types.get(order_by) == "timestamptz"
    sort_key = lambda r: ((_instant(r[order_by]) if r.get(order_by) else EARLIEST) if timed else (r.get(order_by) or ""), key(r))
    if data is None:
        rows = store.select_all(table_name, where, order_by=order_by)
        data = {"version": VERSION, "table": table_name, "where": where or {}, "built_at": now.isoformat(), "rows": rows}
    else:
        since = (_instant(data["synced_until"]) - OVERLAP).isoformat()
        merged = {key(r): r for r in data["rows"]}
        for r in store.select_all(table_name, where, order_by=order_by, newer_than=("created_at", since)):
            merged[key(r)] = r
        data["rows"] = list(merged.values())
    stamps = [r["created_at"] for r in data["rows"] if r.get("created_at")]
    if not stamps:                       # nothing to sync from: never trust an empty / stampless copy
        return sorted(data["rows"], key=sort_key)
    data["synced_until"] = max(stamps, key=_instant)
    data["rows"].sort(key=sort_key)
    _save(path, data)
    return data["rows"]
