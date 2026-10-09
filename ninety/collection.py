"""Immutable acquisition snapshots and conservative as-of slate views."""
from datetime import datetime, timezone
import json
from .contracts import require, digest, utc
from .providers import PROVIDERS, endpoint, normalize, fetch_json, validate_query, checked_response
from .settings import Settings


def now_utc():
    return datetime.now(timezone.utc).isoformat()


def reserve_request(store, provider, now, limit):
    # A bounded public request is charged before network I/O, even on timeout.
    # This is a request quota, not a paid-model spending implementation.
    day = utc(now).date().isoformat()
    with store.transaction():
        store.db.execute("CREATE TABLE IF NOT EXISTS provider_usage(provider TEXT, day TEXT, requests INTEGER NOT NULL, PRIMARY KEY(provider,day))")
        row = store.db.execute("SELECT requests FROM provider_usage WHERE provider=? AND day=?", (provider, day)).fetchone()
        if row and row["requests"] >= limit:
            return False
        store.db.execute("INSERT INTO provider_usage VALUES (?,?,1) ON CONFLICT(provider,day) DO UPDATE SET requests=requests+1", (provider, day))
    return True


def acquire(store, query, settings=None, transport=fetch_json, clock=now_utc):
    settings = settings or Settings.load()
    query = validate_query(query["league"], query["date"])
    provider, url = endpoint(query["league"], query["date"])
    started = utc(clock()).isoformat()
    result = {"provider": provider, "adapter": PROVIDERS[provider]["adapter"], "query": query,
              "requested_at": started, "observed_at": None, "published_at": None,
              "availability_basis": "first_local_observation", "commercial_rights": "unverified",
              "cohort": "provider_observation", "events": [], "rejected": [], "body": None,
              "forecast_ready": False}
    if not settings.network_enabled:
        response = {"status": "disabled", "error_code": "network_disabled", "body": None}
    elif not reserve_request(store, provider, started, settings.requests_per_provider_day):
        response = {"status": "rate_limited", "error_code": "local_request_budget_exhausted", "body": None}
    else:
        response = checked_response(transport(url, timeout=settings.timeout_seconds))
    result.update(response)
    result["observed_at"] = utc(clock()).isoformat()
    if utc(result["observed_at"]) < utc(started):
        result.update(status="schema_invalid", error_code="collection_clock_moved_backwards")
        return result
    if response["status"] == "ok":
        try:
            result.update(normalize(response["body"], query["league"], query["date"]))
            if result["status"] == "schema_invalid":
                result["error_code"] = "invalid_event_contracts"
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
            result.update(status="schema_invalid", error_code="invalid_provider_schema")
    return result


def save(store, result, in_transaction=False):
    record_id = "collection:" + digest(result)
    def commit():
        store.put(record_id, "collection", result)
        return {"collection_id": record_id, "provider": result["provider"], "query": result["query"],
                "status": result["status"], "error_code": result["error_code"],
                "observed_at": result["observed_at"], "event_count": len(result["events"]),
                "rejected_count": len(result["rejected"]), "forecast_ready": False}
    if in_transaction:
        return commit()
    with store.transaction():
        return commit()


def collect(store, query, settings=None, transport=fetch_json, clock=now_utc):
    return save(store, acquire(store, query, settings, transport, clock))


def slate(store, query, as_of=None, settings=None):
    settings = settings or Settings.load()
    query = validate_query(query["league"], query["date"])
    cutoff = utc(as_of or now_utc())
    # Filter in SQL instead of silently truncating the archive to the newest 500 rows.
    sql = ("SELECT id,payload FROM records WHERE kind='collection' "
                            "AND json_extract(payload,'$.query.league')=? AND json_extract(payload,'$.query.date')=? "
                            "AND json_extract(payload,'$.observed_at')<=? ")
    order = "ORDER BY json_extract(payload,'$.observed_at') DESC,rowid DESC LIMIT 1"
    params = (query["league"], query["date"], cutoff.isoformat())
    latest_row = store.db.execute(sql+order, params).fetchone()
    if latest_row is None:
        return {"query": query, "status": "not_collected", "events": [], "as_of": cutoff.isoformat(),
                "forecast_ready": False, "message": "No snapshot available at this cutoff."}
    latest = json.loads(latest_row["payload"])
    usable = store.db.execute(sql+"AND json_extract(payload,'$.status') IN ('ok','empty','partial') "+order,
                              params).fetchone()
    if usable is None:
        return {"query": query, "status": latest["status"], "error_code": latest["error_code"],
                "events": [], "collection_id": latest_row["id"], "as_of": cutoff.isoformat(), "forecast_ready": False}
    data = json.loads(usable["payload"])
    age = max(0, (cutoff-utc(data["observed_at"])).total_seconds())
    fallback = usable["id"] != latest_row["id"]
    stale = fallback or age > settings.slate_ttl_seconds
    events = data["events"]
    if stale:
        events = [{**event, "last_known_status": event["status"], "status": "unknown"} for event in events]
    return {"query": query, "status": "stale" if stale else data["status"], "events": events,
            "as_of": cutoff.isoformat(), "observed_at": data["observed_at"], "published_at": None,
            "age_seconds": age, "using_last_good": fallback,
            "latest_attempt_status": latest["status"], "latest_error_code": latest["error_code"],
            "collection_id": usable["id"], "latest_attempt_id": latest_row["id"],
            "rejected_count": len(data["rejected"]), "commercial_rights": data["commercial_rights"],
            "forecast_ready": False, "missing_capabilities": ["fitted_model", "exact_market_prices"]}


def provider_status(settings=None):
    settings = settings or Settings.load()
    return {"settings": settings.public(), "providers": PROVIDERS,
            "market_adapters": {"kalshi": "read_only_snapshots_unmatched", "polymarket_us": "read_only_snapshots_unmatched",
                                "bet365": "coverage_unverified"},
            "ai_execution": "disabled_pending_evaluation_and_spend_guard"}
