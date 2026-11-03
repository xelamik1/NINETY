"""Backups of the brain + a restore drill (roadmap A9).

Why: the Supabase free plan keeps no backups. One bad migration or account problem would lose every
forecast, price and result we have collected, and frozen pre-game forecasts can never be re-made.

How (runtime/backups/, gzip JSON lines, one folder per table, manifest.json says what is where):
- append-only evidence tables (games, forecasts, prices, ...): only rows CREATED since the last backup
  are fetched (created_at = the server's insert time, with a 15-minute overlap for rows committed
  slightly out of order). Rows already in the previous part are dropped, so every row is stored once.
  These rows can never change (database triggers forbid it), so old parts stay correct forever.
- every other table (teams, players, model versions, runs, ...) can change: a full copy each time,
  the newest KEEP_SNAPSHOTS kept.
Files are written to a temp name and renamed, and the manifest is saved last, so a crash mid-backup
leaves the previous backup intact.

The restore drill loads the newest backup into a fresh local SQLite brain through the normal store
rules and checks that every table has exactly the number of rows the manifest promises.
"""
from datetime import datetime, timedelta, timezone
import gzip
import json
import os
from pathlib import Path
from ..store.base import StoreError
from ..store.schema import tables
from ..times import instant_utc as _instant

ROOT = Path("runtime/backups")
VERSION = 1
OVERLAP = timedelta(minutes=15)
KEEP_SNAPSHOTS = 7
PAGE = 1000


def _stamp(now):
    return now.strftime("%Y%m%dT%H%M%S")


def _key(spec, row):
    return json.dumps([row.get(c) for c in spec.primary_key])


def _write_rows(path, row_pages):
    """Stream pages of rows into a gzip JSON-lines file (atomic). -> (rows written, newest created_at)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    count, newest = 0, None
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        for rows in row_pages:
            for row in rows:
                f.write(json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n")
                count += 1
                stamp = row.get("created_at")
                if stamp and (newest is None or _instant(stamp) > _instant(newest)):
                    newest = stamp
    if count:
        os.replace(tmp, path)
    else:
        tmp.unlink()
    return count, newest


def read_rows(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def load_manifest(root=ROOT):
    try:
        data = json.loads((Path(root) / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": VERSION, "tables": {}}
    return data if data.get("version") == VERSION else {"version": VERSION, "tables": {}}


def _save_manifest(root, manifest):
    path = Path(root) / "manifest.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def backup(store, root=ROOT, now=None):
    """-> {table: {"new": rows added this run, "rows": rows in the backup}}."""
    now = now or datetime.now(timezone.utc)
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest(root)
    summary, prune = {}, []
    for name, spec in tables().items():
        entry = manifest["tables"].get(name)
        if spec.rule == "append_only" and "created_at" in spec.columns:
            entry = entry if entry and entry.get("kind") == "incremental" else {"kind": "incremental", "parts": [], "rows": 0}
            since = entry.get("synced_until")
            newer = ("created_at", (_instant(since) - OVERLAP).isoformat()) if since else None
            seen = set()
            # rows in the overlap window can sit in ANY part written since the window began (AUDIT-3 F29),
            # not only the newest two: read every such part (at least the last two)
            window = (_instant(since) - OVERLAP) if since else None
            recent = [p for i, p in enumerate(entry["parts"])
                      if i >= len(entry["parts"]) - 2 or (window and _instant(p["at"]) >= window)]
            for part in recent:
                seen.update(_key(spec, r) for r in read_rows(root / part["file"]))
            fresh = ([r for r in rows if _key(spec, r) not in seen]
                     for rows in store.pages(name, order_by=spec.primary_key[0], page=PAGE, newer_than=newer))
            file = f"{name}/part-{_stamp(now)}.jsonl.gz"
            count, newest = _write_rows(root / file, fresh)
            if count:
                entry["parts"].append({"file": file, "rows": count, "at": now.isoformat()})
                entry["rows"] += count
                entry["synced_until"] = newest if not since or _instant(newest) > _instant(since) else since
        else:
            order = spec.primary_key[0]
            file = f"{name}/full-{_stamp(now)}.jsonl.gz"
            count, _ = _write_rows(root / file, store.pages(name, order_by=order, page=PAGE))
            old = (entry or {}).get("snapshots", [])
            snaps = old + [{"file": file, "rows": count, "at": now.isoformat()}] if count else old
            prune.extend(gone["file"] for gone in snaps[:-KEEP_SNAPSHOTS])   # deleted only AFTER the new manifest
            snaps = snaps[-KEEP_SNAPSHOTS:]
            entry = {"kind": "snapshot", "snapshots": snaps, "rows": snaps[-1]["rows"] if snaps else 0}
            count = entry["rows"]
        manifest["tables"][name] = entry
        summary[name] = {"new": count, "rows": entry["rows"], "kind": entry["kind"]}
    manifest["last_backup"] = now.isoformat()
    _save_manifest(root, manifest)
    for file in prune:      # a crash before this line leaves extra old files, never a manifest naming deleted ones
        (root / file).unlink(missing_ok=True)
    # files of a backup that crashed before saving its manifest are not part of any backup: remove them
    kept = {f for e in manifest["tables"].values() for f in [p["file"] for p in e.get("parts", []) + e.get("snapshots", [])]}
    for path in root.glob("*/*.jsonl.gz"):
        if path.relative_to(root).as_posix() not in kept:
            path.unlink()
    return summary


def restore(target, root=ROOT):
    """Load the newest backup into `target` (an EMPTY store) through the normal store rules. -> {table: rows}."""
    root = Path(root)
    manifest = load_manifest(root)
    if not manifest["tables"]:
        raise StoreError(f"no backup in {root}")
    loaded = {}
    for name, spec in tables().items():            # schema order = parents before children
        entry = manifest["tables"].get(name)
        if not entry:
            continue
        files = ([p["file"] for p in entry["parts"]] if entry["kind"] == "incremental"
                 else [entry["snapshots"][-1]["file"]] if entry["snapshots"] else [])
        write = target.upsert if spec.rule == "mutable" else target.insert
        batch, count = [], 0
        for file in files:
            for row in read_rows(root / file):
                batch.append(row)
                if len(batch) == 500:
                    write(name, batch)
                    count, batch = count + len(batch), []
        if batch:
            write(name, batch)
            count += len(batch)
        loaded[name] = count
    return loaded


def drill(root=ROOT, path=None, keep=False):
    """Restore into a fresh local SQLite file and compare row counts with the manifest (file deleted after
    unless keep=True: it is as big as the brain and the PC folder syncs to OneDrive).
    -> {"ok": bool, "tables": {name: (expected, restored)}, "last_backup": iso, "path": str}."""
    from ..store.local import LocalStore
    root = Path(root)
    path = Path(path or root.parent / "restore-drill.sqlite")
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    target = LocalStore(str(path))
    try:
        target.db.execute("BEGIN")                  # one transaction: much faster than a commit per row
        restore(target, root)
        target.db.execute("COMMIT")
        manifest = load_manifest(root)
        counts = {}
        for name, entry in manifest["tables"].items():
            got = target.db.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            counts[name] = (entry["rows"], got)
    finally:
        target.close()
        if not keep:
            for suffix in ("", "-wal", "-shm"):
                Path(str(path) + suffix).unlink(missing_ok=True)
    # leagues: the local brain seeds its own league rows, so it may hold more than the backup
    ok = all(got == want or (name == "leagues" and got >= want) for name, (want, got) in counts.items())
    return {"ok": ok, "tables": counts, "last_backup": manifest.get("last_backup"), "path": str(path)}


def describe(summary):
    evidence = {k: v for k, v in summary.items() if v.get("kind") == "incremental"}
    new = sum(v["new"] for v in evidence.values())
    total = sum(v["rows"] for v in summary.values())
    top = sorted(((k, v["new"]) for k, v in evidence.items() if v["new"]), key=lambda kv: -kv[1])[:5]
    copied = sum(v["rows"] for k, v in summary.items() if k not in evidence)
    return (f"backup: {total:,} rows in {len(summary)} tables; new evidence rows {new:,} "
            f"({', '.join(f'{k} {n:,}' for k, n in top) or 'nothing new'}); full copy of {copied:,} reference rows")


def describe_drill(result):
    bad = [f"{k} {want}->{got}" for k, (want, got) in result["tables"].items() if got != want and k != "leagues"]
    head = "restore drill OK" if result["ok"] else "restore drill FAILED"
    rows = sum(got for _, got in result["tables"].values())
    return (f"{head}: {rows:,} rows restored into a fresh local brain from the backup of {result['last_backup']}"
            + (f"; mismatches: {', '.join(bad)}" if bad else ""))
