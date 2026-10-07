"""JSON bridge shared by the Rust API, local research and fixture checks."""
import argparse
import json
import os
from pathlib import Path
import sys
from .contracts import ContractError, require, closed
from .ledger import Ledger
from .service import publish, publish_board, settle, run_one
from .examples import fixture, final_result


def dispatch(store, command, payload):
    if command == "health":
        return {"brand": "NINETY", "stage": "phase-0-1-foundation", "live_data": False,
                "paid_ai_enabled": False, "production_models": [], "fixture_only": True}
    if command == "enqueue":
        closed(payload, ("idempotency_key", "packet"))
        require(isinstance(payload["idempotency_key"], str) and 1 <= len(payload["idempotency_key"]) <= 160,
                "idempotency key required")
        return {"job_id": store.enqueue(payload["idempotency_key"], payload["packet"])}
    if command == "job":
        closed(payload, ("job_id",))
        return store.job(payload["job_id"])
    if command == "worker-once":
        return run_one(store)
    if command == "receipts":
        return store.list("receipt")
    if command == "receipt":
        closed(payload, ("receipt_id",))
        receipt = store.get(payload["receipt_id"], "receipt")
        return {"receipt": receipt, "forecast": store.get(receipt["forecast_id"], "forecast"),
                "decisions": [store.get(d, "decision") for d in receipt["decision_ids"]]}
    if command == "demo":
        receipts = []
        for league in ("MLB", "NBA", "WNBA"):
            packet = fixture(league)
            receipt = publish(store, packet)
            result = settle(store, receipt["receipt_id"], final_result(packet))
            receipts.append({**receipt, **result})
        return {"disclosure": "SYNTHETIC FIXTURES ONLY: no live games analyzed.", "receipts": receipts}
    if command == "fixture":
        return fixture()
    if command == "settle":
        closed(payload, ("receipt_id", "result"))
        return settle(store, payload["receipt_id"], payload["result"])
    raise ContractError("unknown command")


def main():
    parser = argparse.ArgumentParser(prog="ninety")
    parser.add_argument("command", choices=["health", "enqueue", "job", "worker-once", "receipts", "receipt", "demo", "fixture", "settle"])
    parser.add_argument("--db", default=os.environ.get("NINETY_DB", "runtime/ninety.sqlite3"))
    args = parser.parse_args()
    store = None
    try:
        payload = json.load(sys.stdin) if args.command in {"enqueue", "job", "receipt", "settle"} else {}
        store = Ledger(args.db)
        print(json.dumps(dispatch(store, args.command, payload), allow_nan=False))
    except (ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"error": "invalid_request", "detail": "Contract rejected; inspect local tests/contracts."}))
        return 2
    finally:
        if store:
            store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
