"""Soccer corners model (roadmap B12). Same shape as the goals model, for corners.

Expected corners for a match:
    home = exp(base[competition] + home_edge + won[home] + allow[away])
    away = exp(base[competition]             + won[away] + allow[home])
`won` = how many more corners a club earns than average; `allow` = how many more it gives away.
After each match both numbers move a small step toward what happened (online, like the goals model),
using only that match's corner counts (team_game_stats). At a club's first match of a new season its
numbers shrink toward average. A match without corner counts is predicted but never learned from
(missing is not zero).

Total corners ~ negative binomial(mean = home + away, size), so the spread can be wider than a
Poisson's; `size` is fitted. Kalshi's "N+ total corners" = P(total >= N).
"""
from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib
import json
import math

START_BASE = math.log(5.0)          # ~5 corners per team per match before any data


@dataclass(frozen=True)
class CornersParams:
    lr: float = 0.02
    base_lr: float = 0.01
    home_edge: float = 0.10         # log scale: ~10% more corners at home
    carry_over: float = 0.7
    size: float = 30.0              # negative-binomial size for the total (large = close to Poisson)

    def as_dict(self):
        return asdict(self)

    def version_id(self):
        digest = hashlib.sha256(json.dumps(self.as_dict(), sort_keys=True).encode()).hexdigest()[:10]
        return f"soccer-corners-v1-{digest}"


def _instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def corners_by_game(stat_rows):
    """team_game_stats rows -> {game_id: {team_id: corners}} (newest observation wins)."""
    latest = {}
    for r in sorted(stat_rows, key=lambda r: r["observed_at"]):
        c = (r.get("stats") or {}).get("corners")
        if c is not None:
            latest.setdefault(r["game_id"], {})[r["team_id"]] = c
    return latest


def replay(games, corners, params=CornersParams(), no_update=frozenset()):
    """games: finished (and upcoming stub) matches; corners: corners_by_game(). -> per-match expectations,
    recorded before that match updates anything."""
    ordered = sorted(games, key=lambda g: (_instant(g["scheduled_at"]), g["game_id"]))
    won, allow, season_of, base = {}, {}, {}, {}
    out = []
    for g in ordered:
        h, a, comp = g["home_id"], g["away_id"], g["league_id"]
        for t in (h, a):
            if t in season_of and season_of[t] != g.get("season"):
                won[t] = won.get(t, 0.0) * params.carry_over
                allow[t] = allow.get(t, 0.0) * params.carry_over
            season_of[t] = g.get("season")
        b = base.get(comp, START_BASE)
        edge = 0.0 if g.get("neutral_site") else params.home_edge
        lam_h = math.exp(b + edge + won.get(h, 0.0) + allow.get(a, 0.0))
        lam_a = math.exp(b + won.get(a, 0.0) + allow.get(h, 0.0))
        seen = corners.get(g["game_id"]) or {}
        actual = (seen.get(h), seen.get(a)) if h in seen and a in seen else None
        out.append({"game_id": g["game_id"], "home_exp": lam_h, "away_exp": lam_a, "actual": actual})
        if actual is None or g.get("status") != "final" or g["game_id"] in no_update:
            continue
        ch, ca = actual
        # scaled steps: corner counts are larger than goal counts, so errors are divided by the expectation
        won[h] = won.get(h, 0.0) + params.lr * (ch - lam_h) / lam_h
        allow[a] = allow.get(a, 0.0) + params.lr * (ch - lam_h) / lam_h
        won[a] = won.get(a, 0.0) + params.lr * (ca - lam_a) / lam_a
        allow[h] = allow.get(h, 0.0) + params.lr * (ca - lam_a) / lam_a
        base[comp] = b + params.base_lr * ((ch + ca) - (lam_h + lam_a)) / (lam_h + lam_a)
    return out


def nb_pmf(mean, size, max_count=40):
    """Negative binomial pmf (variance = mean + mean^2 / size); tail folded into the last bucket."""
    p = size / (size + mean)
    log_p, log_q = math.log(p), math.log(1 - p)
    out = [math.exp(math.lgamma(k + size) - math.lgamma(size) - math.lgamma(k + 1) + size * log_p + k * log_q)
           for k in range(max_count + 1)]
    out[-1] += max(0.0, 1.0 - sum(out))
    return out


def prob_at_least(pmf, n):
    return sum(pmf[int(n):]) if n > 0 else 1.0


class CornersPlugin:
    """Plug-in contract (section 3a): packet in, CountDistribution of TOTAL corners out."""
    kind = "soccer_corners"
    default_params = CornersParams()
    from .outputs import CountDistribution as output

    @staticmethod
    def params_from(row):
        names = set(CornersParams.__dataclass_fields__)
        return CornersParams(**{k: v for k, v in row["params"].items() if k in names})

    @staticmethod
    def version_for(params):
        return params.version_id()

    @staticmethod
    def predict(packet, params, version_id=""):
        from .outputs import CountDistribution
        stub = {k: packet[k] for k in ("game_id", "league_id", "season", "scheduled_at", "home_id", "away_id")}
        stub.update({"neutral_site": packet.get("neutral_site"), "status": "scheduled"})
        rows = replay(packet["history"] + [stub], packet.get("corners") or {}, params)
        row = next(r for r in reversed(rows) if r["game_id"] == packet["game_id"])
        pmf = nb_pmf(row["home_exp"] + row["away_exp"], params.size)
        known = sum(1 for g in packet["history"] if g["game_id"] in (packet.get("corners") or {}))
        return CountDistribution(pmf=tuple(pmf), stat="corners_total", player_id="",
                                 model_version=version_id or params.version_id(),
                                 notes=(f"history matches with corner counts: {known}",
                                        f"expected corners home {row['home_exp']:.2f} away {row['away_exp']:.2f}"))
