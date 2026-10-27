"""As-of input packet for one soccer match (same contract as features/nba.py).

history: finished matches of ALL six competitions whose result was known by the cutoff
(kickoff + 3 hours <= cutoff), latest observation made at or before the cutoff, with a known
90-minute score. One shared history is what lets Champions League matches link the leagues.
"""
from datetime import datetime, timedelta
from ..models.soccer import regulation
from ..store.cache import cached_rows

COMPETITIONS = ("EPL", "LALIGA", "LIGUE1", "BUNDESLIGA", "MLS", "UCL", "UEL", "UECL",
                # history-only leagues: rate Champions League clubs from other countries (P10.10)
                "SERIEA", "PRIMEIRA", "EREDIVISIE", "BELPRO", "SUPERLIG", "AUTBL", "SCOPREM", "GRESL", "ELITESERIEN")
RESULT_KNOWN_AFTER = timedelta(hours=3)
FEW_MATCHES = 10      # below this a club's rating is mostly the starting guess


def _instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def all_observations(store):
    rows = []
    for comp in COMPETITIONS:
        rows += cached_rows(store, "games", {"league_id": comp})
    return rows


def history_as_of(observations, cutoff):
    latest = {}
    for row in observations:
        if _instant(row["observed_at"]) <= cutoff:
            current = latest.get(row["game_id"])
            if current is None or row["observed_at"] >= current["observed_at"]:
                latest[row["game_id"]] = row
    out = [g for g in latest.values() if g["status"] == "final" and regulation(g) is not None
           and _instant(g["scheduled_at"]) + RESULT_KNOWN_AFTER <= cutoff]
    out.sort(key=lambda g: (_instant(g["scheduled_at"]), g["game_id"]))
    return out


def game_packet(store, game, cutoff, observations=None):
    if cutoff >= _instant(game["scheduled_at"]):
        raise ValueError("cutoff must be before kickoff (BEFORE-slot forecasts only)")
    history = history_as_of(observations if observations is not None else all_observations(store), cutoff)
    played = {t: sum(1 for g in history if t in (g["home_id"], g["away_id"])) for t in (game["home_id"], game["away_id"])}
    missing = [f"{side}: few matches known ({played[t]}) - club outside our leagues or new; rating unreliable"
               for side, t in (("home", game["home_id"]), ("away", game["away_id"])) if played[t] < FEW_MATCHES]
    missing.append("lineups and injuries not used by this model yet")
    return {"game_id": game["game_id"], "league_id": game["league_id"], "season": game["season"],
            "phase": game["phase"], "scheduled_at": game["scheduled_at"], "home_id": game["home_id"],
            "away_id": game["away_id"], "neutral_site": game.get("neutral_site"), "cutoff": cutoff.isoformat(),
            "history": history, "matches_known": played, "missing": missing,
            "corners": corners_as_of(store, cutoff), "shots": shots_as_of(store, cutoff)}


def shots_from(rows):
    """team_game_stats rows -> {(game_id, team_id): shots on target}, newest observation per team-match (C8d)."""
    latest = {}
    for r in sorted(rows, key=lambda r: r["observed_at"]):
        v = (r.get("stats") or {}).get("shots_on_target")
        if v is not None:
            latest[(r["game_id"], r["team_id"])] = v
    return latest


def shots_as_of(store, cutoff=None):
    """Shots on target known by the cutoff (None = everything stored, for training)."""
    from ..sports.soccer.clubs import COMPETITIONS as SCORED
    rows = []
    for comp in SCORED:
        rows += [r for r in cached_rows(store, "team_game_stats", {"league_id": comp})
                 if cutoff is None or _instant(r["observed_at"]) <= cutoff]
    return shots_from(rows)


def corners_as_of(store, cutoff):
    """{game_id: {team_id: corners}} from team_game_stats observed by the cutoff (B12)."""
    from ..models.corners import corners_by_game
    from ..sports.soccer.clubs import COMPETITIONS as SCORED
    rows = []
    for comp in SCORED:
        rows += [r for r in cached_rows(store, "team_game_stats", {"league_id": comp}) if _instant(r["observed_at"]) <= cutoff]
    return corners_by_game(rows)
