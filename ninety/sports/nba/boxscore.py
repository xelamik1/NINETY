"""NBA box scores: ESPN game summary -> `players` + `player_game_logs`.

Rules kept here:
- Only final games are stored. A live box score is incomplete, not a result.
- The summary must be the game we asked for (same ESPN id, same home/away teams).
- Unknown stays unknown: a blank ESPN cell is null, never 0.
- DNP players are kept (did_not_play = true, reason kept, minutes null). Anyone who
  needs "minutes played" for a DNP reads 0 from the flag, so a DNP is never
  confused with a player whose minutes ESPN didn't report.
- Minutes precision is kept: "22" is minute precision, "22:14" is second precision.
- Re-pulling an unchanged game writes nothing; an official stat correction adds a
  new observation row (the old one stays, so nothing is ever overwritten).
- players.last_team_id only moves forward in time, so a backfill of old games
  can't make a traded player look like he's back on his old team.
"""
from datetime import datetime, timezone
import hashlib
import json
from ... import details, providers
from . import teams

SOURCE = "espn_summary"
STAT_KEYS = {"points": "pts", "rebounds": "reb", "assists": "ast", "turnovers": "tov", "steals": "stl",
             "blocks": "blk", "offensive_rebounds": "oreb", "defensive_rebounds": "dreb", "fouls": "pf"}
SHOT_KEYS = {"field_goals": ("fgm", "fga"), "threes": ("fg3m", "fg3a"), "free_throws": ("ftm", "fta")}
LOG_FIELDS = ("game_id", "player_id", "team_id", "starter", "did_not_play", "minutes_seconds",
              "minutes_precision", "stats", "source")


def summary_url(game):
    espn_id = game["game_id"].rsplit(":", 1)[-1]
    return details.detail_endpoint({"provider_event_id": espn_id, "league": "NBA"})[1]


def _expected(game):
    """Our stored game, in the shape details.check_identity compares against."""
    side = lambda team_id: {"id": "espn:nba:team:" + teams.code_for(team_id, "espn_id")}
    return {"event_id": game["game_id"], "league": "NBA", "home": side(game["home_id"]),
            "away": side(game["away_id"]), "season": None, "phase": game["phase"], "game_number": None,
            "scheduled_at": game["scheduled_at"]}


def _stats(player):
    raw = player["stats"]
    out = {short: raw[key] for key, short in STAT_KEYS.items()}
    for key, (made, attempted) in SHOT_KEYS.items():
        out[made], out[attempted] = raw[key]["made"], raw[key]["attempted"]
    if player["did_not_play"]:
        out["dnp_reason"] = player["did_not_play_reason"]
    return out


def _log_id(content, observed_at):
    digest = hashlib.sha256(json.dumps([content, observed_at], sort_keys=True).encode()).hexdigest()
    return f"pgl:{digest[:32]}"


def parse(body, game, observed_at):
    """Summary JSON -> (player rows, log rows, rejected list). Raises ValueError if it's the wrong game."""
    if game["status"] != "final":
        raise ValueError("game is not final")
    result = details.basketball_details(body, _expected(game))
    if result["event"]["status"] != "final":
        raise ValueError("summary is not final")
    if not result["players"]:
        raise ValueError("summary has no box score")
    players, logs = [], []
    for p in result["players"]:
        team_id = game["home_id"] if p["side"] == "home" else game["away_id"]
        espn_id = p["player_id"].rsplit(":", 1)[-1]
        players.append({"player_id": p["player_id"], "league_id": "NBA", "name": p["name"],
                        "position": p["position"], "provider_ids": {"espn": espn_id},
                        "last_team_id": team_id, "last_seen_at": game["scheduled_at"]})
        minutes = None if p["did_not_play"] else p["stats"]["minutes_seconds"]
        content = {"game_id": game["game_id"], "player_id": p["player_id"], "team_id": team_id,
                   "starter": p["starter"], "did_not_play": p["did_not_play"], "minutes_seconds": minutes,
                   "minutes_precision": None if minutes is None else p["stats"]["minutes_precision"],
                   "stats": _stats(p), "source": SOURCE}
        logs.append({"id": _log_id(content, observed_at), **content, "observed_at": observed_at})
    return players, logs, result["rejected"]


def _instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _upsert_players(store, players, cache=None):
    """Write changed players in one batch. `cache` (player_id -> last stored row) avoids re-reading
    players already seen in this run; unknown ones are read in one batch."""
    cache = {} if cache is None else cache
    missing = [p["player_id"] for p in players if p["player_id"] not in cache]
    if missing:
        cache.update(store.get_many("players", missing))
    changed = []
    for row in players:
        existing = cache.get(row["player_id"])
        seen = existing.get("last_seen_at") if existing else None
        if seen and _instant(seen) > _instant(row["last_seen_at"]):
            row = {**row, "last_team_id": existing["last_team_id"], "last_seen_at": seen}
        unchanged = (existing is not None and seen is not None
                     and all(existing.get(k) == row[k] for k in row if k != "last_seen_at")
                     and _instant(seen) == _instant(row["last_seen_at"]))
        if not unchanged:
            changed.append(row)
        cache[row["player_id"]] = row if not unchanged else existing
    if changed:
        store.upsert("players", changed)


def _latest_logs(store, game_id):
    latest = {}
    for row in store.select("player_game_logs", {"game_id": game_id}, order_by="observed_at", limit=1000):
        latest[row["player_id"]] = row   # ascending order: last one wins
    return latest


def store_game(store, players, logs, cache=None):
    """Write players + changed logs. Returns (new, unchanged)."""
    _upsert_players(store, players, cache)
    latest = _latest_logs(store, logs[0]["game_id"]) if logs else {}
    fresh = [row for row in logs
             if not (latest.get(row["player_id"]) is not None
                     and all(latest[row["player_id"]].get(f) == row[f] for f in LOG_FIELDS))]
    new = store.insert("player_game_logs", fresh) if fresh else 0
    return new, len(logs) - len(fresh)


def pull(store, run, games, fetch=providers.fetch_json, now=None, cache=None):
    """Fetch + store box scores for the final games in `games`. Returns {"stored": n, "failed": n}."""
    outcome = {"stored": 0, "failed": 0}
    observed_at = (now or datetime.now(timezone.utc)).isoformat()
    finals = [g for g in games if g["status"] == "final"]
    run.count("games_final", len(finals))
    if len(finals) < len(games):
        run.count("games_not_final", len(games) - len(finals))
    for game in finals:
        response = fetch(summary_url(game))
        if response["status"] != "ok":
            run.error(f"{game['game_id']}: summary {response['status']} ({response['error_code']})")
            outcome["failed"] += 1
            continue
        try:
            players, logs, rejected = parse(response["body"], game, observed_at)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            run.error(f"{game['game_id']}: summary rejected ({exc})")
            outcome["failed"] += 1
            continue
        new, same = store_game(store, players, logs, cache)
        outcome["stored"] += 1
        run.count("boxscores", 1)
        run.count("logs_new", new)
        run.count("logs_unchanged", same)
        if rejected:
            run.error(f"{game['game_id']}: {len(rejected)} player rows failed validation")
    return outcome
