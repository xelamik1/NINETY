"""NBA Elo: one rating per team, updated after every game (the "fast learning" speed).

What goes into a game's win probability (all known BEFORE tip-off):
- both teams' ratings after their previous games,
- home edge (none at a neutral site),
- a back-to-back penalty for a team that played the day before.
After the game, both ratings move by K x margin multiplier x (result - expected).
The margin multiplier (FiveThirtyEight's form) rewards bigger wins but shrinks
for favourites, so blowouts by strong teams don't inflate ratings.
At a team's first game of a new season its rating is pulled part-way back to the
league mean (rosters change over the summer).

replay() is a pure function: the same games and params always give the same
numbers, the input order doesn't matter, and each game's probability is recorded
before that game updates anything (no future information).
"""
from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib
import json
from ..eastern import to_eastern

START = 1500.0


@dataclass(frozen=True)
class EloParams:
    k: float = 20.0
    home_edge: float = 100.0
    carry_over: float = 0.75      # share of last season's distance from the mean that is kept
    mean: float = 1505.0
    b2b_penalty: float = 25.0     # rating points subtracted on the second night of a back-to-back
    mov: bool = True

    def as_dict(self):
        return asdict(self)

    def version_id(self, league_id="NBA"):
        digest = hashlib.sha256(json.dumps(self.as_dict(), sort_keys=True).encode()).hexdigest()[:10]
        return f"elo-{league_id.lower()}-v1-{digest}"


def win_probability(diff):
    """Elo points (home minus away, adjustments included) -> home win probability."""
    return 1.0 / (1.0 + 10 ** (-diff / 400.0))


def mov_multiplier(margin, winner_diff):
    """margin = winning margin (>0); winner_diff = winner's adjusted rating minus loser's."""
    return ((abs(margin) + 3) ** 0.8) / (7.5 + 0.006 * winner_diff)


def _instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _game_day(game):
    return to_eastern(_instant(game["scheduled_at"])).date()


def replay(games, params=EloParams(), no_update=frozenset()):
    """Finished games -> (per-game predictions, final ratings, rating history).

    no_update: game_ids that are predicted but whose results do NOT move ratings.
    The trainer uses this for locked games while choosing settings, so locked
    results can't influence the choice even indirectly through later ratings.

    predictions: one dict per game with the pregame home win probability.
    history: (game, team_id, rating after that game, games played) for every team-game.
    """
    ordered = sorted(games, key=lambda g: (_instant(g["scheduled_at"]), g["game_id"]))
    rating, season_of, last_day, played = {}, {}, {}, {}
    predictions, history = [], []
    for g in ordered:
        day = _game_day(g)
        pre, rest = {}, {}
        for side in ("home", "away"):
            team = g[f"{side}_id"]
            r = rating.get(team, START)
            if team in season_of and season_of[team] != g["season"]:
                r = params.mean + params.carry_over * (r - params.mean)
            season_of[team] = g["season"]
            rating[team] = r
            prev = last_day.get(team)
            rest[side] = (day - prev).days if prev is not None else None
            pre[side] = r
        b2b = {side: rest[side] == 1 for side in ("home", "away")}
        home_edge = 0.0 if g.get("neutral_site") else params.home_edge
        diff = (pre["home"] + home_edge - (params.b2b_penalty if b2b["home"] else 0)
                - pre["away"] + (params.b2b_penalty if b2b["away"] else 0))
        p_home = win_probability(diff)
        home_won = g["home_score"] > g["away_score"]
        predictions.append({"game_id": g["game_id"], "scheduled_at": g["scheduled_at"], "season": g["season"],
                            "phase": g["phase"], "home_id": g["home_id"], "away_id": g["away_id"],
                            "home_pre": pre["home"], "away_pre": pre["away"], "diff": diff, "p_home": p_home,
                            "home_rest_days": rest["home"], "away_rest_days": rest["away"],
                            "home_won": home_won, "margin": g["home_score"] - g["away_score"]})
        margin = g["home_score"] - g["away_score"]
        if g["game_id"] in no_update:
            for side in ("home", "away"):
                team = g[f"{side}_id"]
                last_day[team] = day
                played[team] = played.get(team, 0) + 1
                history.append((g, team, rating[team], played[team]))
            continue
        multiplier = mov_multiplier(margin, diff if home_won else -diff) if params.mov else 1.0
        delta = params.k * multiplier * ((1.0 if home_won else 0.0) - p_home)
        rating[g["home_id"]] = pre["home"] + delta
        rating[g["away_id"]] = pre["away"] - delta
        for side in ("home", "away"):
            team = g[f"{side}_id"]
            last_day[team] = day
            played[team] = played.get(team, 0) + 1
            history.append((g, team, rating[team], played[team]))
    return predictions, dict(rating), history
