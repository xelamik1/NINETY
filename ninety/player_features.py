"""Frozen descriptive player inputs, not opportunity or betting forecasts.

Final revisions and locally observed as-of evidence are deliberately different
cohorts. No target-final player list, current roster, workload distribution or
probability is inferred by this module.
"""
from collections import Counter, defaultdict
from datetime import date, timedelta
import hashlib
import inspect
from pathlib import Path

from .contracts import closed, digest, identity, integer, number, require, utc
from .history import _flags
from .player_evidence import _role


VERSION = "player-features-v1"
MODES = {"local_asof", "lagged_final_reconstruction"}


def _checked_record(store, record_id, kind, prefix):
    record = store.get(record_id, kind)
    require(record_id == prefix+digest(record), "source content-derived identity mismatch")
    stored = store.db.execute("SELECT sha256 FROM records WHERE id=?", (record_id,)).fetchone()
    require(stored is not None and stored["sha256"] == digest(record), "source payload checksum mismatch")
    return record


def _date(value):
    require(isinstance(value, str), "provider schedule date required")
    parsed = date.fromisoformat(value)
    require(parsed.isoformat() == value, "canonical provider schedule date required")
    return parsed


def _source(store, row, cache):
    """Check the frozen row against its immutable normalized game observation."""
    sid, pid = row["source_id"], row["schedule_source_id"]
    if sid not in cache:
        cache[sid] = _checked_record(store, sid, "game_detail", "game-detail:")
    if pid not in cache:
        cache[pid] = _checked_record(store, pid, "collection", "collection:")
    source, parent = cache[sid], cache[pid]
    event = source["detail"]["event"]
    matches = [p for p in source["detail"]["players"] if p["player_id"] == row["player_id"]]
    schedules = [e for e in parent["events"] if e["event_id"] == row["event_id"]]
    require(len(matches) == 1 and len(schedules) == 1, "ambiguous player/game source")
    player, expected = matches[0], schedules[0]
    require(source["status"] in {"ok", "partial"} and source["status"] == row["source_status"]
            and source["query"]["collection_id"] == pid and source["event_id"] == row["event_id"]
            and event["event_id"] == row["event_id"] and source["league"] == row["league"]
            and event["league"] == row["league"] and parent["query"]["league"] == row["league"],
            "player feature source identity mismatch")
    require(event["status"] == expected["status"] == "final", "player feature source is not final")
    require(all(row[field] == event[field] for field in ("season", "phase", "game_number", "scheduled_at")),
            "player feature event metadata mismatch")
    require(all(expected[field] == event[field] for field in ("season", "phase", "game_number"))
            and all(expected[side]["id"] == event[side]["id"] for side in ("home", "away")),
            "player feature schedule identity mismatch")
    side = row["side"]
    require(side in {"home", "away"}, "invalid observed player side")
    opposite = "away" if side == "home" else "home"
    require(row["team_id_observed_in_game"] == player["team_id"] == event[side]["id"]
            and player["side"] == side and row["opponent_team_id"] == event[opposite]["id"],
            "observed player team identity mismatch")
    require(row["stats"] == {k: player[k] for k in ("batting", "pitching", "stats") if k in player},
            "player feature statistics differ from frozen source")
    require(row["starter_observed"] == player.get("starter")
            and row["did_not_play"] == player.get("did_not_play"), "player participation metadata mismatch")
    require(row["provider_schedule_date"] == parent["query"]["date"]
            and utc(row["source_requested_at"]) == utc(source["requested_at"])
            and utc(row["source_observed_at"]) == utc(source["observed_at"])
            and utc(row["schedule_source_observed_at"]) == utc(parent["observed_at"]),
            "player feature source clock/date mismatch")
    require(utc(parent["requested_at"]) <= utc(parent["observed_at"]) <= utc(source["requested_at"])
            <= utc(source["observed_at"]), "player source clocks moved backwards")
    published = row.get("source_published_at")
    require(published == source.get("published_at"), "publication clock differs from source")
    if published is not None:
        require(utc(published) <= utc(source["observed_at"]), "publication follows observation")
    for flag in ("schedule_changed", "resumed", "neutral_site"):
        require(type(row[flag]) is bool, "explicit source flag required")
    resumed, neutral = _flags(parent, expected)
    require(row["resumed"] == resumed and row["neutral_site"] == neutral, "historical source flag mismatch")
    changed = utc(event["scheduled_at"]) != utc(expected["scheduled_at"])
    require(row["schedule_changed"] == bool(event.get("schedule_changed")) == changed,
            "schedule change flag mismatch")
    require(row["final_period"] == event.get("period")
            and row["pitching_role_observed"] == (_role(player) if event["league"] == "MLB" else None),
            "observed role or duration metadata mismatch")
    context = {k: player.get(k) for k in ("bats", "throws", "batting_order_code", "game_status", "listed_status",
                                        "position", "did_not_play_reason")}
    require(row["source_player_context"] == context, "observed player context mismatch")
    return source, parent


def _invalid_counts(row):
    """Quarantine impossible older cached rows without changing old evidence."""
    groups = row["stats"]
    # The corpus is content-checked, but an older adapter may have admitted a
    # mutually inconsistent row. Known subsets are lower bounds even when
    # another count is missing.
    for _, value in _leaves(groups):
        if value is not None:
            number(value, 0)
    for group, opportunity, components in (
        ("pitching", "batters_faced", ("strikeouts", "walks", "hits_allowed", "hit_by_pitch")),
        ("batting", "plate_appearances", ("at_bats", "walks", "hit_by_pitch")),
        ("batting", "hits", ("doubles", "triples", "home_runs")),
    ):
        values = groups.get(group) or {}
        maximum = values.get(opportunity)
        known = [values.get(k) for k in components if values.get(k) is not None]
        if maximum is not None and known and sum(known) > maximum:
            return "inconsistent_cached_counts"
    batting = groups.get("batting") or {}
    if batting.get("hits") is not None and batting.get("at_bats") is not None and batting["hits"] > batting["at_bats"]:
        return "inconsistent_cached_counts"
    stats = groups.get("stats") or {}
    for field in ("field_goals", "threes", "free_throws"):
        pair = stats.get(field) or {}
        if pair.get("made") is not None and pair.get("attempted") is not None and pair["made"] > pair["attempted"]:
            return "inconsistent_cached_counts"
    fg, threes, ft = ((stats.get(k) or {}).get("made") for k in ("field_goals", "threes", "free_throws"))
    if fg is not None and threes is not None and threes > fg:
        return "inconsistent_cached_counts"
    if all(v is not None for v in (fg, threes, ft, stats.get("points"))) and stats["points"] != 2*fg+threes+ft:
        return "inconsistent_cached_counts"
    if row["did_not_play"] is True:
        played = [v for field, v in _leaves(groups) if field != "stats.minutes_precision" and v is not None]
        if any(v > 0 for v in played):
            return "inconsistent_cached_dnp"
    return None


def _leaves(stats, prefix=""):
    for field, value in sorted(stats.items()):
        name = prefix+field
        if isinstance(value, dict):
            yield from _leaves(value, name+".")
        elif value is None or type(value) in (int, float):
            if value is not None:
                number(value, 0)
            yield name, value


def _paired(rows, numerator, denominator, minutes=False):
    total_numerator, total_denominator, used = 0, 0, []
    rejected = Counter()
    for row in rows:
        stats = row["stats"]
        def value(path):
            current = stats
            for field in path.split("."):
                current = current.get(field) if isinstance(current, dict) else None
            return current
        n, d = value(numerator), value(denominator)
        reason = ("did_not_play" if minutes and row["did_not_play"] is True else
                  "denominator_not_seconds_precision" if minutes and value("stats.minutes_precision") != "seconds" else
                  "numerator_missing" if n is None else "denominator_missing" if d is None else
                  "zero_denominator" if d == 0 else "outcomes_exceed_opportunities" if not minutes and n > d else None)
        if reason:
            rejected[reason] += 1
            continue
        number(n, 0)
        number(d, 0)
        total_numerator += n
        total_denominator += d
        used.append({"event_id": row["event_id"], "source_id": row["source_id"]})
    exposure = total_denominator/60 if minutes else total_denominator
    return {"numerator_sum": total_numerator, "denominator_sum": exposure,
            "denominator_unit": "minutes" if minutes else denominator.rsplit(".", 1)[-1],
            "rate": total_numerator/exposure if exposure else None, "paired_observations": len(used),
            "lineage": used, "excluded_pair_counts": dict(sorted(rejected.items()))}


def _summarize(player_id, rows, league):
    fields = defaultdict(list)
    for row in rows:
        for field, value in _leaves(row["stats"]):
            fields[field].append(value)
    summaries = {}
    for field, values in sorted(fields.items()):
        known = [v for v in values if v is not None]
        summaries[field] = {"sum": sum(known) if known else None,
                            "mean": sum(known)/len(known) if known else None,
                            "observations": len(known), "missing": len(rows)-len(known),
                            "status": "observed" if known else "missing"}
    output = {"player_id": player_id, "eligible_game_rows": len(rows),
              "status": "descriptive_history" if rows else "insufficient_history",
              "current_membership": "unknown", "participation_forecast": "unknown",
              "observed_team_ids": sorted({r["team_id_observed_in_game"] for r in rows}),
              "observed_role_counts": dict(sorted(Counter(r["pitching_role_observed"] for r in rows
                                                          if r["pitching_role_observed"] is not None).items())),
              "field_summaries": summaries,
              "lineage": [{"event_id": r["event_id"], "source_id": r["source_id"],
                           "schedule_source_id": r["schedule_source_id"], "source_observed_at": r["source_observed_at"],
                           "source_published_at": r.get("source_published_at"), "source_status": r["source_status"],
                           "team_id_observed_in_game": r["team_id_observed_in_game"],
                           "opponent_team_id": r["opponent_team_id"], "scheduled_at": r["scheduled_at"],
                           "provider_schedule_date": r["provider_schedule_date"],
                           "final_period": r["final_period"], "source_player_context": r["source_player_context"]}
                          for r in rows]}
    if league == "MLB":
        output["batting_rates"] = {"hits_per_pa": _paired(rows, "batting.hits", "batting.plate_appearances"),
                                   "hits_per_ab": _paired(rows, "batting.hits", "batting.at_bats")}
        output["pitching_by_observed_role"] = {}
        for role in ("starter", "relief", "unknown"):
            subset = [r for r in rows if r["pitching_role_observed"] == role]
            tuples = []
            for row in subset:
                values = row["stats"].get("pitching") or {}
                triple = {k: values.get(k) for k in ("batters_faced", "outs", "pitches")}
                if all(type(v) is int and v >= 0 for v in triple.values()):
                    tuples.append({"event_id": row["event_id"], "source_id": row["source_id"], **triple})
            output["pitching_by_observed_role"][role] = {
                "listed_game_rows": len(subset), "empirical_workload_tuples": tuples,
                "missing_workload_tuples": len(subset)-len(tuples),
                "strikeouts_per_bf": _paired(subset, "pitching.strikeouts", "pitching.batters_faced"),
                "walks_per_bf": _paired(subset, "pitching.walks", "pitching.batters_faced")}
    else:
        output["participation_observations"] = {
            "starts_true": sum(r["starter_observed"] is True for r in rows),
            "starts_false": sum(r["starter_observed"] is False for r in rows),
            "starts_unknown": sum(r["starter_observed"] is None for r in rows),
            "dnp_true": sum(r["did_not_play"] is True for r in rows),
            "dnp_false": sum(r["did_not_play"] is False for r in rows),
            "dnp_unknown": sum(r["did_not_play"] is None for r in rows),
            "universe": "listed_game_rows_only_not_active_roster"}
        output["count_per_minute_rates"] = {
            field: _paired(rows, "stats."+field, "stats.minutes_seconds", minutes=True)
            for field in ("points", "rebounds", "assists")}
        output["duration_normalization"] = "not_performed_unknown_complete_duration_and_possessions"
    return output


def build_player_features(store, payload):
    closed(payload, ("player_evidence_id", "target_collection_id", "event_id", "player_ids", "cutoff"),
           ("mode", "embargo_days"))
    mode = payload.get("mode", "local_asof")
    require(isinstance(mode, str) and mode in MODES, "unknown player feature mode")
    embargo = integer(payload.get("embargo_days", 2))
    require(embargo <= 14, "unsupported player embargo")
    require(isinstance(payload["player_ids"], list) and 1 <= len(payload["player_ids"]) <= 100,
            "1-100 explicit player IDs required")
    players = sorted(identity(p) for p in payload["player_ids"])
    require(len(players) == len(set(players)), "duplicate requested player ID")
    cutoff = utc(payload["cutoff"])
    corpus = _checked_record(store, payload["player_evidence_id"], "player_evidence", "player-evidence:")
    require(corpus["version"] == "player-evidence-v2" and corpus["row_hash"] == digest(corpus["logs"]),
            "v2 player evidence and verified row hash required")
    target_source = _checked_record(store, payload["target_collection_id"], "collection", "collection:")
    matches = [e for e in target_source["events"] if e["event_id"] == payload["event_id"]]
    require(target_source["status"] in {"ok", "partial"} and len(matches) == 1, "target schedule unavailable or ambiguous")
    event = matches[0]
    require(event["league"] == corpus["league"] == target_source["query"]["league"]
            and event["league"] in {"MLB", "NBA", "WNBA"} and event["phase"] == "regular"
            and event["season"] is not None and event["game_number"] is not None,
            "target league/season/phase/game-number mismatch")
    require(event["home"]["id"] != event["away"]["id"], "target participants must differ")
    integer(event["game_number"], 1)
    require(cutoff < utc(event["scheduled_at"]), "player cutoff must precede scheduled start")
    target_observed = utc(target_source["observed_at"])
    require(utc(target_source["requested_at"]) <= target_observed, "target schedule clocks moved backwards")
    if mode == "local_asof":
        require(target_observed <= cutoff and event["status"] == "scheduled", "target schedule unavailable at cutoff")
    else:
        require(event["status"] in {"scheduled", "live", "final"}, "unsupported reconstructed target status")
    league = event["league"]
    prefix = "mlb:player:" if league == "MLB" else "espn:"+league.lower()+":player:"
    require(all(p.startswith(prefix) and p[len(prefix):].isdigit() for p in players), "wrong league player namespace")
    target_day, target_utc_day = _date(target_source["query"]["date"]), utc(event["scheduled_at"]).date()
    cache, grouped, rejections = {}, defaultdict(list), []
    for row in corpus["logs"]:
        if row["player_id"] in players:
            grouped[(row["player_id"], row["event_id"])].append(row)
    accepted = defaultdict(list)
    for key, versions in sorted(grouped.items()):
        row = versions[0]
        base = {"player_id": key[0], "event_id": key[1], "source_ids": sorted({r["source_id"] for r in versions})}
        if len({digest(r) for r in versions}) != 1:
            rejections.append({**base, "reason": "conflicting_player_game_revisions"})
            continue
        source, parent = _source(store, row, cache)
        scheduled, day = utc(row["scheduled_at"]), _date(row["provider_schedule_date"])
        reason = ("target_game" if row["event_id"] == event["event_id"] else
                  "different_league_season_phase" if (row["league"], row["season"], row["phase"]) != (league, event["season"], event["phase"]) else
                  "changed_or_resumed_schedule" if row["schedule_changed"] or row["resumed"] else
                  "neutral_site_context_unmodeled" if row["neutral_site"] else
                  "future_game" if scheduled >= cutoff or day > target_day else
                  "same_schedule_day" if day == target_day or scheduled.date() == target_utc_day else
                  "calendar_embargo" if day >= target_day-timedelta(days=embargo) or scheduled.date() >= target_utc_day-timedelta(days=embargo) else
                  "source_after_cutoff" if mode == "local_asof" and utc(source["observed_at"]) > cutoff else
                  "schedule_source_after_cutoff" if mode == "local_asof" and utc(parent["observed_at"]) > cutoff else
                  "publication_after_cutoff" if mode == "local_asof" and row.get("source_published_at") is not None and utc(row["source_published_at"]) > cutoff else _invalid_counts(row))
        if reason:
            rejections.append({**base, "reason": reason})
        else:
            accepted[row["player_id"]].append(row)
            if len(versions) > 1:
                rejections.append({**base, "reason": "duplicate_identical_rows_collapsed", "extra_rows": len(versions)-1})
    for rows in accepted.values():
        rows.sort(key=lambda r: (utc(r["scheduled_at"]), r["event_id"], r["source_id"]))
    features = [_summarize(p, accepted[p], league) for p in players]
    accepted_count = sum(len(rows) for rows in accepted.values())
    partial = corpus["status"] != "complete" or any(r["source_status"] == "partial" for rows in accepted.values() for r in rows)
    status = "insufficient_history" if not accepted_count else "partial" if partial or any(not accepted[p] for p in players) else "descriptive_history"
    record = {"version": VERSION, "mode": mode, "cutoff": cutoff.isoformat(),
              "cohort": "local_observation_asof_reconstruction" if mode == "local_asof" else "retrospective_lagged_final_reconstruction",
              "historical_availability_proven": mode == "local_asof",
              "availability_basis": "first_local_observation" if mode == "local_asof" else "chronological_proxy_not_historical_publication",
              "player_evidence_id": payload["player_evidence_id"], "target_collection_id": payload["target_collection_id"],
              "target": {"event_id": event["event_id"], "league": league, "season": event["season"], "phase": event["phase"],
                         "game_number": event["game_number"], "scheduled_at": event["scheduled_at"],
                         "home_id": event["home"]["id"], "away_id": event["away"]["id"], "provider_schedule_date": target_day.isoformat(),
                         "identity_observed_at": target_source["observed_at"], "identity_available_at_cutoff": target_observed <= cutoff},
              "recipe": {"version": VERSION, "source_hash": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                         "source_validation_hash": digest([inspect.getsource(_flags), inspect.getsource(_role)]),
                         "embargo_days": embargo, "player_ids": players, "same_utc_and_provider_day_excluded": True,
                         "require_seconds_precision_for_minute_rates": True, "same_season_regular_only": True},
              "player_features": features, "eligible_player_game_rows": accepted_count,
              "rejected_rows": rejections, "rejection_counts": dict(sorted(Counter(r["reason"] for r in rejections).items())),
              "input_corpus_status": corpus["status"], "status": status, "row_hash": digest(features),
              "pregame_feature_ready": False, "forecast_ready": False, "production_eligible": False,
              "limitations": ["Descriptive lagged inputs, not fitted player opportunity or probabilities.",
                              "Explicit candidate IDs do not verify current roster, participation or starting role.",
                              "Final revision acquisition does not establish original historical publication times.",
                              "Calendar embargo is not actual completion-time or correction-time proof.",
                              "NBA/WNBA minutes remain duration/precision-aware observations, not regulation-normalized possessions.",
                              "Pitcher tuples describe observed roles; opener/bulk forecasts and shared workload scenarios remain unimplemented."]}
    record_id = "player-features:"+digest(record)
    parents = sorted({payload["player_evidence_id"], payload["target_collection_id"]} | set(cache))
    with store.transaction():
        store.put(record_id, "player_features", record, parents)
    return {"player_features_id": record_id, "league": league, "mode": mode, "status": status,
            "players": len(players), "eligible_player_game_rows": accepted_count, "rejected_rows": len(rejections),
            "cohort": record["cohort"], "forecast_ready": False, "production_eligible": False}
