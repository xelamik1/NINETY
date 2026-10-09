"""Bounded historical boxscore evidence, separate from player projections.

This creates an explicit input corpus for later opportunity/rate experiments.
Actual lineups/roles in these final feeds must not be presented as past forecasts.
"""
from collections import Counter, defaultdict
from datetime import date
import json
from .collection import now_utc
from .contracts import closed, digest, integer, require, utc
from .details import collect_details
from .history import _flags
from .providers import fetch_json


def _latest_detail(store, collection_id, event_id, cutoff):
    row = store.db.execute("SELECT id,payload FROM records WHERE kind='game_detail' "
                           "AND json_extract(payload,'$.query.collection_id')=? "
                           "AND json_extract(payload,'$.event_id')=? "
                           "AND json_extract(payload,'$.observed_at')<=? "
                           "ORDER BY json_extract(payload,'$.observed_at') DESC,rowid DESC LIMIT 1",
                           (collection_id, event_id, cutoff)).fetchone()
    return {"id": row["id"], "record": json.loads(row["payload"])} if row else None


def backfill_details(store, payload, settings=None, transport=fetch_json, clock=now_utc, progress=None):
    closed(payload, ("history_id",), ("start", "end", "max_games", "retry_partial"))
    history = store.get(payload["history_id"], "history_manifest")
    require(history["status"] == "complete", "complete schedule manifest required")
    start, end = payload.get("start", history["query"]["start"]), payload.get("end", history["query"]["end"])
    require(isinstance(start, str) and isinstance(end, str) and date.fromisoformat(start).isoformat() == start
            and date.fromisoformat(end).isoformat() == end and history["query"]["start"] <= start <= end <= history["query"]["end"], "detail range must be inside history range")
    limit = integer(payload.get("max_games", 20), 1)
    require(limit <= 50, "at most 50 detail attempts per invocation")
    retry = payload.get("retry_partial", False)
    require(type(retry) is bool, "retry_partial must be boolean")
    cutoff = utc(clock()).isoformat()
    require(utc(history["observed_at"]) <= utc(cutoff), "future history manifest")
    require(date.fromisoformat(end) < utc(cutoff).date(), "historical details must precede collection day")
    candidates = defaultdict(list)
    for entry in history["entries"]:
        if start <= entry["date"] <= end:
            source = store.get(entry["collection_id"], "collection")
            require(source["query"] == {"league": history["query"]["league"], "date": entry["date"]}
                    and utc(source["observed_at"]) <= utc(cutoff), "invalid/future schedule parent")
            for event in source["events"]:
                candidates[event["event_id"]].append((entry["collection_id"], event))
    attempts, halted, entries = 0, False, []
    for event_id, versions in sorted(candidates.items(), key=lambda item: (item[1][0][1]["scheduled_at"], item[0])):
        parent_id, event = versions[0]
        signatures = {digest({k: e[k] for k in ("scheduled_at", "home", "away", "status", "game_number", "season", "phase")}) for p, e in versions}
        base = {"event_id": event_id, "collection_id": parent_id, "detail_id": None, "cached": False}
        reason = "conflicting_schedule_revisions" if len(signatures) != 1 else "not_final_regular" if event["status"] != "final" or event["phase"] != "regular" else None
        if reason:
            entry = {**base, "status": "excluded", "reason": reason}
        else:
            cached = _latest_detail(store, parent_id, event_id, cutoff)
            usable = cached and cached["record"]["status"] in ({"ok"} if retry else {"ok", "partial"}) and (cached["record"].get("detail") or {}).get("event", {}).get("status") == "final"
            if usable:
                entry = {**base, "detail_id": cached["id"], "status": cached["record"]["status"], "cached": True}
            elif halted or attempts >= limit:
                entry = {**base, "status": "not_collected"}
            else:
                result = collect_details(store, {"collection_id": parent_id, "event_id": event_id}, settings, transport, clock)
                attempts += 1
                entry = {**base, "detail_id": result["detail_id"], "status": result["status"]}
                final = (store.get(result["detail_id"], "game_detail").get("detail") or {}).get("event", {}).get("status") == "final"
                if result["status"] in {"ok", "partial"} and not final:
                    entry.update(status="not_final_detail", reason="detail_does_not_confirm_final")
                halted = result["status"] in {"disabled", "rate_limited"}
        entries.append(entry)
        if progress:
            progress(entry)
    manifest = {"version": "historical-details-v1", "history_id": payload["history_id"], "league": history["query"]["league"],
                "start": start, "end": end, "observed_at": utc(clock()).isoformat(), "requests_attempted": attempts,
                "entries": entries, "counts": dict(Counter(e["status"] for e in entries)),
                "status": "complete" if all(e["status"] in {"ok", "excluded"} for e in entries) else "partial" if all(e["status"] in {"ok", "partial", "excluded"} for e in entries) else "incomplete",
                "cohort": "retrospective_current_revision", "commercial_rights": "unverified", "forecast_ready": False}
    require(utc(manifest["observed_at"]) >= utc(cutoff), "detail batch clock moved backwards")
    manifest_id = "detail-history:"+digest(manifest)
    with store.transaction():
        store.put(manifest_id, "detail_history_manifest", manifest,
                  [payload["history_id"]]+[e["detail_id"] for e in entries if e["detail_id"]])
    return {"detail_history_id": manifest_id, **manifest}


def _role(player):
    pitching = player.get("pitching") or {}
    if not any(type(v) in (int, float) for v in pitching.values()):
        return "not_observed_pitching"
    if pitching.get("games_started") == 1:
        return "starter"
    appeared = any(type(v) in (int, float) and v > 0 for k, v in pitching.items() if k != "games_started")
    return "relief" if pitching.get("games_started") == 0 and appeared else "unknown"


def _numeric_fields(stats, prefix=""):
    for field, value in stats.items():
        name = prefix+field
        if type(value) in {int, float}:
            yield name, value
        elif isinstance(value, dict):
            yield from _numeric_fields(value, name+".")


def build_player_evidence(store, payload):
    closed(payload, ("detail_history_id",))
    manifest = store.get(payload["detail_history_id"], "detail_history_manifest")
    history = store.get(manifest["history_id"], "history_manifest")
    require(history["query"]["league"] == manifest["league"] and
            utc(history["observed_at"]) <= utc(manifest["observed_at"]), "history manifest identity/clock mismatch")
    parent_ids = {entry["collection_id"] for entry in history["entries"]
                  if manifest["start"] <= entry["date"] <= manifest["end"]}
    logs, excluded, observed = [], [], []
    partial_games, empty_player_games, rejected_count = [], [], 0
    seen = set()
    for entry in manifest["entries"]:
        if entry["status"] not in {"ok", "partial"}:
            excluded.append({"event_id": entry["event_id"], "reason": entry.get("reason") or entry["status"]})
            continue
        record = store.get(entry["detail_id"], "game_detail")
        detail = record["detail"]
        event = detail["event"]
        require(record["event_id"] == entry["event_id"] and event["event_id"] == entry["event_id"] and
                record["query"]["collection_id"] == entry["collection_id"] and record["league"] == manifest["league"]
                and event["league"] == manifest["league"] and entry["status"] == record["status"]
                and utc(record["requested_at"]) <= utc(record["observed_at"]) <= utc(manifest["observed_at"]), "detail manifest identity/clock mismatch")
        require(event["status"] == "final" and event["phase"] == "regular", "final regular detail required")
        parent = store.get(entry["collection_id"], "collection")
        matches = [e for e in parent["events"] if e["event_id"] == entry["event_id"]]
        require(entry["collection_id"] in parent_ids and parent["query"]["league"] == manifest["league"] and
                utc(parent["observed_at"]) <= utc(record["requested_at"]) and len(matches) == 1 and
                matches[0]["status"] == "final" and matches[0]["phase"] == "regular" and
                all(event[side]["id"] == matches[0][side]["id"] for side in ("home", "away")),
                "invalid detail schedule parent")
        observed.append(record["observed_at"])
        resumed, neutral = _flags(parent, matches[0])
        rejected_count += len(detail["rejected"])
        if entry["status"] == "partial" or detail["rejected"] or not detail["players"]:
            partial_games.append(entry["event_id"])
        if not detail["players"]:
            empty_player_games.append(entry["event_id"])
        for player in detail["players"]:
            require(player["side"] in {"home", "away"} and
                    player["team_id"] == event[player["side"]]["id"], "player team/side mismatch")
            key = (event["event_id"], player["player_id"])
            require(key not in seen, "duplicate player/game observation")
            seen.add(key)
            logs.append({"event_id": event["event_id"], "league": event["league"], "season": event["season"],
                         "phase": event["phase"], "game_number": event["game_number"],
                         "provider_schedule_date": parent["query"]["date"],
                         "scheduled_at": event["scheduled_at"], "source_id": entry["detail_id"],
                         "source_requested_at": record["requested_at"],
                         "source_observed_at": record["observed_at"], "source_published_at": None,
                         "schedule_source_id": entry["collection_id"],
                         "schedule_source_observed_at": parent["observed_at"],
                         "opponent_team_id": event["away" if player["side"] == "home" else "home"]["id"],
                         "schedule_changed": event.get("schedule_changed", False),
                         "resumed": resumed, "neutral_site": neutral,
                         "final_period": event.get("period"),
                         "source_status": entry["status"], "player_id": player["player_id"], "name": player["name"],
                         "team_id_observed_in_game": player["team_id"], "side": player["side"],
                         "pitching_role_observed": _role(player) if event["league"] == "MLB" else None,
                         "starter_observed": player.get("starter"), "did_not_play": player.get("did_not_play"),
                         "source_player_context": {k: player.get(k) for k in
                                                   ("bats", "throws", "batting_order_code", "game_status", "listed_status",
                                                    "position", "did_not_play_reason")},
                         "stats": {k: player[k] for k in ("batting", "pitching", "stats") if k in player}})
    groups = defaultdict(list)
    for row in logs:
        groups[row["player_id"]].append(row)
    summaries = []
    for player_id, rows in sorted(groups.items()):
        fields = defaultdict(list)
        for row in rows:
            for group, stats in row["stats"].items():
                for field, value in _numeric_fields(stats, group+"."):
                    fields[field].append(value)
        summaries.append({"player_id": player_id, "name": rows[-1]["name"], "listed_game_rows": len(rows),
                          "observed_team_ids": sorted({r["team_id_observed_in_game"] for r in rows}),
                          "pitching_role_counts": dict(Counter(r["pitching_role_observed"] for r in rows if r["pitching_role_observed"])),
                          "descriptive_means": {field: {"mean": sum(values)/len(values), "observations": len(values)} for field, values in sorted(fields.items())}})
    corpus = {"version": "player-evidence-v2", "detail_history_id": payload["detail_history_id"], "league": manifest["league"],
              "cohort": "retrospective_exploratory", "logs": logs, "player_summaries": summaries,
              "universe_games": len(manifest["entries"]), "excluded_games": excluded,
              "status": "incomplete" if any(e["status"] not in {"ok", "partial", "excluded"} for e in manifest["entries"]) else "partial" if partial_games else "complete",
              "partial_games": sorted(set(partial_games)), "empty_player_games": sorted(set(empty_player_games)),
              "accepted_source_player_rows": len(logs), "rejected_source_player_rows": rejected_count,
              "last_source_observed_at": max(observed) if observed else None, "row_hash": digest(logs),
              "forecast_ready": False, "production_eligible": False,
              "limitations": ["Final game observations, not pregame availability/lineups or current roster confirmation.",
                              "Missing statistics are not zero; field means use separate observed denominators.",
                              "Starter/relief labels are observed appearance roles, not forecasts of opener/bulk workload.",
                              "Provider schedule-day differs from UTC start-day; flags only report known resumption/changes.",
                              "No opportunity projection, shrinkage, causal explanation, probability or quote is created.",
                              "Do not use a game's own final stats or later source observations as prospective inputs."]}
    record_id = "player-evidence:"+digest(corpus)
    with store.transaction():
        store.put(record_id, "player_evidence", corpus, [payload["detail_history_id"]])
    return {"player_evidence_id": record_id, "league": corpus["league"], "player_rows": len(logs),
            "players": len(summaries), "universe_games": len(manifest["entries"]), "excluded_games": len(excluded),
            "status": corpus["status"], "partial_games": len(corpus["partial_games"]),
            "cohort": corpus["cohort"], "forecast_ready": False}
