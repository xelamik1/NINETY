"""Baseline soccer goal model (roadmap B8; the proper Dixon-Coles model is C8).

Expected goals for a match:
    home = exp(base[competition] + home_edge + attack[home] - defence[away])
    away = exp(base[competition]             + attack[away] - defence[home])
After each match every number moves a small step toward what happened (an online Poisson
fit, like an exponentially weighted average). Clubs share ONE rating across competitions,
so Champions League games connect the leagues. At a club's first game of a new season its
ratings shrink toward average (transfers, promotion). Only 90-minute scores are used:
extra time and penalties are a different game state and markets settle on 90 minutes.

replay() is pure and each match's expectation is recorded before that match is learned from.
The score grid treats home and away goals as independent Poisson counts (no low-score
correction yet) and gives 1X2, totals, both-teams-to-score and spreads from the same numbers.
"""
from dataclasses import asdict, dataclass
import hashlib
import json
import math
from .outputs import ScoreDistribution
from ..times import instant as _instant

START_BASE = math.log(1.35)        # ~1.35 goals per team per match before any data
# League strength (log goals): only matters when clubs from DIFFERENT leagues meet (Champions League).
# Starting guesses; every cross-league match then moves them (learned, like everything else).
LEAGUE_STRENGTH_PRIOR = {"EPL": 0.30, "LALIGA": 0.25, "SERIEA": 0.25, "BUNDESLIGA": 0.20, "LIGUE1": 0.15,
                         "PRIMEIRA": 0.05, "EREDIVISIE": 0.0, "BELPRO": -0.05, "SUPERLIG": -0.05, "AUTBL": -0.15,
                         "SCOPREM": -0.15, "GRESL": -0.15, "ELITESERIEN": -0.30, "MLS": -0.20}
UNKNOWN_LEAGUE = -0.20             # a club we've only seen in the Champions League (league not covered)
CUP_COMPETITIONS = ("UCL", "UEL", "UECL")


@dataclass(frozen=True)
class SoccerParams:
    lr: float = 0.04
    base_lr: float = 0.01
    league_lr: float = 0.02
    home_edge: float = 0.20        # log scale: ~22% more goals at home
    carry_over: float = 0.7
    strength_scale: float = 1.0    # C8b: forecast uses k x (attack - defence + league gap); learning uses the
                                   # full gap, so k < 1 pulls extreme forecasts in without slowing the ratings
    goal_size: float = 0.0         # C8c: 0 = Poisson goal counts; > 0 = negative binomial with this size
                                   # (variance = mean + mean^2 / size): more blowouts / goal-fests than Poisson
    xg_weight: float = 0.0         # C8d: ratings learn from (1 - w) x goals + w x GOALS_PER_SOT x shots on target
    lineup_weight: float = 0.0     # C16: strength shift per unit of regulars missing from the starting XI
                                   # (xi share 1 = usual XI, 0.8 = a fifth of the usual minutes missing)

    def as_dict(self):
        d = asdict(self)
        if d["strength_scale"] == 1.0:
            del d["strength_scale"]       # keeps pre-C8b version ids (and frozen forecast ids) unchanged
        if not d["goal_size"]:
            del d["goal_size"]            # same for pre-C8c versions
        if not d["lineup_weight"]:
            del d["lineup_weight"]        # same for pre-C16 versions
        if not d["xg_weight"]:
            del d["xg_weight"]            # same for pre-C8d versions
        return d

    def version_id(self):
        digest = hashlib.sha256(json.dumps(self.as_dict(), sort_keys=True).encode()).hexdigest()[:10]
        return f"soccer-poisson-v1-{digest}"


def regulation(game):
    """90-minute score -> (home, away) or None if unknown."""
    raw = game.get("raw") or {}
    reg = raw.get("regulation_score")
    if reg and reg[0] is not None and reg[1] is not None:
        return int(reg[0]), int(reg[1])
    if not raw.get("extra_time") and game.get("home_score") is not None and game.get("away_score") is not None:
        return int(game["home_score"]), int(game["away_score"])
    return None


GOALS_PER_SOT = 0.329        # measured: 13,000+ team-matches, 6 competitions 2024-26


def replay(games, params=SoccerParams(), no_update=frozenset(), lineups=None, shots=None):
    """-> per-match expectations (home_exp, away_exp), recorded before each match updates anything.
    no_update: game_ids that are predicted but never learned from (the trainer's locked block).
    lineups: {game_id: {team_id: xi_share}} (C16, features/soccer_lineup.py); missing = no adjustment."""
    lineups = lineups or {}
    shots = shots or {}           # C8d: {(game_id, team_id): shots on target}; missing = learn from goals only
    ordered = sorted(games, key=lambda g: (_instant(g["scheduled_at"]), g["game_id"]))
    att, dfn, season_of, season_src, base = {}, {}, {}, {}, {}
    league_of, strength = {}, dict(LEAGUE_STRENGTH_PRIOR)
    out, group_at, seen_base, seen_strength = [], None, {}, strength
    for g in ordered:
        h, a, comp = g["home_id"], g["away_id"], g["league_id"]
        if g["scheduled_at"] != group_at:
            # simultaneous kick-offs all see the competition level and league strengths from BEFORE that time
            # (AUDIT-3 F17): one match's goals must not reach another match played at the same moment
            group_at, seen_base, seen_strength = g["scheduled_at"], dict(base), dict(strength)
        if comp not in CUP_COMPETITIONS:
            league_of[h] = league_of[a] = comp           # a club's league = its latest domestic competition
        cup = comp in CUP_COMPETITIONS
        for t in (h, a):
            # a club's season is its DOMESTIC league's: a calendar-year league ("2026") and a European cup
            # ("2026-27") alternating must not look like a new season each time (AUDIT-3 F20). Cup labels
            # count only for a club with no domestic match yet; its first domestic label then just takes over.
            if cup and season_src.get(t) == "domestic":
                continue
            if t in season_of and season_of[t] != g["season"] and not (season_src[t] == "cup" and not cup):
                att[t] = att.get(t, 0.0) * params.carry_over
                dfn[t] = dfn.get(t, 0.0) * params.carry_over
            season_of[t], season_src[t] = g["season"], "cup" if cup else "domestic"
        b = seen_base.get(comp, START_BASE)
        edge = 0.0 if g.get("neutral_site") else params.home_edge
        lh, la = league_of.get(h), league_of.get(a)
        cross = lh != la or lh is None
        s_h = seen_strength.get(lh, UNKNOWN_LEAGUE) if cross else 0.0
        s_a = seen_strength.get(la, UNKNOWN_LEAGUE) if cross else 0.0
        gap_h = att.get(h, 0.0) - dfn.get(a, 0.0) + s_h - s_a
        gap_a = att.get(a, 0.0) - dfn.get(h, 0.0) + s_a - s_h
        if params.lineup_weight:                         # C16: a weakened XI attacks less and concedes more
            shares = lineups.get(g["game_id"]) or {}
            d_h = params.lineup_weight * (shares[h] - 1.0) if shares.get(h) is not None else 0.0
            d_a = params.lineup_weight * (shares[a] - 1.0) if shares.get(a) is not None else 0.0
            gap_h += d_h - d_a
            gap_a += d_a - d_h
        lam_h, lam_a = math.exp(b + edge + gap_h), math.exp(b + gap_a)       # what the ratings learn from
        k = params.strength_scale                                              # C8b: shrink only the FORECAST
        out_h, out_a = math.exp(b + edge + k * gap_h), math.exp(b + k * gap_a)
        score = regulation(g)
        out.append({"game_id": g["game_id"], "home_exp": out_h, "away_exp": out_a, "score": score})
        if score is None or g.get("status") != "final" or g["game_id"] in no_update:
            continue
        gh, ga = score
        if params.xg_weight and (g["game_id"], h) in shots and (g["game_id"], a) in shots:
            # shots on target say more about strength than the few goals a match produces
            w = params.xg_weight
            gh = (1 - w) * gh + w * GOALS_PER_SOT * shots[(g["game_id"], h)]
            ga = (1 - w) * ga + w * GOALS_PER_SOT * shots[(g["game_id"], a)]
        att[h] = att.get(h, 0.0) + params.lr * (gh - lam_h)
        dfn[a] = dfn.get(a, 0.0) - params.lr * (gh - lam_h)
        att[a] = att.get(a, 0.0) + params.lr * (ga - lam_a)
        dfn[h] = dfn.get(h, 0.0) - params.lr * (ga - lam_a)
        base[comp] = base.get(comp, START_BASE) + params.base_lr * ((gh + ga) / 2 - (lam_h + lam_a) / 2)
        if cross and lh and la:                          # learn league strength only from cross-league games
            surprise = (gh - lam_h) - (ga - lam_a)
            strength[lh] = strength.get(lh, UNKNOWN_LEAGUE) + params.league_lr * surprise
            strength[la] = strength.get(la, UNKNOWN_LEAGUE) - params.league_lr * surprise
    return out


def _poisson(lam, n):
    p = [math.exp(-lam)]
    for k in range(1, n + 1):
        p.append(p[-1] * lam / k)
    return p


def goal_pmf(lam, n, size=0.0):
    """P(goals = 0..n): Poisson when size <= 0, else negative binomial (same mean, wider tails)."""
    if not size or size <= 0:
        return _poisson(lam, n)
    p = size / (size + lam)
    out = [p ** size]
    for k in range(1, n + 1):
        out.append(out[-1] * (k - 1 + size) / k * (1 - p))
    return out


def outcome_probs(home_exp, away_exp, max_goals=10, size=0.0):
    """Fast (home win, draw, away win, both score, over 2.5) from two goal-count means; same normalisation
    as SoccerGrid (goals 0..max_goals), without building every cell. Used by the trainer."""
    ph, pa = goal_pmf(home_exp, max_goals, size), goal_pmf(away_exp, max_goals, size)
    norm = sum(ph) * sum(pa)
    cum_a = []
    running = 0.0
    for p in pa:
        running += p
        cum_a.append(running)
    home = sum(ph[i] * cum_a[i - 1] for i in range(1, max_goals + 1))
    draw = sum(ph[i] * pa[i] for i in range(max_goals + 1))
    btts = (sum(ph) - ph[0]) * (sum(pa) - pa[0])
    under = sum(ph[i] * pa[j] for i in range(3) for j in range(3 - i))       # total 0, 1 or 2
    return home / norm, draw / norm, 1 - (home + draw) / norm, btts / norm, 1 - under / norm


class SoccerGrid:
    """P(home goals = i, away goals = j) for 0..MAX, normalised."""
    MAX = 10

    def __init__(self, home_exp, away_exp, size=0.0):
        ph, pa = goal_pmf(home_exp, self.MAX, size), goal_pmf(away_exp, self.MAX, size)
        cells = {(i, j): ph[i] * pa[j] for i in range(self.MAX + 1) for j in range(self.MAX + 1)}
        norm = sum(cells.values())
        self.cells = {k: v / norm for k, v in cells.items()}

    def one_x_two(self):
        home = sum(p for (i, j), p in self.cells.items() if i > j)
        draw = sum(p for (i, j), p in self.cells.items() if i == j)
        return home, draw, 1.0 - home - draw

    def total(self, line):
        over = sum(p for (i, j), p in self.cells.items() if i + j > line)
        push = sum(p for (i, j), p in self.cells.items() if i + j == line)
        return over, 1.0 - over - push, push

    def btts(self):
        return sum(p for (i, j), p in self.cells.items() if i > 0 and j > 0)

    def spread(self, side, line):
        """side home/away at handicap `line` (e.g. -1.5 = must win by 2+) -> (cover, lose, push)."""
        sign = 1 if side == "home" else -1
        cover = sum(p for (i, j), p in self.cells.items() if sign * (i - j) + line > 0)
        push = sum(p for (i, j), p in self.cells.items() if sign * (i - j) + line == 0)
        return cover, 1.0 - cover - push, push


class SoccerPlugin:
    kind = "soccer_poisson"
    output = ScoreDistribution
    default_params = SoccerParams()

    @staticmethod
    def params_from(row):
        names = set(SoccerParams.__dataclass_fields__)
        return SoccerParams(**{k: v for k, v in row["params"].items() if k in names})

    @staticmethod
    def version_for(params):
        return params.version_id()

    @staticmethod
    def predict(packet, params, version_id=""):
        stub = {k: packet[k] for k in ("game_id", "league_id", "season", "scheduled_at", "home_id", "away_id")}
        stub.update({"neutral_site": packet.get("neutral_site"), "status": "scheduled", "raw": {}})
        rows = replay(packet["history"] + [stub], params, lineups=packet.get("lineups"), shots=packet.get("shots"))
        row = next(r for r in reversed(rows) if r["game_id"] == packet["game_id"])
        total = row["home_exp"] + row["away_exp"]
        return ScoreDistribution(home_mean=row["home_exp"], away_mean=row["away_exp"], total_sd=math.sqrt(total),
                                 margin_sd=math.sqrt(total), family="poisson",
                                 model_version=version_id or params.version_id())
