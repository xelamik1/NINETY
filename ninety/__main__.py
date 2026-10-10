"""`python -m ninety <command>` — new command entry point (expanded in roadmap P0.4).

Existing research commands remain under `python -m ninety.cli`.
"""
import sys
import uuid
from .settings import Settings
from .store import StoreError, open_store
from .store.base import utc_now


def store_check(settings):
    """Write one `runs` row, update it, read it back. Proves the brain is reachable."""
    store = open_store(settings)
    try:
        return _store_check(store)
    finally:
        store.close()


def _store_check(store):
    run_id = "store-check:" + uuid.uuid4().hex
    store.insert("runs", {"run_id": run_id, "command": "store-check", "started_at": utc_now()})
    store.update("runs", {"run_id": run_id}, {"status": "ok", "finished_at": utc_now()})
    row = store.get("runs", {"run_id": run_id})
    if not row or row["status"] != "ok":
        raise StoreError("store-check could not read back its own row")
    leagues = store.select("leagues", limit=50)
    return f"OK: {store.backend} store reachable; run {run_id} written; {len(leagues)} leagues present"


COMMANDS = {"store-check": store_check}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] not in COMMANDS:
        print("usage: python -m ninety <command>\ncommands: " + ", ".join(sorted(COMMANDS)))
        return 2
    try:
        print(COMMANDS[argv[0]](Settings.load()))
        return 0
    except (StoreError, ValueError) as exc:
        print("FAILED: " + str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
