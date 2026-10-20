"""Read finished games out of the brain for models.

`games` is append-only: each pull adds an observation. A model wants the latest
observation of each game, and only real results (final, both scores present,
regular season or playoffs; preseason is excluded because teams rest starters).
"""
from datetime import datetime
from ..store.cache import cached_rows

COUNTED_PHASES = ("regular", "postseason")


def _instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def latest_observations(store, league_id="NBA"):
    latest = {}
    for row in cached_rows(store, "games", {"league_id": league_id}):
        latest[row["game_id"]] = row          # ascending observed_at: the last one wins
    return list(latest.values())


def finished_games(store, league_id="NBA", through=None):
    """Finals in time order. `through` (aware datetime) drops games that start after it."""
    out = []
    for g in latest_observations(store, league_id):
        if g["status"] != "final" or g["phase"] not in COUNTED_PHASES:
            continue
        if g["home_score"] is None or g["away_score"] is None or g["home_score"] == g["away_score"]:
            continue
        if through is not None and _instant(g["scheduled_at"]) > through:
            continue
        out.append(g)
    out.sort(key=lambda g: (_instant(g["scheduled_at"]), g["game_id"]))
    return out
