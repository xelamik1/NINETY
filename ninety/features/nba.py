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
from ..models.boxsums import team_boxes
from ..models.games import COUNTED_PHASES
from ..eastern import to_eastern

RESULT_KNOWN_AFTER = timedelta(hours=4)


def _instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def history_as_of(store, cutoff, league_id="NBA", observations=None):
    """Finished games known by `cutoff`, in time order. `observations` (all games rows) can be passed
    in once and reused for a whole slate."""
    rows = observations if observations is not None else store.select_all("games", {"league_id": league_id},
                                                                         order_by="observed_at")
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


def _team_availability(store, game, team_id, cutoff):
    markers = [m for m in store.select("availability", {"team_id": team_id, "status": "team_snapshot"},
                                       order_by="observed_at", descending=True, limit=30)
               if _instant(m["observed_at"]) <= cutoff]
    injuries, snapshot_at = [], None
    if markers:
        snapshot_at = markers[0]["observed_at"]
        injuries = [{"player_id": r["player_id"], "status": r["status"], "detail": r["detail"]}
                    for r in store.select("availability", {"team_id": team_id, "observed_at": snapshot_at}, limit=200)
                    if r["player_id"]]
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
    return {"injury_snapshot_at": snapshot_at, "injuries": injuries,
            "starters": starters, "starters_kind": kind, "starters_at": starters_at}


def _rest_days(history, team_id, game):
    day = to_eastern(_instant(game["scheduled_at"])).date()
    previous = [g for g in history if team_id in (g["home_id"], g["away_id"])]
    if not previous:
        return None
    return (day - to_eastern(_instant(previous[-1]["scheduled_at"])).date()).days


def game_packet(store, game, cutoff, observations=None, log_rows=None):
    """-> the packet every model receives for `game` at `cutoff` (aware datetime).
    observations / log_rows: games and player_game_logs rows loaded once for a whole slate."""
    if cutoff >= _instant(game["scheduled_at"]):
        raise ValueError("cutoff must be before tip-off (BEFORE-slot forecasts only)")
    history = history_as_of(store, cutoff, game["league_id"], observations)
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
        if packet["rest_days"][team_id] is None:
            packet["missing"].append(f"{side}: no previous game (rest unknown)")
    if not history:
        packet["missing"].append("no finished games known before cutoff")
    return packet
