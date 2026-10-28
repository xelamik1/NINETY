"""Build the as-of input packet for one NBA game (roadmap section 3a, rule 2).

Every model gets the same packet, so no model can use different or later data:
- history: finished games whose result was known by the cutoff (tip + 4 hours <= cutoff,
  the same rule the ratings use). Corrections observed after the cutoff are not used:
  for each game we take the latest observation made at or before the cutoff.
- availability: per team, the newest injury snapshot taken at or before the cutoff,
  and starters: confirmed if published by the cutoff, else the labelled projection.
- rest: days since each team's previous game.
- missing: a plain list of what we don't know (never filled with zeros).
"""
from datetime import datetime, timedelta
from ..models.absences import absences as missing_players, out_players, season_changes
from ..models.boxsums import league_log_rows, team_boxes
from ..models.games import COUNTED_PHASES
from ..eastern import to_eastern
from ..store.cache import cached_rows

RESULT_KNOWN_AFTER = timedelta(hours=4)


def _instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def history_as_of(store, cutoff, league_id="NBA", observations=None):
    """Finished games known by `cutoff`, in time order. `observations` (all games rows) can be passed
    in once and reused for a whole slate."""
    rows = observations if observations is not None else cached_rows(store, "games", {"league_id": league_id})
    latest = {}
    for row in rows:
        if _instant(row["observed_at"]) <= cutoff:
            current = latest.get(row["game_id"])
            if current is None or _instant(row["observed_at"]) >= _instant(current["observed_at"]):
                latest[row["game_id"]] = row
    out = [g for g in latest.values()
           if g["status"] == "final" and g["phase"] in COUNTED_PHASES
           and g["home_score"] is not None and g["away_score"] is not None and g["home_score"] != g["away_score"]
           and _instant(g["scheduled_at"]) + RESULT_KNOWN_AFTER <= cutoff]
    out.sort(key=lambda g: (_instant(g["scheduled_at"]), g["game_id"]))
    return out


def _latest_snapshot(store, team_id, cutoff, source):
    from ..sports.nba.availability import snapshot_rows
    checked_at, _, rows = snapshot_rows(store, team_id, cutoff, source)     # follows C11d "unchanged" markers
    return checked_at, rows


def _team_availability(store, game, team_id, cutoff):
    """Newest ESPN snapshot and newest official NBA report before the cutoff; for a player listed in
    both, the OFFICIAL status wins. Unlisted players stay unknown (never 'healthy')."""
    espn_at, espn_rows = _latest_snapshot(store, team_id, cutoff, "espn_unofficial")
    official_at, official_rows = _latest_snapshot(store, team_id, cutoff, "nba_official_report")
    merged = {r["player_id"]: {"player_id": r["player_id"], "status": r["status"], "detail": r["detail"],
                               "source": "espn_unofficial"} for r in espn_rows}
    for r in official_rows:
        merged[r["player_id"]] = {"player_id": r["player_id"], "status": r["status"], "detail": r["detail"],
                                  "source": "nba_official_report"}
    snapshot_at = max([t for t in (espn_at, official_at) if t], default=None)
    starters, kind, starters_at = [], None, None
    for status, label in (("starting", "confirmed"), ("projected_starting", "projected")):
        rows = [r for r in store.select("availability", {"game_id": game["game_id"], "team_id": team_id,
                                                         "status": status},
                                        order_by="observed_at", descending=True, limit=50)
                if _instant(r["observed_at"]) <= cutoff]
        if rows:
            starters_at = rows[0]["observed_at"]
            starters = sorted(r["player_id"] for r in rows if r["observed_at"] == starters_at)
            kind = label
            break
    return {"injury_snapshot_at": snapshot_at, "official_report_at": official_at,
            "injuries": sorted(merged.values(), key=lambda i: i["player_id"]),
            "starters": starters, "starters_kind": kind, "starters_at": starters_at}


def _rest_days(history, team_id, game):
    day = to_eastern(_instant(game["scheduled_at"])).date()
    previous = [g for g in history if team_id in (g["home_id"], g["away_id"])]
    if not previous:
        return None
    return (day - to_eastern(_instant(previous[-1]["scheduled_at"])).date()).days


PROP_STATS = {"pts": ("pts",), "reb": ("reb",), "ast": ("ast",), "fg3m": ("fg3m",), "pra": ("pts", "reb", "ast")}
EARLY_SEASON_GAMES = 10   # until each team has this many games, team ratings mostly reflect last season (C4a)
RECENT_GAMES = 10          # a player's history = his rows in his team's last N games known by the cutoff
ROTATION_GAMES = 5         # players who appeared for the team in its last N games are candidates


def _logs_by_game(log_rows, cutoff):
    latest = {}
    for row in log_rows or []:
        if _instant(row["observed_at"]) > cutoff:
            continue
        key = (row["game_id"], row["player_id"])
        if key not in latest or row["observed_at"] >= latest[key]["observed_at"]:
            latest[key] = row
    by_game = {}
    for row in latest.values():
        by_game.setdefault(row["game_id"], []).append(row)
    return by_game


def _stat_value(stats, stat):
    parts = [stats.get(k) for k in PROP_STATS[stat]]
    return None if any(v is None for v in parts) else sum(parts)


ROSTER_FRESH = timedelta(days=21)


def roster_as_of(players, cutoff):
    """{player_id: team_id} = who is on which team at `cutoff`: players rows whose latest observed team
    (daily roster pull or box score) was seen within ROSTER_FRESH before it. A row last seen AFTER the
    cutoff tells us nothing about then (no leak); one not seen for weeks = released / unsigned."""
    out = {}
    for p in players or []:
        seen = p.get("last_seen_at")
        if p.get("last_team_id") and seen and cutoff - ROSTER_FRESH <= _instant(seen) <= cutoff:
            out[p["player_id"]] = p["last_team_id"]
    return out


def player_histories(history, by_game, team_id, roster=None):
    """-> ({player_id: [ {game_id, minutes, did_not_play, stats{pts..pra}} ... newest last ]}, recent game ids)

    roster ({player_id: team_id} at the cutoff, see roster_as_of): if it lists this team, its players are
    exactly the candidates (moved / released players out); one with no rows for this team (trade,
    signing) uses his own last games for his previous team. Without it: the team's recent sheets."""
    team_games = [g["game_id"] for g in history if team_id in (g["home_id"], g["away_id"])][-RECENT_GAMES:]
    rotation = {r["player_id"] for gid in team_games[-ROTATION_GAMES:] for r in by_game.get(gid, [])
                if r["team_id"] == team_id}
    current = {pid for pid, t in (roster or {}).items() if t == team_id}
    if current:
        rotation = current            # the team's roster is known: exactly its players (moved/released ones out)
    players = {}
    for gid in team_games:
        rows = {r["player_id"]: r for r in by_game.get(gid, []) if r["team_id"] == team_id}
        for pid in rotation:
            r = rows.get(pid)
            if r is None:
                continue          # not on the team's sheet that night (trade, not signed yet): not a data point
            players.setdefault(pid, []).append(_history_row(gid, r))
    newcomers = rotation - set(players)
    if newcomers:
        own = {}
        for g in reversed(history):
            for r in by_game.get(g["game_id"], []):
                if r["player_id"] in newcomers and len(own.setdefault(r["player_id"], [])) < RECENT_GAMES:
                    own[r["player_id"]].append(_history_row(g["game_id"], r))
            if all(len(own.get(pid, [])) >= RECENT_GAMES for pid in newcomers):
                break
        for pid, rows in own.items():
            players[pid] = list(reversed(rows))
    return players, team_games


def _history_row(game_id, r):
    minutes = None if r["minutes_seconds"] is None else r["minutes_seconds"] / 60
    return {"game_id": game_id, "did_not_play": bool(r["did_not_play"]), "minutes": minutes,
            "starter": r.get("starter"), "fg3a": (r["stats"] or {}).get("fg3a"),
            "stats": {stat: _stat_value(r["stats"] or {}, stat) for stat in PROP_STATS}}


LONG_GAMES = 40


def player_long_rates(history, by_game, player_ids):
    """C5b: each player's totals over his last LONG_GAMES played games before the cutoff (any team):
    {player_id: {"minutes": m, "pts": x, "reb": .., "ast": .., "fg3m": .., "pra": ..}}. A stat missing in a
    game leaves that game out of that stat (missing is not zero)."""
    wanted, out, count = set(player_ids), {}, {}
    for g in reversed(history):
        for r in by_game.get(g["game_id"], []):
            pid = r["player_id"]
            if pid not in wanted or r["did_not_play"] or not r["minutes_seconds"] or count.get(pid, 0) >= LONG_GAMES:
                continue
            count[pid] = count.get(pid, 0) + 1
            entry = out.setdefault(pid, {"minutes": 0.0, "games": 0, "_stat_minutes": {}})
            entry["games"] += 1
            minutes = r["minutes_seconds"] / 60
            entry["minutes"] += minutes
            for stat in PROP_STATS:
                v = _stat_value(r["stats"] or {}, stat)
                if v is not None:
                    entry[stat] = entry.get(stat, 0.0) + v
                    entry["_stat_minutes"][stat] = entry["_stat_minutes"].get(stat, 0.0) + minutes
            st = r["stats"] or {}
            if st.get("fg3a") is not None and st.get("fg3m") is not None:      # C19b: his own long-run 3P%
                entry["fg3a_long"] = entry.get("fg3a_long", 0.0) + st["fg3a"]
                entry["fg3m_long"] = entry.get("fg3m_long", 0.0) + st["fg3m"]
        if wanted and all(count.get(p, 0) >= LONG_GAMES for p in wanted):
            break
    for entry in out.values():                    # per-stat minutes: a stat known in fewer games uses its own
        sm = entry.pop("_stat_minutes")
        for stat in PROP_STATS:
            if stat in entry and sm.get(stat) and sm[stat] < entry["minutes"]:
                entry[stat] = entry[stat] * entry["minutes"] / sm[stat]
    return out


def prop_priors(history, by_game):
    """League per-minute rates from games known by the cutoff (played rows with minutes and the stat)."""
    totals = {stat: [0.0, 0.0] for stat in PROP_STATS}
    for g in history[-600:]:
        for r in by_game.get(g["game_id"], []):
            if r["did_not_play"] or not r["minutes_seconds"]:
                continue
            for stat in PROP_STATS:
                v = _stat_value(r["stats"] or {}, stat)
                if v is not None:
                    totals[stat][0] += v
                    totals[stat][1] += r["minutes_seconds"] / 60
    return {stat: (t[0] / t[1] if t[1] else None) for stat, t in totals.items()}


ALLOWED_GAMES = 15         # C20: what a team allows = its last N games known by the cutoff
ALLOWED_MIN_GAMES = 5
LEAGUE_ALLOWED_GAMES = 600


def _allowed_per_game(history, by_game):
    """-> [(defending team_id, {stat: what the other side's players produced})] in time order; a game where any
    stat is missing for that side is left out (missing is not zero)."""
    out = []
    for g in history:
        totals = {}
        for r in by_game.get(g["game_id"], []):
            if r["did_not_play"] or not r["minutes_seconds"]:
                continue
            side = totals.setdefault(r["team_id"], {s: 0.0 for s in PROP_STATS})
            for stat in PROP_STATS:
                v = _stat_value(r["stats"] or {}, stat)
                if v is None or side.get(stat) is None:
                    side[stat] = None
                else:
                    side[stat] += v
        for attacker, defender in ((g["home_id"], g["away_id"]), (g["away_id"], g["home_id"])):
            t = totals.get(attacker)
            if t and all(v is not None for v in t.values()):
                out.append((defender, t))
    return out


def allowed_ratios(history, by_game, team_ids):
    """C20: {team_id: {stat: allowed per game over its last ALLOWED_GAMES / league average, "games": n}} for
    teams with at least ALLOWED_MIN_GAMES known games (others left out = unknown, never 1.0 by default)."""
    rows = _allowed_per_game(history[-LEAGUE_ALLOWED_GAMES:], by_game)
    if not rows:
        return {}
    league = {stat: sum(t[stat] for _, t in rows) / len(rows) for stat in PROP_STATS}
    out = {}
    for team_id in team_ids:
        own = [t for d, t in rows if d == team_id][-ALLOWED_GAMES:]
        if len(own) < ALLOWED_MIN_GAMES:
            continue
        out[team_id] = {stat: round(sum(t[stat] for t in own) / len(own) / league[stat], 4)
                        for stat in PROP_STATS if league[stat]}
        out[team_id]["games"] = len(own)
    return out


def game_packet(store, game, cutoff, observations=None, log_rows=None, players=None):
    """-> the packet every model receives for `game` at `cutoff` (aware datetime).
    observations / log_rows / players: games, player_game_logs and players rows loaded once for a whole slate."""
    if cutoff >= _instant(game["scheduled_at"]):
        raise ValueError("cutoff must be before tip-off (BEFORE-slot forecasts only)")
    history = history_as_of(store, cutoff, game["league_id"], observations)
    if log_rows is None:
        log_rows = league_log_rows(store, game["league_id"])
    packet = {"game_id": game["game_id"], "league_id": game["league_id"], "season": game["season"],
              "phase": game["phase"], "scheduled_at": game["scheduled_at"], "home_id": game["home_id"],
              "away_id": game["away_id"], "neutral_site": game.get("neutral_site"), "cutoff": cutoff.isoformat(),
              "history": history, "boxes": team_boxes(store, rows=log_rows, cutoff=cutoff),
              "availability": {}, "rest_days": {}, "missing": []}
    for side in ("home", "away"):
        team_id = game[f"{side}_id"]
        info = _team_availability(store, game, team_id, cutoff)
        packet["availability"][team_id] = info
        packet["rest_days"][team_id] = _rest_days(history, team_id, game)
        if info["injury_snapshot_at"] is None:
            packet["missing"].append(f"{side}: no injury snapshot before cutoff")
        if info["starters_kind"] is None:
            packet["missing"].append(f"{side}: starters unknown")
        elif info["starters_kind"] == "projected":
            packet["missing"].append(f"{side}: starters projected, not confirmed")
        played = sum(1 for g in history if g.get("season") == game["season"] and team_id in (g["home_id"], g["away_id"]))
        if played < EARLY_SEASON_GAMES:
            packet["missing"].append(f"{side}: early season ({played} games this season; team rating mostly last season's)")
        if packet["rest_days"][team_id] is None:
            packet["missing"].append(f"{side}: no previous game (rest unknown)")
    by_game = _logs_by_game(log_rows, cutoff)
    if players is None:
        players = store.select_all("players", {"league_id": game["league_id"]}, order_by="player_id")
    roster = roster_as_of(players, cutoff)
    packet["players"], packet["team_recent_games"] = {}, {}
    for side in ("home", "away"):
        team_id = game[f"{side}_id"]
        packet["players"][team_id], packet["team_recent_games"][team_id] = player_histories(history, by_game, team_id,
                                                                                            roster)
        if not any(t == team_id for t in roster.values()):
            packet["missing"].append(f"{side}: no current roster known (props use last team sheets)")
    packet["prop_priors"] = prop_priors(history, by_game)
    packet["player_long"] = player_long_rates(history, by_game, {p for t in packet["players"].values() for p in t})
    packet["allowed"] = allowed_ratios(history, by_game, (game["home_id"], game["away_id"]))     # C20
    # C4: points lost to missing rotation players (past games from box scores, this game from Out/Doubtful)
    rosters = {}
    for pid, t in roster.items():
        rosters.setdefault(t, set()).add(pid)
    packet["absences"] = missing_players(history, by_game, {"game": game, "out": out_players(packet["availability"]),
                                                            "roster": rosters})
    # C4a: summer roster change at each team's first game of a season (incl. this game for a team's opener)
    packet["season_changes"] = season_changes(history, by_game, {"game": game, "roster": rosters})
    lost = {t: packet["absences"].get((game["game_id"], t)) for t in (game["home_id"], game["away_id"])}
    packet["missing_players"] = {t: v for t, v in lost.items() if v and v["players"]}
    if not history:
        packet["missing"].append("no finished games known before cutoff")
    return packet
