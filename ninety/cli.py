"""JSON bridge shared by the Rust API, local research and fixture checks."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys
from .contracts import ContractError, require, closed
from .ledger import Ledger
from .service import publish, publish_board, settle, run_one
from .examples import fixture, final_result
from .settings import Settings
from .collection import collect, slate, provider_status
from .providers import validate_query, decode_json
from .details import collect_details, game_view, coverage
from .markets import validate_market, collect_market, market_view
from .history import backfill, build_dataset
from .benchmark import benchmark
from .player_evidence import backfill_details, build_player_evidence
from .player_features import build_player_features


MAX_INPUT_BYTES = 256*1024


def read_payload():
    data = sys.stdin.buffer.read(MAX_INPUT_BYTES+1)
    require(len(data) <= MAX_INPUT_BYTES, "request too large")
    return decode_json(data)


def dispatch(store, command, payload):
    if command == "health":
        return {"brand": "NINETY", "stage": "data-collection-foundation",
                "live_data": Settings.load().network_enabled, "paid_ai_enabled": False,
                "production_models": [], "fixture_only": True,
                "forecast_fixture_only": True, "schedule_collection_available": True,
                "game_details_available": True, "market_snapshots_available": True,
                "offline_benchmark_available": True,
                "historical_player_evidence_available": True,
                "cutoff_player_features_available": True,
                "exact_market_mapping_available": False}
    if command == "providers":
        return provider_status()
    if command == "history-backfill":
        return backfill(store, payload)
    if command == "history-dataset":
        return build_dataset(store, payload)
    if command == "history-details":
        return backfill_details(store, payload)
    if command == "player-evidence":
        return build_player_evidence(store, payload)
    if command == "player-features":
        return build_player_features(store, payload)
    if command == "benchmark":
        return benchmark(store, payload)
    if command == "research-record":
        closed(payload, ("record_id",))
        allowed = {"history": "history_manifest", "dataset": "research_dataset",
                   "experiment_plan": "experiment_plan", "experiment_report": "experiment_report",
                   "research_model": "research_model", "research_prediction": "research_prediction",
                   "research_review": "research_review", "detail-history": "detail_history_manifest",
                   "player-evidence": "player_evidence", "player-features": "player_features"}
        require(isinstance(payload["record_id"], str), "research ID required")
        prefix = payload["record_id"].split(":", 1)[0]
        require(prefix in allowed, "unsupported research record")
        return store.get(payload["record_id"], allowed[prefix])
    if command in {"collect-market", "market", "enqueue-market"}:
        closed(payload, ("venue", "instrument"), ("as_of",) if command == "market" else ("idempotency_key",) if command == "enqueue-market" else ())
        query = validate_market({"venue": payload["venue"], "instrument": payload["instrument"]})
        if command == "collect-market":
            return collect_market(store, query)
        if command == "market":
            return market_view(store, query, payload.get("as_of"))
        key = payload.get("idempotency_key")
        require(isinstance(key, str) and 1 <= len(key) <= 160, "idempotency key required")
        return {"job_id": store.enqueue(key, {"kind": "market_snapshot", **query})}
    if command in {"collect", "slate", "coverage"}:
        closed(payload, ("league", "date"), ("as_of",) if command != "collect" else ())
        query = validate_query(payload["league"], payload["date"])
        if command == "coverage":
            return coverage(store, query, payload.get("as_of"))
        return collect(store, query) if command == "collect" else slate(store, query, payload.get("as_of"))
    if command == "collect-game":
        return collect_details(store, payload)
    if command == "game":
        closed(payload, ("event_id",), ("as_of",))
        require(isinstance(payload["event_id"], str), "event ID required")
        return game_view(store, payload["event_id"], payload.get("as_of"))
    if command == "enqueue-game":
        closed(payload, ("idempotency_key", "collection_id", "event_id"))
        require(isinstance(payload["idempotency_key"], str) and 1 <= len(payload["idempotency_key"]) <= 160, "idempotency key required")
        parent = store.get(payload["collection_id"], "collection")
        require(sum(e["event_id"] == payload["event_id"] for e in parent["events"]) == 1, "event must belong to saved schedule")
        return {"job_id": store.enqueue(payload["idempotency_key"], {"kind": "game_detail", "collection_id": payload["collection_id"], "event_id": payload["event_id"]})}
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
    parser.add_argument("command", choices=["health", "enqueue", "job", "worker-once", "receipts", "receipt", "demo", "fixture", "settle", "providers", "collect", "slate", "enqueue-collection", "collect-game", "game", "enqueue-game", "coverage", "collect-market", "market", "enqueue-market", "history-backfill", "history-dataset", "history-details", "player-evidence", "player-features", "benchmark", "research-record"])
    parser.add_argument("--db", default=os.environ.get("NINETY_DB", "runtime/ninety.sqlite3"))
    parser.add_argument("--league", choices=["MLB", "NBA", "WNBA"])
    parser.add_argument("--date")
    parser.add_argument("--as-of")
    parser.add_argument("--collection-id")
    parser.add_argument("--event-id")
    parser.add_argument("--venue")
    parser.add_argument("--instrument")
    args = parser.parse_args()
    store = None
    try:
        if args.command in {"collect", "slate", "coverage"} and (args.league or args.date):
            payload = {"league": args.league, "date": args.date}
            if args.as_of is not None:
                payload["as_of"] = args.as_of
        elif args.command == "collect-game" and (args.collection_id or args.event_id):
            payload = {"collection_id": args.collection_id, "event_id": args.event_id}
        elif args.command == "game" and args.event_id:
            payload = {"event_id": args.event_id, "as_of": args.as_of}
        elif args.command in {"collect-market", "market"} and (args.venue or args.instrument):
            payload = {"venue": args.venue, "instrument": args.instrument}
            if args.command == "market" and args.as_of:
                payload["as_of"] = args.as_of
        else:
            payload = read_payload() if args.command in {"enqueue", "job", "receipt", "settle", "collect", "slate", "enqueue-collection", "collect-game", "game", "enqueue-game", "coverage", "collect-market", "market", "enqueue-market", "history-backfill", "history-dataset", "history-details", "player-evidence", "player-features", "benchmark", "research-record"} else {}
        store = Ledger(args.db)
        print(json.dumps(dispatch(store, args.command, payload), allow_nan=False))
    except (ValueError, KeyError, TypeError, UnicodeError, RecursionError, OverflowError):
        print(json.dumps({"error": "invalid_request", "detail": "Contract rejected; inspect local tests/contracts."}))
        return 2
    except (OSError, sqlite3.Error):
        print(json.dumps({"error": "storage_unavailable", "detail": "Local storage could not complete the operation."}))
        return 3
    finally:
        if store:
            store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
