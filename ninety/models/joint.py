"""One score grid per game, so moneyline, totals and spreads all come from the same numbers.

Baseline recipe (B2; the real model is C3):
- total points ~ Normal(expected total, total sd), margin ~ Normal(expected margin, margin sd),
  treated as independent. Each (home score, away score) pair gets the probability of its
  total and margin (whole points, so each value covers +/- 0.5).
- A tied regulation score goes to overtime: the game ends 11 points higher in total and is
  decided by 1 point, 50/50 for either side. Real OT is messier; this keeps every market
  consistent and leaves no ties, which the NBA doesn't have.

The grid is the only thing market readers look at: P(home wins), P(over/under/push) at any
total line, P(cover/push) at any spread. Because they share the grid they can never contradict
each other (e.g. a team can't be 60% to win but only 40% to cover +0.5).
"""
import math
from .outputs import ScoreDistribution

OT_TOTAL = 11
SPAN_SD = 6           # grid covers mean +/- 6 sd (nothing meaningful is cut off)


def _cdf(x, mu, sd):
    return 0.5 * (1 + math.erf((x - mu) / (sd * math.sqrt(2))))


def _bin(value, mu, sd):
    """P(normal falls in [value - 0.5, value + 0.5))"""
    return _cdf(value + 0.5, mu, sd) - _cdf(value - 0.5, mu, sd)


class ScoreGrid:
    def __init__(self, cells, source):
        self.cells = cells            # {(home, away): probability}, sums to 1, no ties
        self.source = source          # the ScoreDistribution it came from

    # ---- markets ----
    def p_home_win(self):
        return sum(p for (h, a), p in self.cells.items() if h > a)

    def p_away_win(self):
        return sum(p for (h, a), p in self.cells.items() if a > h)

    def total(self, line):
        """-> (over, under, push) for total points vs `line`."""
        over = sum(p for (h, a), p in self.cells.items() if h + a > line)
        push = sum(p for (h, a), p in self.cells.items() if h + a == line)
        return over, 1.0 - over - push, push

    def spread(self, side, line):
        """`side` ('home'/'away') with handicap `line` (e.g. -4.5 = must win by 5+).
        -> (cover, lose, push)."""
        sign = 1 if side == "home" else -1
        cover = sum(p for (h, a), p in self.cells.items() if sign * (h - a) + line > 0)
        push = sum(p for (h, a), p in self.cells.items() if sign * (h - a) + line == 0)
        return cover, 1.0 - cover - push, push

    def team_total(self, side, line):
        """Points scored by one team ('home'/'away') vs `line` -> (over, under, push)."""
        pick = (lambda h, a: h) if side == "home" else (lambda h, a: a)
        over = sum(p for (h, a), p in self.cells.items() if pick(h, a) > line)
        push = sum(p for (h, a), p in self.cells.items() if pick(h, a) == line)
        return over, 1.0 - over - push, push

    def mean_total(self):
        return sum((h + a) * p for (h, a), p in self.cells.items())


def grid_from(dist: ScoreDistribution):
    mu_t, mu_m = dist.total, dist.margin
    sd_t, sd_m = dist.total_sd, dist.margin_sd
    t_lo, t_hi = max(0, int(mu_t - SPAN_SD * sd_t)), int(mu_t + SPAN_SD * sd_t) + 1
    m_lo, m_hi = int(mu_m - SPAN_SD * sd_m) - 1, int(mu_m + SPAN_SD * sd_m) + 1
    cells = {}
    for total in range(t_lo, t_hi + 1):
        p_total = _bin(total, mu_t, sd_t)
        if p_total < 1e-12:
            continue
        for margin in range(m_lo, m_hi + 1):
            if (total + margin) % 2:            # home = (total + margin) / 2 must be a whole number
                continue
            home, away = (total + margin) // 2, (total - margin) // 2
            if home < 0 or away < 0:
                continue
            # margins of one parity cover every second integer, so each gets a 2-point-wide bin
            p = p_total * (_cdf(margin + 1, mu_m, sd_m) - _cdf(margin - 1, mu_m, sd_m))
            if p <= 0:
                continue
            if home == away:                    # overtime: +11 total, decided by one point
                for key in ((home + 6, away + 5), (home + 5, away + 6)):
                    cells[key] = cells.get(key, 0.0) + p / 2
            else:
                cells[(home, away)] = cells.get((home, away), 0.0) + p
    norm = sum(cells.values())
    if norm <= 0:
        raise ValueError("score distribution produced an empty grid")
    return ScoreGrid({k: v / norm for k, v in cells.items()}, dist)
