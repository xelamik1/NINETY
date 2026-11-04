"""Soccer player lines: ESPN match summary -> `players` + `player_game_logs` (roadmap P10.11).

Rules kept here (same spirit as the NBA box scores):
- Final matches only, and the summary must be the match we stored (same two clubs, same sides).
- A missing stat is null, never 0.
- ESPN gives no minutes for soccer, so minutes are DERIVED from the match events and marked
  `minutes_precision = derived_from_events`:
    starter, never subbed off   -> whole match (90, or 120 after extra time)
    subbed off at minute m      -> m (starter) / m - entry minute (substitute)
    came on at minute m         -> end - m
    sent off at minute m        -> stops at m
  If a substitution can't be placed in the events, minutes stay null (unknown).
- Unused substitutes are kept with did_not_play = true (they were in the squad, played 0).
- Re-pulling an unchanged match writes nothing; corrections add rows (append-only).
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from ... import providers
from . import clubs, slate

STATS = {"totalGoals": "goals", "goalAssists": "assists", "totalShots": "shots", "shotsOnTarget": "shots_on_target",
         "saves": "saves", "shotsFaced": "shots_faced", "goalsConceded": "goals_conceded", "yellowCards": "yellow",
         "redCards": "red", "foulsCommitted": "fouls_committed", "foulsSuffered": "fouls_suffered",
         "ownGoals": "own_goals", "offsides": "offsides"}
LOG_FIELDS = ("game_id", "player_id", "team_id", "starter", "did_not_play", "minutes_seconds", "minutes_precision",
              "stats", "source")
SOURCE = "espn_summary"


def _minute(event):
    value = (event.get("clock") or {}).get("value")
    try:
        return float(value) / 60 if value is not None else None
    except (TypeError, ValueError):
        return None


def event_minutes(summary, extra_time):
    """-> (subbed_in {player: minute}, subbed_out {player: minute}, sent_off {player: minute}, end minute)."""
    sub_in, sub_out, sent_off = {}, {}, {}
    for e in summary.get("keyEvents") or []:
        kind = str(((e.get("type") or {}).get("type")) or "")
        minute = _minute(e)
        people = [str(((p or {}).get("athlete") or {}).get("id")) for p in e.get("participants") or []]
        if kind == "substitution" and minute is not None and len(people) == 2:
            sub_in[people[0]], sub_out[people[1]] = minute, minute      # ESPN lists [in, out]
        elif "red" in kind and minute is not None and people:
            sent_off[people[0]] = minute
    return sub_in, sub_out, sent_off, (120.0 if extra_time else 90.0)


def _num(value):
    if value is None or value == "":
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return int(v) if v == int(v) else v


def check_match(summary, game):
    """AUDIT-3 F14: raise ValueError unless the summary is THIS stored match: same ESPN event id, same clubs,
    and (when the response says) same competition, kickoff within a day, and finished."""
    header = summary["header"]
    comp = header["competitions"][0]
    event_id = game["game_id"].rsplit(":", 1)[-1]
    if str(header.get("id") or comp.get("id") or "") != event_id:
        raise ValueError("summary is a different event")
    sides = {c["homeAway"]: clubs.resolve_espn(c["team"]["id"]) for c in comp["competitors"]}
    if sides.get("home") != game["home_id"] or sides.get("away") != game["away_id"]:
        raise ValueError("summary is a different match")
    slug = (header.get("league") or {}).get("slug")
    if slug and game.get("league_id") in clubs.ESPN_CODES and slug != clubs.ESPN_CODES[game["league_id"]]:
        raise ValueError("summary is a different competition")
    if comp.get("date") and game.get("scheduled_at"):
        gap = abs(datetime.fromisoformat(providers.timestamp(comp["date"]))
                  - datetime.fromisoformat(str(game["scheduled_at"]).replace("Z", "+00:00")))
        if gap > timedelta(hours=36):
            raise ValueError("summary kickoff is a different date")
    status = (comp.get("status") or {}).get("type") or {}
    if status and status.get("completed") is not True:
        raise ValueError("summary says the match is not finished")


def parse(summary, game, observed_at):
    """-> (player rows, log rows, problems). Raises ValueError if it isn't the stored, finished match."""
    if game["status"] != "final":
        raise ValueError("match is not final")
    check_match(summary, game)
    extra = bool((game.get("raw") or {}).get("extra_time"))
    sub_in, sub_out, sent_off, end = event_minutes(summary, extra)
    players, logs, problems = [], [], []
    for roster in summary.get("rosters") or []:
        team_id = clubs.resolve_espn((roster.get("team") or {}).get("id"))
        if team_id not in (game["home_id"], game["away_id"]):
            problems.append("roster for a club not in this match skipped")
            continue
        for entry in roster.get("roster") or []:
            athlete = entry.get("athlete") or {}
            aid = str(athlete.get("id") or "")
            if not aid.isdigit():
                problems.append("roster row without a player id skipped")
                continue
            starter = entry.get("starter") is True
            came_on = entry.get("subbedIn") is True
            went_off = entry.get("subbedOut") is True
            dnp = not starter and not came_on
            minutes = None
            if dnp:
                minutes = None
            else:
                start = 0.0 if starter else sub_in.get(aid)
                stop = sub_out.get(aid) if went_off else end
                stop = min(stop, sent_off[aid]) if (aid in sent_off and stop is not None) else stop
                if start is not None and stop is not None and stop >= start:
                    minutes = stop - start
                else:
                    problems.append(f"{athlete.get('displayName')}: substitution not found in events; minutes unknown")
            raw_stats = {s.get("name"): s.get("value") for s in entry.get("stats") or [] if isinstance(s, dict)}
            stats = {short: (None if dnp and short not in ("yellow", "red") else _num(raw_stats.get(name)))
                     for name, short in STATS.items()}
            stats["position"] = (entry.get("position") or {}).get("abbreviation")
            if dnp:
                stats["dnp_reason"] = "unused substitute"
            player_id = f"espn:soc:player:{aid}"
            players.append({"player_id": player_id, "league_id": game["league_id"],
                            "name": athlete.get("displayName") or athlete.get("fullName") or aid,
                            "position": (entry.get("position") or {}).get("abbreviation"),
                            "provider_ids": {"espn": aid}, "last_team_id": team_id,
                            "last_seen_at": game["scheduled_at"]})
            content = {"game_id": game["game_id"], "player_id": player_id, "team_id": team_id, "starter": starter,
                       "did_not_play": dnp, "minutes_seconds": None if minutes is None else int(round(minutes * 60)),
                       "minutes_precision": None if minutes is None else "derived_from_events",
                       "stats": stats, "source": SOURCE}
            digest = hashlib.sha256(json.dumps([content, observed_at], sort_keys=True).encode()).hexdigest()
            logs.append({"id": f"pgl:{digest[:32]}", **content, "observed_at": observed_at})
    if not logs:
        raise ValueError("summary has no rosters")
    return players, logs, problems


TEAM_STATS = {"wonCorners": "corners", "totalShots": "shots", "shotsOnTarget": "shots_on_target",
              "possessionPct": "possession", "foulsCommitted": "fouls", "yellowCards": "yellow_cards",
              "redCards": "red_cards", "offsides": "offsides"}


def team_stats_rows(summary, game, observed_at):
    """Summary boxscore team statistics -> team_game_stats rows (B12). A stat ESPN doesn't give is left
    out (unknown), never 0. Same stats again = same id, so re-pulls add nothing."""
    import hashlib, json
    rows = []
    for team in (summary.get("boxscore") or {}).get("teams") or []:
        team_id = clubs.resolve_espn((team.get("team") or {}).get("id"))
        if team_id not in (game["home_id"], game["away_id"]):
            continue
        stats = {}
        for s in team.get("statistics") or []:
            key = TEAM_STATS.get(s.get("name"))
            value = _num(s.get("displayValue"))
            if key and value is not None:
                stats[key] = value
        if not stats:
            continue
        content = {"game_id": game["game_id"], "team_id": team_id, "league_id": game["league_id"], "stats": stats,
                   "source": SOURCE}
        digest = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()[:32]
        rows.append({"id": f"tgs:{digest}", **content, "observed_at": observed_at})
    return rows


def store_team_stats(store, rows):
    known = store.get_many("team_game_stats", [r["id"] for r in rows])
    fresh = [r for r in rows if r["id"] not in known]
    if fresh:
        store.insert("team_game_stats", fresh)
    return len(fresh)


def store_match(store, players, logs, cache=None):
    from ..nba.boxscore import store_game
    return store_game(store, players, logs, cache)


def pull(store, run, competition, games, fetch=providers.fetch_json, now=None, cache=None):
    """Store player lines for the final matches in `games`. -> {"stored": n, "failed": n}"""
    observed_at = (now or datetime.now(timezone.utc)).isoformat()
    outcome = {"stored": 0, "failed": 0}
    for game in [g for g in games if g["status"] == "final"]:
        response = fetch(slate.summary_url(competition, game["game_id"].rsplit(":", 1)[-1]))
        if response["status"] != "ok":
            run.error(f"{game['game_id']}: summary {response['status']} ({response['error_code']})")
            outcome["failed"] += 1
            continue
        try:
            players, logs, problems = parse(response["body"], game, observed_at)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
            run.error(f"{game['game_id']}: player lines rejected ({exc})")
            outcome["failed"] += 1
            continue
        new, same = store_match(store, players, logs, cache)
        run.count("team_stats_new", store_team_stats(store, team_stats_rows(response["body"], game, observed_at)))
        outcome["stored"] += 1
        run.count("player_lines_new", new)
        run.count("player_lines_unchanged", same)
        for p in problems[:3]:
            run.error(f"{game['game_id']}: {p}")
    return outcome


def pull_team_stats(store, run, competition, games, fetch=providers.fetch_json, now=None):
    """Team stats only (corners etc.) for final matches whose player lines are already stored (B12 backfill)."""
    observed_at = (now or datetime.now(timezone.utc)).isoformat()
    outcome = {"stored": 0, "failed": 0}
    for game in [g for g in games if g["status"] == "final"]:
        response = fetch(slate.summary_url(competition, game["game_id"].rsplit(":", 1)[-1]))
        if response["status"] != "ok":
            run.error(f"{game['game_id']}: summary {response['status']} ({response['error_code']})")
            outcome["failed"] += 1
            continue
        try:
            check_match(response["body"], game)
            rows = team_stats_rows(response["body"], game, observed_at)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
            run.error(f"{game['game_id']}: team stats rejected ({exc})")
            outcome["failed"] += 1
            continue
        run.count("team_stats_new", store_team_stats(store, rows))
        outcome["stored"] += 1
    return outcome
