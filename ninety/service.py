"""One publication path for single-game and slate analysis."""
from dataclasses import asdict
from datetime import datetime, timezone
import math
from .contracts import Event, Fact, Market, Workload, require, closed, digest, utc, number, integer, identity
from .distributions import Scores, Probability, strikeout_pmf, count_probability
from .policy import data_issues, price, decide
from .ledger import LeaseLost

REVIEW_VERSION = "deterministic-review-v1"


def prepare(packet):
    closed(packet, ("event", "cutoff", "completed_at", "facts", "required_fields", "artifact",
                    "scores", "workload", "strikeout_rate", "markets", "quotes"))
    event = Event.parse(packet["event"])
    cutoff, completed = utc(packet["cutoff"]), utc(packet["completed_at"])
    require(completed >= cutoff, "completion precedes cutoff")
    require(isinstance(packet["facts"], list), "facts must be a list")
    require(isinstance(packet["markets"], list), "markets must be a list")
    require(isinstance(packet["quotes"], dict), "quotes must be an object")
    for quote in packet["quotes"].values():
        require(isinstance(quote, dict) and quote, "quote must be a nonempty object")
    facts = [Fact.parse(f) for f in packet["facts"]]
    closed(packet["artifact"], ("numerical_id", "feature_id", "calibration_id", "policy_id", "kind"))
    # Only frozen acceptance fixtures are supported until fitted artifacts earn integration.
    require(packet["artifact"]["kind"] == "synthetic_fixture", "fitted artifact serving not implemented")
    require(all(isinstance(v, str) and v for v in packet["artifact"].values()), "artifact IDs required")
    require(isinstance(packet["required_fields"], list) and packet["required_fields"], "required fields required")
    for field in packet["required_fields"]:
        identity(field)
    require(len(set(packet["required_fields"])) == len(packet["required_fields"]), "duplicate required field")
    issues = data_issues(facts, packet["cutoff"], packet["required_fields"])
    if cutoff >= utc(event.scheduled_at):
        temporal_class = "live_or_retrospective"
    elif completed >= utc(event.scheduled_at):
        temporal_class = "completed_after_scheduled_start"
    else:
        temporal_class = "pregame"
    distribution = Scores.parse(event.league, packet["scores"])
    workload = Workload.parse(packet["workload"]) if packet["workload"] is not None else None
    markets = [Market.parse(m, event) for m in packet["markets"]]
    require(len({m.market_id for m in markets}) == len(markets), "duplicate market ID")
    require(set(packet["quotes"]) <= {m.market_id for m in markets}, "unmatched quote")
    snapshot = {"event": event.payload(), "cutoff": packet["cutoff"], "facts": packet["facts"],
                "required_fields": packet["required_fields"], "workload": packet["workload"],
                "feature_id": packet["artifact"]["feature_id"]}
    forecast = {"event_id": event.event_id, "snapshot_id": "snapshot:"+digest(snapshot),
                "cutoff": packet["cutoff"], "completed_at": packet["completed_at"],
                "temporal_class": temporal_class, "artifact": packet["artifact"],
                "score_mass": packet["scores"], "score_summary": distribution.summary(),
                "data_issues": issues, "workload": packet["workload"],
                "strikeout_rate": packet["strikeout_rate"], "opinions": []}
    for market in markets:
        if market.family == "moneyline":
            p = distribution.home()
            if market.selection == event.away_id:
                p = Probability(p.loss, p.win, p.push)
        elif market.family == "total":
            p = distribution.total(market.line, market.selection)
        elif market.family == "pitcher_ks":
            require(workload is not None and market.player_id == workload.player_id, "missing exact pitcher workload")
            p = count_probability(strikeout_pmf(workload, packet["strikeout_rate"]), market.line, market.selection)
        else:
            # Don't use a K or game-run distribution as an unrelated player-prop distribution.
            raise ValueError("market model not implemented: " + market.family)
        forecast["opinions"].append({"market": asdict(market), "probability": p.payload(),
                                     "workload_ref": workload.workload_id if workload else None})
    forecast_id = "forecast:" + digest(forecast)
    decisions = []
    for opinion in forecast["opinions"]:
        market = opinion["market"]
        quote = packet["quotes"].get(market["market_id"])
        valuation = price(Probability(**opinion["probability"]), quote, digest(market), packet["completed_at"]) if quote else None
        decisions.append({"forecast_id": forecast_id, "market_id": market["market_id"],
                          "policy_id": packet["artifact"]["policy_id"], "quote": quote,
                          "valuation": valuation,
                          "decision": decide(issues, valuation, temporal_class, packet["artifact"]["kind"])})
    return event, snapshot, forecast_id, forecast, decisions


def publish(store, packet, in_transaction=False):
    event, snapshot, forecast_id, forecast, decisions = prepare(packet)

    def commit():
        event_revision_id = "event:" + digest(event.payload())
        store.put(event_revision_id, "event", event.payload())
        snapshot_id = forecast["snapshot_id"]
        store.put(snapshot_id, "snapshot", snapshot, (event_revision_id,))
        store.put(forecast_id, "forecast", forecast, (snapshot_id,))
        decision_ids = []
        for decision in decisions:
            decision_id = "decision:"+digest(decision)
            store.put(decision_id, "decision", decision, (forecast_id,))
            decision_ids.append(decision_id)
        receipt = {"forecast_id": forecast_id, "decision_ids": decision_ids,
                   "event_revision_id": event_revision_id,
                   "disclosure": "Synthetic acceptance fixture. Not a live prediction or betting recommendation."}
        receipt_id = "receipt:"+digest(receipt)
        store.put(receipt_id, "receipt", receipt, (forecast_id, *decision_ids))
        return {"receipt_id": receipt_id, **receipt}
    if in_transaction:
        return commit()
    with store.transaction():
        return commit()


def publish_board(store, packets):
    receipts = [publish(store, packet) for packet in packets]
    board = {"receipt_ids": [r["receipt_id"] for r in receipts],
             "ranking_policy": "fixture-input-order-not-best-bets", "qualified_bets": [],
             "coverage": {"published": len(receipts), "qualified": 0}}
    board_id = "board:"+digest(board)
    with store.transaction():
        store.put(board_id, "board", board, board["receipt_ids"])
    return {"board_id": board_id, **board}


def settle(store, receipt_id, result):
    receipt = store.get(receipt_id, "receipt")
    forecast = store.get(receipt["forecast_id"], "forecast")
    event = store.get(receipt["event_revision_id"], "event")
    closed(result, ("event_id", "revision_id", "source_id", "observed_at", "status", "home", "away", "player_counts"))
    require(result["event_id"] == event["event_id"], "wrong result event")
    identity(result["source_id"])
    identity(result["revision_id"])
    require(isinstance(result["player_counts"], dict), "player result map required")
    for player_id, counts in result["player_counts"].items():
        identity(player_id)
        require(isinstance(counts, dict), "player counts must be an object")
        for family, count in counts.items():
            identity(family)
            if count is not None:
                integer(count)
    require(result["status"] in {"final", "cancelled", "postponed", "unresolved"}, "unknown result status")
    utc(result["observed_at"])
    if result["status"] == "final":
        h, a = integer(result["home"]), integer(result["away"])
        require(h != a, "final two-way result cannot tie")
        require(utc(result["observed_at"]) >= utc(event["scheduled_at"]), "final predates game")
    else:
        require(result["home"] is None and result["away"] is None, "nonfinal score must be unknown")
    rows = []
    for opinion in forecast["opinions"]:
        market = opinion["market"]
        outcome = "unresolved"
        if result["status"] == "cancelled":
            outcome = "event_cancelled_rules_review_required"
        elif result["status"] == "final":
            if market["family"] == "moneyline":
                winner = event["home_id"] if h > a else event["away_id"]
                outcome = "win" if market["selection"] == winner else "loss"
            else:
                value = h+a if market["family"] == "total" else result["player_counts"].get(market["player_id"], {}).get(market["family"])
                if value is not None:
                    integer(value)
                    outcome = "push" if value == market["line"] else "win" if (
                        (value > market["line"]) == (market["selection"] == "over")) else "loss"
        rows.append({"market_id": market["market_id"], "sporting_outcome": outcome,
                     "venue_settlement": "not_recorded", "actual_wager_pnl": None})
    result_id = "result:"+digest(result)
    settlement = {"forecast_id": receipt["forecast_id"], "result_id": result_id,
                  "rows": rows, "cohort": forecast["temporal_class"],
                  "artifact_kind": forecast["artifact"]["kind"]}
    settlement_id = "settlement:"+digest(settlement)
    review = {"forecast_id": receipt["forecast_id"], "result_id": result_id,
              "reviewer_version": REVIEW_VERSION, "rows": [],
              "production_change_authorized": False,
              "limitations": ["Single outcomes do not establish causation or calibration.",
                              "Synthetic fixtures are excluded from performance claims."]}
    for opinion, row in zip(forecast["opinions"], rows):
        outcome = row["sporting_outcome"]
        if outcome in {"win", "loss", "push"}:
            p = opinion["probability"][outcome]
            review["rows"].append({"market_id": row["market_id"], "outcome": outcome,
                                   "probability_of_observed_category": p,
                                   "log_score": None if p == 0 else -math.log(p),
                                   "zero_probability_observation": p == 0,
                                   "category": "ordinary_variation_or_uncertain"})
    review_id = "review:"+digest(review)
    with store.transaction():
        # Reusing the same official revision with changed facts is an integrity error.
        revision_key = "result-source:"+digest([result["event_id"], result["source_id"], result["revision_id"]])
        store.put(revision_key, "result_source_revision", result)
        store.put(result_id, "result", result)
        store.put(settlement_id, "settlement", settlement, (receipt["forecast_id"], result_id))
        store.put(review_id, "review", review, (settlement_id,))
    return {"settlement_id": settlement_id, "review_id": review_id, **settlement}


def run_one(store):
    job = store.claim()
    if job is None:
        return {"status": "idle"}
    is_collection = isinstance(job["payload"], dict) and job["payload"].get("kind") == "collect"
    is_detail = isinstance(job["payload"], dict) and job["payload"].get("kind") == "game_detail"
    is_market = isinstance(job["payload"], dict) and job["payload"].get("kind") == "market_snapshot"
    try:
        require(isinstance(job["payload"], dict), "job packet must be an object")
        collection = None
        detail = None
        market = None
        if is_collection:
            from .collection import acquire, save
            closed(job["payload"], ("kind", "league", "date"))
            # Public I/O is bounded and outside the publication transaction.
            collection = acquire(store, job["payload"])
        if is_detail:
            from .details import acquire_details, save_details
            closed(job["payload"], ("kind", "collection_id", "event_id"))
            detail = acquire_details(store, {k: v for k, v in job["payload"].items() if k != "kind"})
        if is_market:
            from .markets import acquire_market, save_market
            closed(job["payload"], ("kind", "venue", "instrument"))
            market = acquire_market(store, {k: v for k, v in job["payload"].items() if k != "kind"})
        with store.active_lease(job["id"], job["token"]):
            if market is not None:
                result = save_market(store, market, in_transaction=True)
            elif detail is not None:
                result = save_details(store, detail, in_transaction=True)
            else:
                result = save(store, collection, in_transaction=True) if collection is not None else publish(store, job["payload"], in_transaction=True)
            store.finish(job["id"], job["token"], result)
    except LeaseLost:
        # The lease may have expired or been reclaimed during I/O. Never mutate
        # another worker's job and never retry the expired token to mark failure.
        return {"status": "lease_lost", "job_id": job["id"], "job": store.job(job["id"])}
    except (ValueError, KeyError, TypeError):
        # Errors returned/logged are codes, never raw provider messages or URLs.
        try:
            with store.active_lease(job["id"], job["token"]):
                store.finish(job["id"], job["token"], error_code="invalid_collection_contract" if is_collection or is_detail or is_market else "invalid_fixture_contract")
        except LeaseLost:
            return {"status": "lease_lost", "job_id": job["id"], "job": store.job(job["id"])}
    return store.job(job["id"])
