"""Resumable public history and frozen, explicitly retrospective feature datasets.

Final-revision results collected today cannot prove historical availability. These
datasets are never admitted to the prospective forecast/performance ledger.
"""
from collections import defaultdict
from datetime import date, timedelta
import json
from .collection import collect, now_utc
from .contracts import closed, digest, integer, require, utc
from .providers import fetch_json, validate_query
from .settings import Settings

VERSION = "lagged-results-v1"
FEATURES = ["margin_difference", "scoring_sum", "conceding_sum", "included_history_gap_difference"]


def validate_range(payload):
    closed(payload, ("league", "start", "end"), ("max_requests",))
    validate_query(payload["league"], payload["start"])
    validate_query(payload["league"], payload["end"])
    start, end = date.fromisoformat(payload["start"]), date.fromisoformat(payload["end"])
    require(0 <= (end-start).days < 366, "history range must contain 1-366 days")
    limit = integer(payload.get("max_requests", 90), 1)
    require(limit <= 90, "at most 90 requests per history invocation")
    return {"league": payload["league"], "start": start.isoformat(), "end": end.isoformat(), "max_requests": limit}


def _snapshots(store, league, start, end, cutoff):
    rows = store.db.execute("SELECT rowid AS insertion_order,id,payload FROM records WHERE kind='collection' "
                            "AND json_extract(payload,'$.query.league')=? "
                            "AND json_extract(payload,'$.query.date') BETWEEN ? AND ? "
                            "AND json_extract(payload,'$.observed_at')<=? ORDER BY rowid",
                            (league, start, end, cutoff)).fetchall()
    latest = {}
    for row in rows:
        record = json.loads(row["payload"])
        key = record["query"]["date"]
        # Equal observation clocks are possible for concurrent/low-resolution
        # acquisitions. A content hash is not an acquisition-order clock.
        if key not in latest or (utc(record["observed_at"]), row["insertion_order"]) > (utc(latest[key]["record"]["observed_at"]), latest[key]["insertion_order"]):
            latest[key] = {"id": row["id"], "record": record, "insertion_order": row["insertion_order"]}
    return latest


def reusable_historical_snapshot(record, day):
    """Cache finalized retrospective acquisitions, not game-day previews.

    A successful empty response fetched before/during the query day does not
    establish that the completed date was empty. Even a later successful slate
    can still contain a live, delayed or otherwise unresolved event. Such
    observations stay immutable but must not prevent a fresh final-result read.
    These UTC acquisition checks do not equate an event's UTC start date with
    its provider's schedule date, or claim a historical publication timestamp.
    """
    if record.get("status") not in {"ok", "empty"}:
        return False
    requested, observed = utc(record["requested_at"]), utc(record["observed_at"])
    if observed < requested or requested.date() <= date.fromisoformat(day):
        return False
    events = record["events"]
    return all(event["status"] in {"final", "cancelled", "postponed"}
               and (event["status"] != "final" or utc(event["scheduled_at"]) <= observed)
               for event in events)


def _days(start, end):
    start, end = date.fromisoformat(start), date.fromisoformat(end)
    return [(start+timedelta(days=n)).isoformat() for n in range((end-start).days+1)]


def backfill(store, payload, settings=None, transport=fetch_json, clock=now_utc, progress=None):
    query = validate_range(payload)
    settings = settings or Settings.load()
    cutoff = utc(clock()).isoformat()
    require(date.fromisoformat(query["end"]) < utc(cutoff).date(), "historical range must end before collection day")
    cached = _snapshots(store, query["league"], query["start"], query["end"], cutoff)
    attempts, entries = 0, []
    halted = False
    for day in _days(query["start"], query["end"]):
        row = cached.get(day)
        if row and reusable_historical_snapshot(row["record"], day):
            entry = {"date": day, "collection_id": row["id"], "status": row["record"]["status"], "cached": True}
        elif halted or attempts >= query["max_requests"]:
            entry = {"date": day, "collection_id": None, "status": "not_collected", "cached": False}
        else:
            summary = collect(store, {"league": query["league"], "date": day}, settings, transport, clock)
            attempts += 1
            entry = {"date": day, "collection_id": summary["collection_id"], "status": summary["status"], "cached": False}
            # Do not issue the rest of a batch after disabled access/throttling.
            halted = summary["status"] in {"disabled", "rate_limited"}
        entries.append(entry)
        if progress:
            progress(entry)
    manifest = {"version": "history-acquisition-v1", "query": query, "observed_at": utc(clock()).isoformat(),
                "entries": entries, "requests_attempted": attempts,
                "status": "complete" if all(e["status"] in {"ok", "empty"} for e in entries) else "incomplete",
                "cohort": "retrospective_current_revision", "commercial_rights": "unverified"}
    record_id = "history:"+digest(manifest)
    with store.transaction():
        store.put(record_id, "history_manifest", manifest, [e["collection_id"] for e in entries if e["collection_id"]])
    return {"history_id": record_id, **manifest}


def _flags(snapshot, event):
    """Reject known resumed/neutral games without pretending absence proves none."""
    body = snapshot.get("body") or {}
    if event["league"] == "MLB":
        rows = [g for d in body.get("dates", []) for g in d.get("games", [])]
        raw = next((g for g in rows if str(g.get("gamePk")) == event["provider_event_id"]), {})
        resumed = any(raw.get(k) for k in ("resumeDate", "resumeGameDate", "resumedFrom", "resumedFromDate", "rescheduledFrom", "rescheduledFromDate"))
        neutral = raw.get("neutralSite") is True
    else:
        raw = next((g for g in body.get("events", []) if str(g.get("id")) == event["provider_event_id"]), {})
        games = raw.get("competitions", [])
        neutral = any(g.get("neutralSite") is True for g in games)
        resumed = any(g.get("resumedFrom") or g.get("resumeDate") for g in games)
    return resumed, neutral


def build_dataset(store, payload):
    closed(payload, ("history_id",), ("min_team_games", "embargo_days"))
    history = store.get(payload["history_id"], "history_manifest")
    require(history["status"] == "complete", "complete date coverage required before dataset freeze")
    min_games = integer(payload.get("min_team_games", 5), 1)
    embargo = integer(payload.get("embargo_days", 2), 1)
    require(min_games <= 30 and embargo <= 14, "unsupported history feature bounds")
    universe, rejected, candidates = [], [], defaultdict(list)
    for entry in history["entries"]:
        source = store.get(entry["collection_id"], "collection")
        require(source["status"] in {"ok", "empty"} and source["query"] == {"league": history["query"]["league"], "date": entry["date"]}, "history source mismatch")
        for event in source["events"]:
            resumed, neutral = _flags(source, event)
            candidates[event["event_id"]].append({"event": event, "source_id": entry["collection_id"], "resumed": resumed, "neutral": neutral})
    games = []
    for event_id, versions in sorted(candidates.items()):
        universe.append(event_id)
        signatures = {digest({k: v["event"][k] for k in ("event_id", "league", "season", "phase", "scheduled_at", "home", "away", "status", "game_number")}) for v in versions}
        e = versions[0]["event"]
        reason = ("conflicting_event_revisions" if len(signatures) != 1 else
                  "not_regular_season" if e["phase"] != "regular" else
                  "not_final" if e["status"] != "final" else
                  "resumed_or_rescheduled_game" if any(v["resumed"] for v in versions) else
                  "neutral_site" if any(v["neutral"] for v in versions) else
                  "missing_season_or_game_number" if not e["season"] or not e["game_number"] else
                  "missing_final_score" if any(e[s]["score"] is None for s in ("home", "away")) else
                  "invalid_final_score" if e["home"]["score"] == e["away"]["score"] or max(e[s]["score"] for s in ("home", "away")) > (100 if e["league"] == "MLB" else 300) else None)
        if reason:
            rejected.append({"event_id": event_id, "reason": reason})
        else:
            games.append({"event": e, "source_ids": sorted({v["source_id"] for v in versions})})
    games.sort(key=lambda g: (g["event"]["scheduled_at"], g["event"]["event_id"]))
    seasons = {g["event"]["season"] for g in games}
    require(len(seasons) == 1, "benchmark dataset must contain exactly one season")
    rows = []
    for game in games:
        e = game["event"]
        # Calendar-day embargo freezes all games on a date together, including DHs.
        # It is a chronological proxy, NOT proof of original result publication.
        boundary = utc(e["scheduled_at"]).date()-timedelta(days=embargo)
        prior = [g for g in games if utc(g["event"]["scheduled_at"]).date() < boundary]
        sides = {}
        lineage = []
        for side in ("home", "away"):
            team = e[side]["id"]
            appearances = []
            for previous in prior:
                p = previous["event"]
                own = "home" if p["home"]["id"] == team else "away" if p["away"]["id"] == team else None
                if own:
                    opp = "away" if own == "home" else "home"
                    appearances.append((p[own]["score"], p[opp]["score"], p["scheduled_at"]))
                    lineage.append({"event_id": p["event_id"], "scheduled_at": p["scheduled_at"], "source_ids": previous["source_ids"]})
            if len(appearances) < min_games:
                break
            n = len(appearances)
            sides[side] = {"n": n, "scoring": sum(r[0] for r in appearances)/n,
                           "conceding": sum(r[1] for r in appearances)/n,
                           "rest": min(14, (utc(e["scheduled_at"]).date()-utc(appearances[-1][2]).date()).days)}
        if len(sides) != 2:
            rejected.append({"event_id": e["event_id"], "reason": "insufficient_prior_team_games"})
            continue
        h, a = sides["home"], sides["away"]
        x = [(h["scoring"]-h["conceding"])-(a["scoring"]-a["conceding"]),
             h["scoring"]+a["scoring"], h["conceding"]+a["conceding"], h["rest"]-a["rest"]]
        rows.append({"event_id": e["event_id"], "scheduled_at": e["scheduled_at"],
                     "home_id": e["home"]["id"], "away_id": e["away"]["id"],
                     "home_name": e["home"]["name"], "away_name": e["away"]["name"],
                     "features": x, "prior_team_counts": {s: sides[s]["n"] for s in sides},
                     "feature_lineage": sorted({v["event_id"]: v for v in lineage}.values(), key=lambda v: v["event_id"]),
                     "label": {"home_win": int(e["home"]["score"] > e["away"]["score"]),
                               "home_score": e["home"]["score"], "away_score": e["away"]["score"]},
                     "label_source_ids": game["source_ids"]})
    dataset = {"version": VERSION, "history_id": payload["history_id"], "league": history["query"]["league"],
               "season": next(iter(seasons)), "phase": "regular", "cohort": "retrospective_exploratory",
               "feature_names": FEATURES, "min_team_games": min_games, "embargo_days": embargo,
               "universe": universe, "rejected": rejected, "rows": rows, "row_hash": digest(rows),
               "production_eligible": False,
               "limitations": ["Final revisions fetched later; historical publication/completion times unknown.",
                               "Calendar embargo excludes own/same-day/recent results, not all possible late corrections.",
                               "No historical injuries, rosters, confirmed lineups, pitcher roles, possessions or prices.",
                               "Gap feature is days since last INCLUDED result, not actual rest; recent games are embargoed.",
                               "Prior-score baseline only; not a player model or commercial-rights approval."]}
    record_id = "dataset:"+digest(dataset)
    with store.transaction():
        store.put(record_id, "research_dataset", dataset, [payload["history_id"]])
    return {"dataset_id": record_id, "league": dataset["league"], "eligible": len(rows), "universe": len(universe),
            "rejected": len(rejected), "cohort": dataset["cohort"], "production_eligible": False}
