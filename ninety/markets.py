"""Read-only venue snapshots. Unmatched books must never become bet recommendations."""
from decimal import Decimal, InvalidOperation
import json
import re
from .contracts import require, closed, digest, utc
from .collection import now_utc, reserve_request
from .providers import fetch_json, checked_response
from .settings import Settings


def validate_market(query):
    closed(query, ("venue", "instrument"))
    require(query["venue"] in {"kalshi", "polymarket_us"}, "unsupported venue")
    require(isinstance(query["instrument"], str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", query["instrument"]) is not None, "invalid instrument")
    return query


def endpoints(query):
    validate_market(query)
    instrument = query["instrument"]
    if query["venue"] == "kalshi":
        base = "https://external-api.kalshi.com/trade-api/v2/markets/"+instrument
        return {"metadata": base, "book": base+"/orderbook?depth=100"}
    return {"metadata": "https://gateway.polymarket.us/v1/market/slug/"+instrument,
            "book": "https://gateway.polymarket.us/v1/markets/"+instrument+"/book"}


def number(value, price=False):
    require(type(value) in (str, int, float), "invalid numeric type")
    require(len(str(value)) <= 64, "numeric value too long")
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("invalid decimal") from None
    require(result.is_finite() and (0 <= result <= 1 if price else 0 < result <= Decimal("1e12")), "invalid book number")
    return result


def levels(rows, *, inverse=False, descending=False):
    require(isinstance(rows, list) and len(rows) <= 10000, "invalid book levels")
    parsed = {}
    for row in rows:
        require(isinstance(row, list) and len(row) == 2, "invalid level")
        price, quantity = number(row[0], price=True), number(row[1])
        if inverse:
            price = 1-price
        require(price not in parsed, "duplicate book level")
        parsed[price] = quantity
    return [{"price_dollars": str(p), "contracts": str(parsed[p])} for p in sorted(parsed, reverse=descending)]


def normalize_market(query, metadata, book):
    validate_market(query)
    venue, instrument = query["venue"], query["instrument"]
    market = metadata["market"]
    if venue == "kalshi":
        require(market["ticker"] == instrument, "wrong market ticker")
        raw = book["orderbook_fp"]
        yes_bids = levels(raw["yes_dollars"], descending=True)
        no_bids = levels(raw["no_dollars"], descending=True)
        prices = {"yes_bids": yes_bids, "no_bids": no_bids,
                  "yes_asks": levels(raw["no_dollars"], inverse=True),
                  "no_asks": levels(raw["yes_dollars"], inverse=True)}
        # Metadata values may arrive at another time; do not blend them into depth.
        identity = {"venue_event_id": market.get("event_ticker"), "yes_label": market.get("yes_sub_title"),
                    "no_label": market.get("no_sub_title"), "occurrence_at": market.get("occurrence_datetime"),
                    "rules_primary": market.get("rules_primary"), "rules_secondary": market.get("rules_secondary"),
                    "strike_type": market.get("strike_type"), "floor_strike": market.get("floor_strike"),
                    "cap_strike": market.get("cap_strike"), "market_type": market.get("market_type")}
        state = market.get("status")
        source_at = None  # No timestamp fabricated from last trade, closing or creation time.
    else:
        require(market["slug"] == instrument, "wrong US market slug")
        raw = book["marketData"]
        require(raw["marketSlug"] == instrument, "wrong US book slug")
        def us_rows(rows):
            require(isinstance(rows, list), "invalid US levels")
            result = []
            for row in rows:
                require(row["px"]["currency"] == "USD", "unsupported currency")
                result.append([row["px"]["value"], row["qty"]])
            return result
        bids, offers = us_rows(raw["bids"]), us_rows(raw["offers"])
        prices = {"long_bids": levels(bids, descending=True), "long_asks": levels(offers),
                  "short_asks": levels(bids, inverse=True), "short_bids": levels(offers, inverse=True, descending=True)}
        identity = {"venue_market_id": market.get("id"), "market_sides": market.get("marketSides"),
                    "occurrence_at": market.get("gameStartTime"), "market_type": market.get("sportsMarketTypeV2"),
                    "line": market.get("line"), "description": market.get("description"),
                    "active": market.get("active"), "closed": market.get("closed")}
        state = raw.get("state")
        source_at = utc(raw["transactTime"]).isoformat() if raw.get("transactTime") else None
    crossed = False
    for bid, ask in (("yes_bids", "yes_asks"), ("no_bids", "no_asks"), ("long_bids", "long_asks")):
        if prices.get(bid) and prices.get(ask):
            crossed |= Decimal(prices[bid][0]["price_dollars"]) > Decimal(prices[ask][0]["price_dollars"])
    return {"identity": identity, "state": state, "source_quote_at": source_at, "levels": prices,
            "book_consistent": not crossed, "matched_event_id": None, "fees": None,
            "executable": False, "recommendation_ready": False,
            "blockers": ["event_and_outcome_crosswalk_unverified", "settlement_rules_unverified", "fees_unverified",
                         "stake_specific_depth_not_evaluated"] + (["crossed_book"] if crossed else [])
                        + (["source_quote_time_unknown"] if source_at is None else [])}


def acquire_market(store, query, settings=None, transport=fetch_json, clock=now_utc):
    settings = settings or Settings.load()
    validate_market(query)
    result = {"query": query, "adapter": "venue-read-only-v1", "requested_at": utc(clock()).isoformat(),
              "observed_at": None, "responses": {}, "normalized": None, "status": "unavailable",
              "error_code": None, "commercial_rights": "unverified", "recommendation_ready": False}
    previous = utc(result["requested_at"])
    clock_invalid = False
    for kind, url in endpoints(query).items():
        started = utc(clock())
        if started < previous:
            clock_invalid = True
            response = {"status": "schema_invalid", "error_code": "collection_clock_moved_backwards", "body": None}
        elif not settings.network_enabled:
            response = {"status": "disabled", "error_code": "network_disabled", "body": None}
        elif not reserve_request(store, query["venue"], started.isoformat(), settings.requests_per_provider_day):
            response = {"status": "rate_limited", "error_code": "local_request_budget_exhausted", "body": None}
        else:
            response = checked_response(transport(url, timeout=settings.timeout_seconds))
        observed = utc(clock())
        result["responses"][kind] = {**response, "requested_at": started.isoformat(), "observed_at": observed.isoformat()}
        if observed < started:
            clock_invalid = True
        previous = observed
        if clock_invalid:
            result.update(status="schema_invalid", error_code="collection_clock_moved_backwards")
            break
        if response["status"] != "ok":
            result.update(status=response["status"], error_code=response["error_code"])
            break
    result["observed_at"] = utc(clock()).isoformat()
    if utc(result["observed_at"]) < max(previous, utc(result["requested_at"])):
        clock_invalid = True
    if clock_invalid:
        result.update(status="schema_invalid", error_code="collection_clock_moved_backwards")
    elif len(result["responses"]) == 2 and all(r["status"] == "ok" for r in result["responses"].values()):
        try:
            result["normalized"] = normalize_market(query, result["responses"]["metadata"]["body"], result["responses"]["book"]["body"])
            source_at = result["normalized"]["source_quote_at"]
            require(source_at is None or utc(source_at) <= utc(result["responses"]["book"]["observed_at"]), "future source quote")
            result["status"] = "ok"
            if source_at is not None and (utc(result["observed_at"])-utc(source_at)).total_seconds() > settings.slate_ttl_seconds:
                result["status"] = "stale"
                result["normalized"]["blockers"].append("stale_source_quote")
        except (ValueError, TypeError, KeyError, AttributeError, InvalidOperation, OverflowError, RecursionError):
            result.update(status="schema_invalid", error_code="invalid_market_contract", normalized=None)
    return result


def save_market(store, result, in_transaction=False):
    record_id = "market-snapshot:"+digest(result)
    def commit():
        store.put(record_id, "market_snapshot", result)
        return {"snapshot_id": record_id, "query": result["query"], "status": result["status"],
                "error_code": result["error_code"], "observed_at": result["observed_at"], "recommendation_ready": False}
    if in_transaction:
        return commit()
    with store.transaction():
        return commit()


def collect_market(store, query, settings=None, transport=fetch_json, clock=now_utc):
    return save_market(store, acquire_market(store, query, settings, transport, clock))


def market_view(store, query, as_of=None, settings=None):
    validate_market(query)
    settings = settings or Settings.load()
    cutoff = utc(as_of or now_utc())
    row = store.db.execute("SELECT id,payload FROM records WHERE kind='market_snapshot' "
                           "AND json_extract(payload,'$.query.venue')=? AND json_extract(payload,'$.query.instrument')=? "
                           "AND json_extract(payload,'$.observed_at')<=? ORDER BY json_extract(payload,'$.observed_at') DESC,rowid DESC LIMIT 1",
                           (query["venue"], query["instrument"], cutoff.isoformat())).fetchone()
    if row is None:
        return {"query": query, "status": "not_collected", "recommendation_ready": False}
    record = json.loads(row["payload"])
    age = max(0, (cutoff-utc(record["observed_at"])).total_seconds())
    source_at = (record["normalized"] or {}).get("source_quote_at")
    source_age = (cutoff-utc(source_at)).total_seconds() if source_at else None
    normalized = record["normalized"]
    status, error_code = record["status"], record["error_code"]
    if normalized is not None:
        book_at = (record.get("responses", {}).get("book") or {}).get("observed_at", record["observed_at"])
        if source_at and utc(source_at) > utc(book_at):
            status, error_code = "schema_invalid", "invalid_source_quote_clock"
            normalized["blockers"] = list(dict.fromkeys(normalized["blockers"]+["future_source_quote"]))
        elif status in {"ok", "stale"}:
            blockers = []
            if age > settings.slate_ttl_seconds:
                blockers.append("stale_local_observation")
            if source_age is not None and source_age > settings.slate_ttl_seconds:
                blockers.append("stale_source_quote")
            if blockers:
                status = "stale"
                normalized["blockers"] = list(dict.fromkeys(normalized["blockers"]+blockers))
    return {"query": query, "snapshot_id": row["id"], "observed_at": record["observed_at"], "age_seconds": age,
            "source_quote_age_seconds": source_age,
            "metadata_and_book_are_atomic": False,
            "status": status, "error_code": error_code, "normalized": normalized, "recommendation_ready": False}
