"""Pure research opportunity challengers, never a fitted or serving model.

The beta prior must be supplied as an explicit frozen artifact. No league rate,
automatic fit, roster inference, chronological join, or betting eligibility is
created here. An upstream feature builder must validate identity/role/cutoffs.
"""
from dataclasses import dataclass
from datetime import date
import math
import re

from .contracts import ContractError, Workload, closed, digest, identity, integer, number, require
from .distributions import strikeout_pmf


# A numerical support bound, not a fitted shrinkage strength. Shapes larger than
# this lose useful differences of lgamma values in ordinary double precision.
MAX_CONCENTRATION = 1_000_000.0
MAX_OBSERVATIONS = 10_000


def _shapes(a, b):
    a, b = number(a, 0), number(b, 0)
    require(a > 0 and b > 0, "positive beta shapes required")
    require(a+b <= MAX_CONCENTRATION, "beta concentration exceeds numerical support")
    return a, b


@dataclass(frozen=True)
class BetaRatePrior:
    artifact_id: str
    a0: float
    b0: float
    training_ids: tuple
    date_window: tuple
    source_hash: str

    @classmethod
    def parse(cls, packet):
        closed(packet, tuple(cls.__dataclass_fields__))
        artifact_id = identity(packet["artifact_id"])
        a0, b0 = _shapes(packet["a0"], packet["b0"])
        ids = packet["training_ids"]
        require(isinstance(ids, list) and 0 < len(ids) <= MAX_OBSERVATIONS,
                "explicit bounded training IDs required")
        ids = tuple(identity(value) for value in ids)
        require(len(set(ids)) == len(ids), "duplicate prior training ID")
        window = packet["date_window"]
        closed(window, ("start", "end"))
        for value in window.values():
            require(isinstance(value, str), "prior date must be an ISO date")
            try:
                parsed = date.fromisoformat(value)
            except ValueError as exc:
                raise ContractError("invalid prior date") from exc
            require(parsed.isoformat() == value, "prior date must be canonical ISO date")
        require(window["start"] <= window["end"], "reversed prior date window")
        source_hash = packet["source_hash"]
        require(isinstance(source_hash, str) and re.fullmatch(r"[0-9a-f]{64}", source_hash),
                "explicit SHA-256 source hash required")
        return cls(artifact_id, a0, b0, tuple(sorted(ids)),
                   (window["start"], window["end"]), source_hash)

    def payload(self):
        return {"artifact_id": self.artifact_id, "a0": self.a0, "b0": self.b0,
                "training_ids": list(self.training_ids),
                "date_window": {"start": self.date_window[0], "end": self.date_window[1]},
                "source_hash": self.source_hash}


@dataclass(frozen=True)
class BetaRatePosterior:
    prior: BetaRatePrior
    a: float
    b: float
    strikeouts: int
    batters_faced: int
    contributing_ids: tuple
    excluded: tuple

    def payload(self):
        return {"prior": self.prior.payload(), "a": self.a, "b": self.b,
                "strikeouts": self.strikeouts, "batters_faced": self.batters_faced,
                "contributing_ids": list(self.contributing_ids),
                "excluded": [{"observation_id": identifier, "reason": reason}
                             for identifier, reason in self.excluded],
                "posterior_mean": self.a/(self.a+self.b),
                "rate_exposure_available": self.batters_faced > 0,
                "forecast_ready": False}


def _checked_prior(prior):
    require(isinstance(prior, BetaRatePrior), "explicit frozen beta prior required")
    require(isinstance(prior.training_ids, tuple) and isinstance(prior.date_window, tuple)
            and len(prior.date_window) == 2, "prior provenance must be immutable")
    return BetaRatePrior.parse(prior.payload())


def _checked_workload(workload):
    require(isinstance(workload, Workload), "explicit shared workload required")
    require(isinstance(workload.scenarios, tuple), "workload scenarios must be immutable")
    for row in workload.scenarios:
        require(isinstance(row, tuple) and len(row) == 4, "invalid workload scenario")
    result = Workload.parse({"workload_id": workload.workload_id,
                             "player_id": workload.player_id, "role": workload.role,
                             "scenarios": [{"probability": p, "batters_faced": bf,
                                            "outs": outs, "pitches": pitches}
                                           for p, bf, outs, pitches in workload.scenarios]})
    require(result.role != "unknown", "unknown workload role")
    return result


def aggregate_k_posterior(prior, rows):
    """Aggregate paired observed counts; unknown and BF=0 do not add exposure.

    Rows are already eligible upstream observations. This routine deliberately
    does not infer time availability, pitcher role, or population-prior quality.
    A prior-only posterior is explicit, not sufficient player evidence.
    """
    # Revalidate even direct dataclass construction, not only .parse callers.
    prior = _checked_prior(prior)
    require(isinstance(rows, list) and len(rows) <= MAX_OBSERVATIONS,
            "bounded observation rows required")
    seen, contributing, excluded = set(), [], []
    ks, bfs = 0, 0
    for row in rows:
        closed(row, ("observation_id", "strikeouts", "batters_faced"))
        identifier = identity(row["observation_id"])
        require(identifier not in seen, "duplicate rate observation")
        seen.add(identifier)
        k, bf = row["strikeouts"], row["batters_faced"]
        if k is not None:
            integer(k)
            require(k <= MAX_CONCENTRATION, "strikeout count exceeds numerical support")
        if bf is not None:
            integer(bf)
            require(bf <= MAX_CONCENTRATION, "rate exposure exceeds numerical support")
        if k is None or bf is None:
            excluded.append((identifier, "missing_paired_rate_counts"))
            continue
        require(k <= bf, "strikeouts exceed batters faced")
        if bf == 0:
            excluded.append((identifier, "zero_rate_exposure"))
            continue
        ks += k
        bfs += bf
        contributing.append(identifier)
    a, b = _shapes(prior.a0+ks, prior.b0+bfs-ks)
    return BetaRatePosterior(prior, a, b, ks, bfs,
                             tuple(sorted(contributing)), tuple(sorted(excluded)))


def _binomial_beta(n, a, b):
    if n == 0:
        return [1.0]
    log_beta = math.lgamma(a)+math.lgamma(b)-math.lgamma(a+b)
    logs = [math.lgamma(n+1)-math.lgamma(k+1)-math.lgamma(n-k+1)
            +math.lgamma(k+a)+math.lgamma(n-k+b)-math.lgamma(n+a+b)-log_beta
            for k in range(n+1)]
    require(all(math.isfinite(value) for value in logs), "nonfinite beta-binomial log mass")
    peak = max(logs)
    log_mass = peak+math.log(math.fsum(math.exp(value-peak) for value in logs))
    # Every supported cell is present; this correction handles floating-point
    # arithmetic only. A material error cannot be relabeled normalized output.
    require(abs(log_mass) <= 1e-7, "beta-binomial mass failed numerical check")
    return [math.exp(value-log_mass) for value in logs]


def beta_binomial_pmf(workload, a, b):
    """Integrate random BF and beta-rate uncertainty under independence.

    Rate uncertainty is drawn once per outing, not independently per batter.
    This is not a fitted game-heterogeneity or effectiveness/removal model.
    """
    workload = _checked_workload(workload)
    a, b = _shapes(a, b)
    cells = [[] for unused in range(max(row[1] for row in workload.scenarios)+1)]
    for probability, bf, outs, pitches in workload.scenarios:
        for k, mass in enumerate(_binomial_beta(bf, a, b)):
            cells[k].append(probability*mass)
    result = [math.fsum(cell) for cell in cells]
    require(math.isclose(math.fsum(result), 1, rel_tol=0, abs_tol=1e-9),
            "mixed beta-binomial mass must sum to one")
    return result


def compare_k_distributions(workload, posterior):
    """Return two research-only challengers sharing workload and provenance."""
    workload = _checked_workload(workload)
    require(isinstance(posterior, BetaRatePosterior), "explicit posterior required")
    _checked_prior(posterior.prior)
    _shapes(posterior.a, posterior.b)
    integer(posterior.strikeouts)
    integer(posterior.batters_faced)
    require(posterior.strikeouts <= posterior.batters_faced and
            posterior.a == posterior.prior.a0+posterior.strikeouts and
            posterior.b == posterior.prior.b0+posterior.batters_faced-posterior.strikeouts,
            "posterior counts do not match prior")
    require(isinstance(posterior.contributing_ids, tuple) and isinstance(posterior.excluded, tuple),
            "posterior provenance must be immutable")
    require(len(posterior.contributing_ids)+len(posterior.excluded) <= MAX_OBSERVATIONS,
            "posterior observation limit exceeded")
    included = tuple(identity(value) for value in posterior.contributing_ids)
    excluded = []
    for row in posterior.excluded:
        require(isinstance(row, tuple) and len(row) == 2, "invalid exclusion provenance")
        identifier, reason = row
        identity(identifier)
        require(reason in {"missing_paired_rate_counts", "zero_rate_exposure"},
                "invalid exclusion reason")
        excluded.append(identifier)
    require(len(included)+len(excluded) <= MAX_OBSERVATIONS and
            len(set(included)) == len(included) and len(set(excluded)) == len(excluded) and
            set(included).isdisjoint(excluded), "duplicate or conflicting posterior provenance")
    require((bool(included) == (posterior.batters_faced > 0)) and
            len(included) <= posterior.batters_faced, "posterior exposure provenance missing")
    provenance = posterior.payload()
    return {"version": "opportunity-k-research-v1", "workload_ref": workload.workload_id,
            "prior_artifact_id": posterior.prior.artifact_id,
            "provenance": provenance, "provenance_hash": digest(provenance),
            "fixed_posterior_mean_pmf": strikeout_pmf(workload, posterior.a/(posterior.a+posterior.b)),
            "beta_rate_mixture_pmf": beta_binomial_pmf(workload, posterior.a, posterior.b),
            "forecast_ready": False, "production_eligible": False,
            "limitations": ["Explicit supplied prior; no automatic fit or quality certification.",
                            "Upstream identity, role, participation and cutoff validation required.",
                            "Independent workload and rate; manager removal dependence is unmodeled.",
                            "No opposing-lineup adjustment, calibration, prices or betting decision."]}
