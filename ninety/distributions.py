"""Shared immutable distributions. No fabricated rates or fitted-model claims."""
from dataclasses import dataclass
import math
from .contracts import require, integer, number, Workload


@dataclass(frozen=True)
class Probability:
    win: float
    loss: float
    push: float

    def payload(self):
        return {"win": self.win, "loss": self.loss, "push": self.push}


@dataclass(frozen=True)
class Scores:
    league: str
    mass: tuple

    @classmethod
    def parse(cls, league, rows):
        require(isinstance(rows, list) and rows, "score distribution required")
        require(len(rows) <= 10000, "fixture score-cell limit exceeded")
        mass = []
        seen = set()
        for row in rows:
            require(set(row) == {"home", "away", "probability"}, "invalid score cell")
            h, a = integer(row["home"]), integer(row["away"])
            require(h != a, "final two-way sport cannot tie")
            require((h, a) not in seen, "duplicate score cell")
            seen.add((h, a))
            mass.append((h, a, number(row["probability"], 0, 1)))
        require(math.isclose(sum(r[2] for r in mass), 1, abs_tol=1e-9), "score mass must sum to one")
        return cls(league, tuple(sorted(mass)))

    def home(self):
        p = sum(p for h, a, p in self.mass if h > a)
        return Probability(p, 1 - p, 0)

    def total(self, line, side="over"):
        number(line, 0)
        require(side in {"over", "under"}, "invalid total side")
        over = sum(p for h, a, p in self.mass if h + a > line)
        under = sum(p for h, a, p in self.mass if h + a < line)
        push = sum(p for h, a, p in self.mass if h + a == line)
        return Probability(over, under, push) if side == "over" else Probability(under, over, push)

    def summary(self):
        return {"mean_home": sum(h*p for h, a, p in self.mass),
                "mean_away": sum(a*p for h, a, p in self.mass),
                "modal_score": list(max(self.mass, key=lambda r: r[2])[:2])}


def strikeout_pmf(workload: Workload, rate):
    """Baseline mixture integrates opportunity; future fitted hook models can replace it."""
    require(workload.role != "unknown", "unknown workload role")
    q = number(rate, 0, 1)
    result = [0.0] * (max(r[1] for r in workload.scenarios) + 1)
    for scenario_p, bf, outs, pitches in workload.scenarios:
        for k in range(bf + 1):
            result[k] += scenario_p * math.comb(bf, k) * q**k * (1-q)**(bf-k)
    return result


def count_probability(pmf, line, side):
    number(line, 0)
    require(side in {"over", "under"}, "invalid count side")
    require(pmf and all(math.isfinite(p) and p >= 0 for p in pmf), "invalid count mass")
    require(math.isclose(sum(pmf), 1, abs_tol=1e-9), "count mass must sum to one")
    over = sum(p for n, p in enumerate(pmf) if n > line)
    under = sum(p for n, p in enumerate(pmf) if n < line)
    push = sum(p for n, p in enumerate(pmf) if n == line)
    return Probability(over, under, push) if side == "over" else Probability(under, over, push)


def at_least_one(opportunities, rate):
    q = number(rate, 0, 1)
    require(opportunities and math.isclose(sum(p for n, p in opportunities), 1, abs_tol=1e-9),
            "opportunity mass must sum to one")
    for n, p in opportunities:
        integer(n)
        number(p, 0, 1)
    return 1 - sum(p * (1-q)**n for n, p in opportunities)
