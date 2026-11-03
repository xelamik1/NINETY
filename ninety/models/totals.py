"""NBA points model: expected total and expected margin for every game.

Each team carries three numbers, all as differences from the league average:
- offense: points it scores per 100 possessions,
- defense: points it ALLOWS per 100 possessions (higher = worse defense),
- pace: possessions per game.
Expected home points = possessions x (league rate + home offense + away defense + home edge) / 100,
and the same for the away team (minus the home edge). Possessions = league pace + both paces.

After each game the numbers move a step toward what happened (learning rates fitted
on past games), which works like an exponentially weighted, opponent-adjusted average.
If both teams' box scores are complete, the update uses real possessions; otherwise
it uses the points only and leaves pace alone (missing is not zero).
At a team's first game of a new season its numbers shrink toward average.

Like Elo, replay() is pure and each game's expectation is recorded before that game
is used, so nothing from the future leaks in.
"""
from dataclasses import asdict, dataclass
import hashlib
import json
import math
from ..eastern import to_eastern
from ..times import instant as _instant

START_RATE = 113.0     # points per 100 possessions, roughly the recent NBA level
START_PACE = 99.0      # possessions per team per game


@dataclass(frozen=True)
class TotalsParams:
    rate_lr: float = 0.06       # how far offense/defense move toward each new game
    pace_lr: float = 0.06
    league_lr: float = 0.01     # how fast the league averages drift
    carry_over: float = 0.7     # share of last season's team differences kept
    home_edge: float = 1.5      # points per 100 possessions, split +/- between the sides
    ot_adjust: bool = False     # C2: scale overtime games' possessions to 48 minutes before updating pace
                                # (off by default so versions trained before C2 behave exactly as before)
    injury_weight: float = 0.0  # C4: expected points drop by weight x points lost to missing players
                                # (0 = ignore absences, exactly the pre-C4 model)
    roster_weight: float = 0.0  # C4a: at a team's first game of a season, offense moves by weight x the
                                # summer change in its top-8 player value (0 = the pre-C4a model)
    luck_weight: float = 0.0    # C19: the scoring level learns from points with w x the three-point luck removed
                                # (luck = 3 x (threes made - attempts x LEAGUE_3P)); 0 = raw points
    early_boost: float = 0.0    # C18: learn team strength faster while a team's season is young: rate_lr x
    early_games: int = 20       # (1 + boost x (1 - games played this season / early_games)), fading to x1
    b2b_edge: float = 0.0       # C21: points of MARGIN a team loses on the 2nd night of a back-to-back (split
                                # +/- between the sides, so the expected total is unchanged); 0 = ignore rest

    def as_dict(self):
        d = asdict(self)
        if not d["luck_weight"]:
            del d["luck_weight"]                       # keeps pre-C19 version ids unchanged
        if not d["early_boost"]:
            del d["early_boost"], d["early_games"]     # keeps pre-C18 version ids (and frozen forecasts) unchanged
        if not d["b2b_edge"]:
            del d["b2b_edge"]                          # same for pre-C21 versions
        return d

    def version_id(self, league_id="NBA"):
        digest = hashlib.sha256(json.dumps(self.as_dict(), sort_keys=True).encode()).hexdigest()[:10]
        return f"totals-{league_id.lower()}-v1-{digest}"


LEAGUE_3P = 0.36                # NBA three-point percentage, 2024-26


def _luck(box):
    """Points from three-point shooting above (+) or below (-) a normal night; None when unknown."""
    if not box or box.get("fg3a") is None:
        return None
    return 3 * (box["fg3m"] - box["fg3a"] * LEAGUE_3P)


def replay(games, boxes, params=TotalsParams(), no_update=frozenset(), absences=None, season_changes=None):
    """games: finished games; boxes: {(game_id, team_id): box or None}. -> per-game expectations.
    no_update: game_ids predicted but not learned from (locked games while choosing settings).
    absences: {(game_id, team_id): {"points_lost": x}} from models/absences.py (C4); unknown = 0 lost."""
    absences = absences or {}
    season_changes = season_changes or {}
    ordered = sorted(games, key=lambda g: (_instant(g["scheduled_at"]), g["game_id"]))
    off, deff, pace, season_of, played, last_day = {}, {}, {}, {}, {}, {}
    league_rate, league_pace = START_RATE, START_PACE
    out, group_at, seen_rate, seen_pace = [], None, START_RATE, START_PACE
    for g in ordered:
        h, a = g["home_id"], g["away_id"]
        if g["scheduled_at"] != group_at:
            # games with the same tip time all see the league averages from BEFORE that time: one game's result
            # must not reach another game that was played simultaneously (AUDIT-3 F17)
            group_at, seen_rate, seen_pace = g["scheduled_at"], league_rate, league_pace
        for t in (h, a):
            if t in season_of and season_of[t] != g["season"]:
                off[t] = off.get(t, 0.0) * params.carry_over
                deff[t] = deff.get(t, 0.0) * params.carry_over
                pace[t] = pace.get(t, 0.0) * params.carry_over
                played[t] = 0
                if params.roster_weight:
                    change = (season_changes.get((t, g["season"])) or {}).get("delta") or 0.0
                    off[t] += params.roster_weight * change * 100 / seen_pace       # points/game -> per 100 poss
            season_of[t] = g["season"]
        boost = {t: 1.0 + params.early_boost * max(0.0, 1.0 - played.get(t, 0) / params.early_games)
                 for t in (h, a)} if params.early_boost else {h: 1.0, a: 1.0}
        edge = 0.0 if g.get("neutral_site") else params.home_edge / 2
        poss = seen_pace + pace.get(h, 0.0) + pace.get(a, 0.0)
        rate_h = seen_rate + off.get(h, 0.0) + deff.get(a, 0.0) + edge
        rate_a = seen_rate + off.get(a, 0.0) + deff.get(h, 0.0) - edge
        if params.injury_weight:
            # missing players: fewer expected points; ratings then learn from this adjusted expectation,
            # so a game played without a star doesn't drag the team's rating down
            lost_h = (absences.get((g["game_id"], h)) or {}).get("points_lost") or 0.0
            lost_a = (absences.get((g["game_id"], a)) or {}).get("points_lost") or 0.0
            rate_h -= 100 * params.injury_weight * lost_h / max(poss, 1.0)
            rate_a -= 100 * params.injury_weight * lost_a / max(poss, 1.0)
        if params.b2b_edge:
            # C21: the second night of a back-to-back (US Eastern calendar days) costs margin, not total; the
            # ratings then learn from this adjusted expectation, so a tired night doesn't drag them down
            day = to_eastern(_instant(g["scheduled_at"])).date()
            tired = {t: last_day.get(t) is not None and (day - last_day[t]).days == 1 for t in (h, a)}
            shift = 100 * params.b2b_edge / 2 * (int(tired[a]) - int(tired[h])) / max(poss, 1.0)
            rate_h += shift
            rate_a -= shift
            last_day[h] = last_day[a] = day
        exp_h, exp_a = poss * rate_h / 100, poss * rate_a / 100
        box_h, box_a = boxes.get((g["game_id"], h)), boxes.get((g["game_id"], a))
        with_box = box_h is not None and box_a is not None
        out.append({"game_id": g["game_id"], "scheduled_at": g["scheduled_at"], "season": g["season"],
                    "exp_home": exp_h, "exp_away": exp_a, "exp_total": exp_h + exp_a, "exp_margin": exp_h - exp_a,
                    "total": g["home_score"] + g["away_score"], "margin": g["home_score"] - g["away_score"],
                    "possessions_known": with_box})
        if g["game_id"] in no_update:
            continue
        for t in (h, a):
            played[t] = played.get(t, 0) + 1
        if with_box:
            actual_poss = (box_h["possessions"] + box_a["possessions"]) / 2
        else:
            actual_poss = poss          # unknown: keep our own expectation, so pace isn't moved
        actual_poss = max(actual_poss, 1.0)
        got_h = 100 * g["home_score"] / actual_poss
        got_a = 100 * g["away_score"] / actual_poss
        err_h, err_a = got_h - rate_h, got_a - rate_a
        off[h] = off.get(h, 0.0) + params.rate_lr * err_h
        deff[a] = deff.get(a, 0.0) + params.rate_lr * err_h
        off[a] = off.get(a, 0.0) + params.rate_lr * err_a
        deff[h] = deff.get(h, 0.0) + params.rate_lr * err_a
        if params.luck_weight and _luck(box_h) is not None and _luck(box_a) is not None:
            # C19: a hot or cold three-point night says little about how high-scoring these teams' games will
            # be, so the SCORING LEVEL (offense plus defense) learns from luck-adjusted points; team STRENGTH
            # (offense minus defense) keeps raw points (shooting is partly real skill: adjusting it hurt margins)
            shift = -params.rate_lr * params.luck_weight * 100 * (_luck(box_h) + _luck(box_a)) / actual_poss / 2
            for t in (h, a):
                off[t] += shift
                deff[t] += shift
        if params.early_boost:
            # C18: extra early-season learning for team STRENGTH (offense minus defense) only; the scoring
            # level (offense plus defense, what totals depend on) keeps its normal speed
            for t, own, other in ((h, err_h, err_a), (a, err_a, err_h)):
                extra = params.rate_lr * (boost[t] - 1.0) * (own - other) / 2
                off[t] += extra
                deff[t] -= extra
        if with_box:
            pace_poss = actual_poss
            if params.ot_adjust:
                minutes = 48 + 5 * max(0, (g.get("period") or 4) - 4)       # each overtime adds 5 minutes
                pace_poss = actual_poss * 48 / minutes
            err_p = pace_poss - poss
            pace[h] = pace.get(h, 0.0) + params.pace_lr * err_p / 2        # pace already learns fast: no boost
            pace[a] = pace.get(a, 0.0) + params.pace_lr * err_p / 2
            league_pace += params.league_lr * err_p
        league_rate += params.league_lr * ((got_h + got_a) / 2 - league_rate)
    return out


def crps_normal(x, mu, sigma):
    """Continuous ranked probability score of a Normal(mu, sigma) forecast for outcome x (lower = better).
    It is in points, and it rewards being both close and honestly uncertain."""
    z = (x - mu) / sigma
    pdf = math.exp(-z * z / 2) / math.sqrt(2 * math.pi)
    cdf = 0.5 * (1 + math.erf(z / math.sqrt(2)))
    return sigma * (z * (2 * cdf - 1) + 2 * pdf - 1 / math.sqrt(math.pi))


def score(rows, mu_key, actual_key, sigma):
    """MAE, mean bias (forecast minus actual) and CRPS for one target."""
    if not rows:
        return {"n": 0}
    errors = [r[mu_key] - r[actual_key] for r in rows]
    crps = [crps_normal(r[actual_key], r[mu_key], sigma) for r in rows]
    mean_crps = sum(crps) / len(crps)
    se = (sum((c - mean_crps) ** 2 for c in crps) / max(1, len(crps) - 1)) ** 0.5 / len(crps) ** 0.5
    return {"n": len(rows), "mae": round(sum(abs(e) for e in errors) / len(errors), 3),
            "bias": round(sum(errors) / len(errors), 3), "crps": round(mean_crps, 3), "crps_se": round(se, 3),
            "sigma": round(sigma, 3)}


def residual_sigma(rows, mu_key, actual_key):
    return (sum((r[actual_key] - r[mu_key]) ** 2 for r in rows) / max(1, len(rows) - 1)) ** 0.5
