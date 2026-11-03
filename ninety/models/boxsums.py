"""Team box-score totals per game, built from stored player lines.

possessions ~ FGA - OREB + TOV + 0.44 x FTA  (the standard estimate)

If any player who played has a missing count, that team's box for that game is
marked unavailable (None). It is never filled with zeros: a model must then fall
back to something it knows (points), not pretend the missing stats were 0.
"""
from ..store.cache import cached_rows

NEEDED = ("pts", "fga", "fta", "oreb", "tov")
MIN_LINES = 8      # an ESPN NBA box lists every active player (13+, DNPs included); fewer = partial feed

def league_log_rows(store, league_id="NBA"):
    """player_game_logs for one league only, read team by team (uses the team_id index).
    Never read the whole table: it also holds every soccer line and times out on Supabase."""
    rows = []
    for team in store.select_all("teams", {"league_id": league_id}, order_by="team_id"):
        rows += cached_rows(store, "player_game_logs", {"team_id": team["team_id"]})
    rows.sort(key=lambda r: r["observed_at"])
    return rows


def team_boxes(store, league_id="NBA", rows=None, cutoff=None):
    """-> {(game_id, team_id): {"pts", "fga", "fta", "oreb", "tov", "possessions"} or None}

    rows: player_game_logs already loaded (reuse for a whole slate); cutoff: ignore lines
    observed after it, so a forecast never sees a box score (or correction) from later."""
    from datetime import datetime
    rows = rows if rows is not None else league_log_rows(store, league_id)
    latest = {}
    for row in sorted(rows, key=lambda r: r["observed_at"]):
        if cutoff is not None and datetime.fromisoformat(row["observed_at"].replace("Z", "+00:00")) > cutoff:
            continue
        latest[(row["game_id"], row["player_id"])] = row          # newest observation wins
    boxes, broken, threes, threes_unknown, lines = {}, set(), {}, set(), {}
    for (game_id, _), row in latest.items():
        key = (game_id, row["team_id"])
        lines[key] = lines.get(key, 0) + 1
        if row["did_not_play"]:
            boxes.setdefault(key, {k: 0 for k in NEEDED})
            continue
        stats = row["stats"] or {}
        if any(stats.get(k) is None for k in NEEDED):
            broken.add(key)
            continue
        box = boxes.setdefault(key, {k: 0 for k in NEEDED})
        for k in NEEDED:
            box[k] += stats[k]
        if stats.get("fg3a") is None or stats.get("fg3m") is None:       # C19: optional, never breaks a box
            threes_unknown.add(key)
        else:
            t = threes.setdefault(key, [0, 0])
            t[0] += stats["fg3a"]
            t[1] += stats["fg3m"]
    out = {}
    for key, box in boxes.items():
        if key in broken or lines[key] < MIN_LINES:     # a partial feed is unknown, never a small box (AUDIT-3 F12)
            out[key] = None
        else:
            out[key] = {**box, "possessions": box["fga"] - box["oreb"] + box["tov"] + 0.44 * box["fta"]}
            if key in threes and key not in threes_unknown:
                out[key]["fg3a"], out[key]["fg3m"] = threes[key]
    for key in broken - set(out):
        out[key] = None
    return out
