"""Standard model outputs (roadmap section 3a, rule 3).

The app, value view, settlement and reviews read ONLY these shapes, never a model's
internals, so any model can be swapped as long as it returns one of them.
"""
from dataclasses import asdict, dataclass, field
import math

TOLERANCE = 1e-9


def _finite_prob(name, value):
    if not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError(f"{name} must be a probability between 0 and 1")


@dataclass(frozen=True)
class WinProbabilities:
    """Who wins. NBA: home + away = 1 (draw None). Soccer 1X2: home + draw + away = 1."""
    home: float
    away: float
    draw: float | None = None
    model_version: str = ""
    notes: tuple = field(default_factory=tuple)

    def __post_init__(self):
        parts = [self.home, self.away] + ([self.draw] if self.draw is not None else [])
        for name, value in zip(("home", "away", "draw"), parts):
            _finite_prob(name, value)
        if abs(sum(parts) - 1) > 1e-6:
            raise ValueError("win probabilities must add up to 1")

    def as_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class ScoreDistribution:
    """Expected points/goals per side plus spreads. Lines and grids are built from this (P2.4 / B2)."""
    home_mean: float
    away_mean: float
    total_sd: float
    margin_sd: float
    family: str = "normal"         # how to turn means/sds into a grid; soccer will use "poisson"
    model_version: str = ""
    notes: tuple = field(default_factory=tuple)

    def __post_init__(self):
        for name in ("home_mean", "away_mean", "total_sd", "margin_sd"):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{name} must be a finite number")
        if self.total_sd <= 0 or self.margin_sd <= 0 or self.home_mean < 0 or self.away_mean < 0:
            raise ValueError("means must be >= 0 and spreads > 0")

    @property
    def total(self):
        return self.home_mean + self.away_mean

    @property
    def margin(self):
        return self.home_mean - self.away_mean

    def as_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class CountDistribution:
    """A player stat (points, rebounds...) as probabilities of 0, 1, 2, ... (props, B7/C5)."""
    pmf: tuple
    stat: str
    player_id: str
    model_version: str = ""
    notes: tuple = field(default_factory=tuple)

    def __post_init__(self):
        if not self.pmf:
            raise ValueError("pmf must not be empty")
        for p in self.pmf:
            _finite_prob("pmf value", p)
        if abs(sum(self.pmf) - 1) > 1e-6:
            raise ValueError("pmf must add up to 1")

    def prob_over(self, line):
        """P(stat > line). Lines like 24.5 have no push."""
        return sum(p for k, p in enumerate(self.pmf) if k > line)

    def as_dict(self):
        return asdict(self)
