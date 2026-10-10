"""Write Elo state into the brain: a `model_versions` row for the recipe, `ratings` rows per team-game.

as_of = tip-off + 4 hours: the earliest time we treat a game's result as known.
A forecast made at time T may only read ratings with as_of <= T, so a rating can
never leak a result into a forecast made before (or during) that game.

Row ids come from (version, team, game, rating), so re-running on the same games
writes nothing new. If an old score is corrected, the changed ratings get new rows
(nothing is overwritten); readers use the newest row for an as_of.
"""
from datetime import datetime, timedelta, timezone
import hashlib
from .elo import EloParams, replay
from .games import finished_games

RESULT_KNOWN_AFTER = timedelta(hours=4)


def version_row(params, league_id="NBA", training=None, metrics=None, status="challenger", trained_through=None):
    return {"version_id": params.version_id(league_id), "league_id": league_id, "kind": "elo",
            "params": params.as_dict(), "trained_through": trained_through,
            "training": training or {"note": "default recipe, not fitted"}, "metrics": metrics or {},
            "code_hash": None, "status": status}


def ensure_version(store, row):
    """Insert the recipe row once. Same version_id with different content is a store error (by design)."""
    existing = store.get("model_versions", {"version_id": row["version_id"]})
    if existing is None:
        store.insert("model_versions", row)
        return row
    return existing


def rating_rows(history, version_id, league_id="NBA"):
    rows = []
    for game, team_id, rating, played in history:
        as_of = (datetime.fromisoformat(game["scheduled_at"].replace("Z", "+00:00")) + RESULT_KNOWN_AFTER)
        rounded = round(rating, 6)
        key = f"{version_id}|{team_id}|{game['game_id']}|{rounded}"
        rows.append({"id": "rating:" + hashlib.sha256(key.encode()).hexdigest()[:32], "league_id": league_id,
                     "team_id": team_id, "as_of": as_of.astimezone(timezone.utc).isoformat(),
                     "model_version": version_id, "rating": rounded, "off_rating": None, "def_rating": None,
                     "pace": None, "games_played": played,
                     "extra": {"after_game": game["game_id"], "season": game["season"]}})
    return rows


def update(store, run, params=EloParams(), league_id="NBA"):
    """Replay every stored final and append any new rating rows. Returns (final ratings, predictions)."""
    games = finished_games(store, league_id)
    run.count("games_replayed", len(games))
    predictions, final, history = replay(games, params)
    version = ensure_version(store, version_row(params, league_id))
    rows = rating_rows(history, version["version_id"], league_id)
    written = 0
    for i in range(0, len(rows), 500):
        written += store.insert("ratings", rows[i:i + 500])
    run.count("ratings_new", written)
    run.count("ratings_unchanged", len(rows) - written)
    return final, predictions
