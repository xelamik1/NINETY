"""Small evaluation primitives; no retrospective fixture performance headline."""
import math
from .contracts import number, require, utc


def binary_scores(probabilities, outcomes):
    require(len(probabilities) == len(outcomes) and probabilities, "aligned nonempty evaluation required")
    losses, briers = [], []
    for p, y in zip(probabilities, outcomes):
        p = number(p, 0, 1)
        require(type(y) is int and y in {0, 1}, "binary outcome required")
        observed = p if y else 1-p
        losses.append(-math.log(observed) if observed > 0 else float("inf"))
        briers.append((p-y)**2)
    return {"n": len(outcomes), "binary_brier": sum(briers)/len(briers),
            "log_loss": sum(losses)/len(losses)}


def chronological_groups(rows, train_end, calibration_end):
    require(utc(train_end) < utc(calibration_end), "ordered cutoffs required")
    groups = {}
    for row in rows:
        groups.setdefault(row["event_id"], []).append(row)
    splits = {"train": [], "calibration": [], "test": [], "quarantine": []}
    for group in groups.values():
        dates = {utc(row["scheduled_at"]) for row in group}
        if len(dates) != 1:
            splits["quarantine"].extend(group)
            continue
        date = next(iter(dates))
        key = "train" if date < utc(train_end) else "calibration" if date < utc(calibration_end) else "test"
        splits[key].extend(group)
    return splits
