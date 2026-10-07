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
from .settings import Settings
from .collection import collect, slate, provider_status
from .providers import validate_query


def dispatch(store, command, payload):
    if command == "health":
        return {"brand": "NINETY", "stage": "data-collection-foundation",
                "live_data": Settings.load().network_enabled, "paid_ai_enabled": False,
                "production_models": [], "fixture_only": True,
                "forecast_fixture_only": True, "schedule_collection_available": True}
    if command == "providers":
        return provider_status()
    if command in {"collect", "slate"}:
        closed(payload, ("league", "date"), ("as_of",) if command == "slate" else ())
        query = validate_query(payload["league"], payload["date"])
        return collect(store, query) if command == "collect" else slate(store, query, payload.get("as_of"))
    if command == "enqueue-collection":
        closed(payload, ("idempotency_key", "league", "date"))
        require(isinstance(payload["idempotency_key"], str) and 1 <= len(payload["idempotency_key"]) <= 160,
                "idempotency key required")
        query = validate_query(payload["league"], payload["date"])
        return {"job_id": store.enqueue(payload["idempotency_key"], {"kind": "collect", **query})}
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
    parser.add_argument("command", choices=["health", "enqueue", "job", "worker-once", "receipts", "receipt", "demo", "fixture", "settle", "providers", "collect", "slate", "enqueue-collection"])
    parser.add_argument("--db", default=os.environ.get("NINETY_DB", "runtime/ninety.sqlite3"))
    parser.add_argument("--league", choices=["MLB", "NBA", "WNBA"])
    parser.add_argument("--date")
    parser.add_argument("--as-of")
    args = parser.parse_args()
    store = None
    try:
        if args.command in {"collect", "slate"} and (args.league or args.date):
            payload = {"league": args.league, "date": args.date}
            if args.as_of is not None:
                payload["as_of"] = args.as_of
        else:
            payload = json.load(sys.stdin) if args.command in {"enqueue", "job", "receipt", "settle", "collect", "slate", "enqueue-collection"} else {}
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
