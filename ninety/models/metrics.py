"""Scoring rules for probability forecasts. Lower log loss / Brier = better.

log loss: how surprised the model was by what happened (punishes confident misses hard).
Brier:    mean squared gap between the probability and the 0/1 outcome.
calibration: in each probability band, did events happen about as often as predicted?
"""
import math

EPS = 1e-12


def log_loss(pairs):
    """pairs = [(probability of the event, happened bool)]."""
    if not pairs:
        return None
    total = 0.0
    for p, happened in pairs:
        p = min(max(p, EPS), 1 - EPS)
        total -= math.log(p if happened else 1 - p)
    return total / len(pairs)


def brier(pairs):
    return sum((p - (1.0 if y else 0.0)) ** 2 for p, y in pairs) / len(pairs) if pairs else None


def accuracy(pairs):
    """Share of games where the side given > 50% won (exact 50% counts as half)."""
    if not pairs:
        return None
    score = sum(0.5 if p == 0.5 else float((p > 0.5) == bool(y)) for p, y in pairs)
    return score / len(pairs)


def calibration(pairs, bins=10):
    out = []
    for i in range(bins):
        lo, hi = i / bins, (i + 1) / bins
        inside = [(p, y) for p, y in pairs if lo <= p < hi or (i == bins - 1 and p == 1.0)]
        if inside:
            out.append({"band": f"{lo:.1f}-{hi:.1f}", "n": len(inside),
                        "mean_p": round(sum(p for p, _ in inside) / len(inside), 4),
                        "observed": round(sum(1 for _, y in inside if y) / len(inside), 4)})
    return out


def summary(pairs):
    """All metrics for one set of forecasts. n is always reported so small samples are obvious."""
    if not pairs:
        return {"n": 0}
    ll, b = log_loss(pairs), brier(pairs)
    # standard error of the mean log loss, so differences can be judged against noise
    losses = [-math.log(min(max(p if y else 1 - p, EPS), 1 - EPS)) for p, y in pairs]
    mean = sum(losses) / len(losses)
    se = (sum((x - mean) ** 2 for x in losses) / max(1, len(losses) - 1)) ** 0.5 / len(losses) ** 0.5
    return {"n": len(pairs), "log_loss": round(ll, 5), "log_loss_se": round(se, 5), "brier": round(b, 5),
            "accuracy": round(accuracy(pairs), 4), "calibration": calibration(pairs)}


def paired_difference(losses_a, losses_b):
    """Compare two models on the SAME games: mean of (loss_a - loss_b), its standard error, and a
    verdict. Negative = model A is better. Pairing removes the game-to-game noise both share, so this
    is far sharper than comparing two separate averages with overlapping error bars."""
    if len(losses_a) != len(losses_b) or not losses_a:
        return {"n": 0}
    diffs = [a - b for a, b in zip(losses_a, losses_b)]
    n = len(diffs)
    mean = sum(diffs) / n
    se = (sum((d - mean) ** 2 for d in diffs) / max(1, n - 1)) ** 0.5 / n ** 0.5
    verdict = ("A better" if mean + 2 * se < 0 else "B better" if mean - 2 * se > 0 else "not distinguishable")
    return {"n": n, "mean_difference": round(mean, 5), "se": round(se, 5), "verdict": verdict}


def log_losses(pairs):
    """Per-forecast log loss, in order (for paired comparisons)."""
    return [-math.log(min(max(p if y else 1 - p, EPS), 1 - EPS)) for p, y in pairs]
