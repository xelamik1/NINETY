"""Baseline player-props plug-in (roadmap B7). Simple on purpose; the real props models are C5.

For one player and one stat (pts, reb, ast, fg3m, pra):
1. Will he play? Listed Out or Doubtful at the cutoff -> no forecast at all. Otherwise
   p_play = share of his team's recent games in which he played (reported, not mixed in:
   the distribution is "if he plays", because a player who doesn't play usually voids the bet).
2. Minutes: mean and spread of his recent played minutes (at least a 4-minute spread),
   split into 4-minute bins.
3. Rate per minute: his recent rate pulled toward the league average with a 200-minute
   prior, so a few hot games don't look like a new talent level.
4. Count given minutes: negative binomial (a Poisson with extra spread), mean = rate x minutes.
5. Mix the counts over the minutes bins -> CountDistribution. Minutes uncertainty is
   integrated, never replaced by the average.
PRA uses its own combined rate, so points, rebounds and assists stay tied to the same minutes.
"""
from dataclasses import asdict, dataclass
import hashlib
import json
import math
from .outputs import CountDistribution

STATS = ("pts", "reb", "ast", "fg3m", "pra")
DISPERSION = {"pts": 12.0, "reb": 14.0, "ast": 10.0, "fg3m": 20.0, "pra": 14.0}   # negative-binomial size
MAX_COUNT = {"pts": 75, "reb": 35, "ast": 30, "fg3m": 15, "pra": 100}
OUT_STATUSES = ("out", "doubtful")
LONG_MIN_MINUTES = 300          # C5b: long-run minutes needed before a player's own rate replaces the league prior
ROLE_GAMES = 2                  # C5c: recent games in tonight's role needed to use that role's minutes
LUCK_POINTS = {"pts": 3, "pra": 3, "fg3m": 1}   # C19b: what one three made above expectation adds to the stat
LEAGUE_3P, THREES_PRIOR = 0.36, 50              # his 3P% = (made + 0.36 x 50) / (attempts + 50)
BLOWOUT_FREE, BLOWOUT_PIVOT = 4.0, 24.0         # C23: margins up to 4 points change nothing; 24 min = no shift


@dataclass(frozen=True)
class PropsParams:
    prior_minutes: float = 200.0
    min_games: int = 3
    minutes_bin: float = 4.0
    min_minutes_sd: float = 4.0
    dispersion_scale: float = 1.0   # C5a: x the negative-binomial size per stat (higher = narrower counts)
    own_prior: bool = False         # C5b: shrink toward the player's own long-run rate, not the league's
    long_minutes_weight: float = 0.0  # C5b2: expected minutes = blend of recent and long-run minutes per game
    role_minutes: bool = False      # C5c: with CONFIRMED starters, minutes come from his games in tonight's role
    new_starter_bump: float = 0.0   # C5c: minutes added for a confirmed starter with < ROLE_GAMES recent starts
    luck_weight: float = 0.0        # C19b: pts / fg3m / pra rates discount w x recent three-point luck vs his own 3P%
    opponent_weight: float = 0.0    # C20: rate x (1 + w x (what tonight's opponent allows of the stat / league - 1))
    blowout_weight: float = 0.0     # C23: lopsided games: regulars sit late, bench plays more (see BLOWOUT_FREE)

    def as_dict(self):
        d = asdict(self)
        if d["dispersion_scale"] == 1.0:
            del d["dispersion_scale"]     # keeps pre-C5a version ids (and frozen forecast ids) unchanged
        if not d["own_prior"]:
            del d["own_prior"]            # same for pre-C5b versions
        if not d["long_minutes_weight"]:
            del d["long_minutes_weight"]
        if not d["role_minutes"]:
            del d["role_minutes"]         # same for pre-C5c versions
        if not d["new_starter_bump"]:
            del d["new_starter_bump"]
        if not d["luck_weight"]:
            del d["luck_weight"]          # same for pre-C19b versions
        if not d["opponent_weight"]:
            del d["opponent_weight"]      # same for pre-C20 versions
        if not d["blowout_weight"]:
            del d["blowout_weight"]       # same for pre-C23 versions
        return d

    def version_id(self, league_id="NBA"):
        digest = hashlib.sha256(json.dumps(self.as_dict(), sort_keys=True).encode()).hexdigest()[:10]
        return f"props-baseline-{league_id.lower()}-v1-{digest}"


def _nb_pmf(mean, size, max_count):
    """Negative binomial pmf with the given mean and size (variance = mean + mean^2 / size)."""
    if mean <= 0:
        return [1.0] + [0.0] * max_count
    p = size / (size + mean)
    out, log_p, log_q = [], math.log(p), math.log(1 - p)
    for k in range(max_count + 1):
        log_pmf = math.lgamma(k + size) - math.lgamma(size) - math.lgamma(k + 1) + size * log_p + k * log_q
        out.append(math.exp(log_pmf))
    out[-1] += max(0.0, 1.0 - sum(out))        # tail mass into the last bucket
    return out


def player_status(packet, team_id, player_id):
    for item in (packet["availability"].get(team_id) or {}).get("injuries", []):
        if item["player_id"] == player_id:
            return item["status"]
    return None


def predict_player(packet, team_id, player_id, stat, params=PropsParams(), version_id=""):
    """-> (CountDistribution, info) or (None, reason)."""
    if stat not in STATS:
        raise ValueError(f"unknown prop stat {stat}")
    status = player_status(packet, team_id, player_id)
    if status in OUT_STATUSES:
        return None, f"listed {status}"
    rows = packet["players"].get(team_id, {}).get(player_id, [])
    played = [r for r in rows if not r["did_not_play"] and r["minutes"] and r["stats"].get(stat) is not None]
    if len(played) < params.min_games:
        return None, "not enough recent games"
    prior = packet["prop_priors"].get(stat)
    if prior is None:
        return None, "no league prior"
    # C5b: shrink toward the player's OWN long-run rate when we know enough of him (stars are not
    # league-average players); the league rate is the fallback for newcomers / thin histories
    long = (packet.get("player_long") or {}).get(player_id) or {}
    if params.own_prior and long.get("minutes", 0) >= LONG_MIN_MINUTES and long.get(stat) is not None:
        prior = long[stat] / long["minutes"]
    team_games = packet["team_recent_games"].get(team_id) or []
    p_play = sum(1 for r in rows if not r["did_not_play"] and r["minutes"]) / max(1, len(team_games))
    minutes = [r["minutes"] for r in played]
    mean_min = sum(minutes) / len(minutes)
    long_games = long.get("games") or 0
    if params.long_minutes_weight and long_games >= 10:
        # season starts / rest weeks make the last few games a poor guide to a regular's minutes
        mean_min = (1 - params.long_minutes_weight) * mean_min + params.long_minutes_weight * long["minutes"] / long_games
    role, basis = tonight_role(packet, team_id, player_id) if params.role_minutes else None, "recent"
    if role is not None:
        # C5c: a player's minutes depend on his role; a bench player who starts tonight plays ~7 more minutes
        same = [r["minutes"] for r in played if r.get("starter") is (role == "starter")]
        if len(same) >= ROLE_GAMES:
            mean_min, basis = sum(same) / len(same), role
            if len(same) >= 3:
                minutes = same
        elif role == "starter":
            mean_min, basis = min(48.0, mean_min + params.new_starter_bump), "new starter"
    margin = packet.get("expected_margin")
    if params.blowout_weight and margin is not None:
        # C23: the bigger the expected margin, the earlier the garbage time: players above 24 minutes lose some,
        # players below gain some (whole points only, so tiny model moves don't re-freeze every prop)
        excess = max(0.0, round(abs(margin)) - BLOWOUT_FREE)
        mean_min = min(48.0, max(0.0, mean_min - params.blowout_weight * excess * (mean_min - BLOWOUT_PIVOT) / 10))
    sd_min = max(params.min_minutes_sd, (sum((m - mean_min) ** 2 for m in minutes) / max(1, len(minutes) - 1)) ** 0.5)
    total_stat, total_min = sum(r["stats"][stat] for r in played), sum(r["minutes"] for r in played)
    if params.luck_weight and stat in LUCK_POINTS:
        # C19b: a hot (or cold) three-point stretch mostly doesn't last; judge it against HIS long-run 3P%
        pct = (long.get("fg3m_long", 0.0) + LEAGUE_3P * THREES_PRIOR) / (long.get("fg3a_long", 0.0) + THREES_PRIOR)
        luck = sum(r["stats"].get("fg3m") - r["fg3a"] * pct for r in played
                   if r.get("fg3a") is not None and r["stats"].get("fg3m") is not None)
        total_stat = max(0.0, total_stat - params.luck_weight * LUCK_POINTS[stat] * luck)
    rate = (total_stat + prior * params.prior_minutes) / (total_min + params.prior_minutes)
    opp_ratio = None
    if params.opponent_weight:
        # C20: a player scores more against a team that allows a lot of that stat (pace + defence); the
        # opponent's allowed level is unknown (< 5 games) -> no adjustment, and the info says so
        opponent = {packet.get("home_id"): packet.get("away_id"), packet.get("away_id"): packet.get("home_id")}.get(team_id)
        opp_ratio = ((packet.get("allowed") or {}).get(opponent) or {}).get(stat)
        if opp_ratio is not None:
            rate *= max(0.0, 1 + params.opponent_weight * (opp_ratio - 1))
    # minutes bins: normal(mean, sd) cut to [0, 48 + overtime], weights per bin
    bins, weights = [], []
    m = params.minutes_bin / 2
    while m < 53:
        z_lo = (m - params.minutes_bin / 2 - mean_min) / sd_min
        z_hi = (m + params.minutes_bin / 2 - mean_min) / sd_min
        w = 0.5 * (math.erf(z_hi / math.sqrt(2)) - math.erf(z_lo / math.sqrt(2)))
        if w > 1e-6:
            bins.append(m)
            weights.append(w)
        m += params.minutes_bin
    norm = sum(weights)
    pmf = [0.0] * (MAX_COUNT[stat] + 1)
    for minutes_bin, w in zip(bins, weights):
        for k, p in enumerate(_nb_pmf(rate * minutes_bin, DISPERSION[stat] * params.dispersion_scale, MAX_COUNT[stat])):
            pmf[k] += p * w / norm
    total = sum(pmf)
    pmf = tuple(max(0.0, p) / total for p in pmf)
    dist = CountDistribution(pmf=pmf, stat=stat, player_id=player_id, model_version=version_id or params.version_id())
    info = {"p_play": round(min(1.0, p_play), 3), "minutes_mean": round(mean_min, 2), "minutes_sd": round(sd_min, 2),
            "rate_per_min": round(rate, 4), "league_rate": round(prior, 4), "games_used": len(played),
            "status": status or "not listed"}
    if params.role_minutes:
        info["minutes_basis"] = basis      # only role versions: older versions keep identical inputs (no re-freeze)
    if params.opponent_weight:
        info["opponent_allows"] = opp_ratio      # None = unknown, no adjustment
    if params.blowout_weight:
        info["expected_margin"] = None if margin is None else round(abs(margin))
    return dist, info


def tonight_role(packet, team_id, player_id):
    """'starter' / 'bench' from CONFIRMED starters at the cutoff; None when not confirmed (projections never count)."""
    info = (packet.get("availability") or {}).get(team_id) or {}
    if info.get("starters_kind") != "confirmed" or len(info.get("starters") or []) != 5:
        return None
    return "starter" if player_id in info["starters"] else "bench"


def mean(dist):
    return sum(k * p for k, p in enumerate(dist.pmf))


def main_line(dist):
    """The half-point line next to the median whose over chance is closest to 50/50."""
    acc, median = 0.0, len(dist.pmf) - 1
    for k, p in enumerate(dist.pmf):
        acc += p
        if acc >= 0.5:
            median = k
            break
    candidates = [line for line in (median - 0.5, median + 0.5) if line > 0]
    return min(candidates, key=lambda line: (abs(dist.prob_over(line) - 0.5), line))


class PropsPlugin:
    kind = "props_baseline"
    output = CountDistribution
    default_params = PropsParams()

    @staticmethod
    def params_from(row):
        names = set(PropsParams.__dataclass_fields__)
        return PropsParams(**{k: v for k, v in row["params"].items() if k in names})

    @staticmethod
    def version_for(params):
        return params.version_id()

    @staticmethod
    def predict(packet, params, version_id="", team_id=None, player_id=None, stat=None):
        return predict_player(packet, team_id, player_id, stat, params, version_id)
