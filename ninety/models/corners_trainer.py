"""Fit the corners model's settings (roadmap B12). Same blocks and honesty rules as the soccer goals trainer:
warm-up / dev months / locked last 20% of every competition-season; locked matches are predicted but never
learned from while choosing; history-only leagues (no corner counts stored) are skipped. Score = negative
log probability of the real TOTAL corners (that is what Kalshi lists)."""
from datetime import datetime, timezone
import itertools
import json
import math
from . import metrics
from .corners import CornersParams, corners_by_game, nb_pmf, replay
from .soccer_trainer import SCORED, finished, split

GRID = {"lr": (0.01, 0.02, 0.04), "home_edge": (0.05, 0.1, 0.15), "carry_over": (0.5, 0.7, 0.9),
        "size": (10.0, 20.0, 40.0, 80.0)}
MIN_DEV = 300
EPS = 1e-12


def _loss(p, size):
    total = sum(p["actual"])
    pmf = nb_pmf(p["home_exp"] + p["away_exp"], size)
    return -math.log(max(pmf[min(total, len(pmf) - 1)], EPS))


def train(games, corners, grid=None):
    games = [g for g in games if g["league_id"] in SCORED]
    labels = split(games)
    keep = lambda p, block: p["actual"] is not None and (labels[p["game_id"]].startswith("dev:") if block == "dev"
                                                           else labels[p["game_id"]] == block)
    full_grid = grid is None
    grid = list(grid or (CornersParams(**dict(zip(GRID, v))) for v in itertools.product(*GRID.values())))
    locked_ids = frozenset(g for g, v in labels.items() if v == "locked")
    scored = []
    for params in grid:
        preds = replay(games, corners, params, no_update=locked_ids)
        dev = [_loss(p, params.size) for p in preds if keep(p, "dev")]
        if len(dev) < MIN_DEV:
            raise ValueError(f"need at least {MIN_DEV} dev matches with corner counts, have {len(dev)}")
        scored.append((sum(dev) / len(dev), json.dumps(params.as_dict(), sort_keys=True), params))
    best = min(scored)[2]
    chosen, default = replay(games, corners, best), replay(games, corners, CornersParams())
    lc = [p for p in chosen if keep(p, "locked")]
    ld = [p for p in default if keep(p, "locked")]
    dev_totals = [sum(p["actual"]) for p in chosen if keep(p, "dev")]
    mean_total = sum(dev_totals) / len(dev_totals)
    var_total = sum((t - mean_total) ** 2 for t in dev_totals) / max(1, len(dev_totals) - 1)
    base_size = mean_total ** 2 / max(var_total - mean_total, 1e-6)        # constant NB fitted on dev
    base = [dict(p, home_exp=mean_total / 2, away_exp=mean_total / 2) for p in lc]
    losses = lambda rows, size: [_loss(p, size) for p in rows]
    summary = lambda rows, size: {"n": len(rows), "log_loss": round(sum(losses(rows, size)) / len(rows), 4) if rows else None,
                                  "mean_expected": round(sum(p["home_exp"] + p["away_exp"] for p in rows) / len(rows), 2) if rows else None,
                                  "mean_actual": round(sum(sum(p["actual"]) for p in rows) / len(rows), 2) if rows else None}
    return {"params": best.as_dict(), "grid_size": len(grid),
            "dev": summary([p for p in chosen if keep(p, "dev")], best.size),
            "locked": summary(lc, best.size), "default_locked": summary(ld, CornersParams().size),
            "baseline_locked": dict(summary(base, base_size), description="every match = dev average total corners"),
            "paired": {"vs_default": metrics.paired_difference(losses(lc, best.size), losses(ld, CornersParams().size)),
                       "vs_baseline": metrics.paired_difference(losses(lc, best.size), losses(base, base_size))},
            "edge_of_grid": [k for k, v in GRID.items() if full_grid and getattr(best, k) in (min(v), max(v))],
            "matches_with_corners": sum(1 for p in chosen if p["actual"] is not None)}


def run_training(store, run):
    from ..features.soccer import all_observations
    from ..store.cache import cached_rows
    from .trainer import record_locked_look
    games = finished(all_observations(store))
    stats = []
    for comp in SCORED:
        stats += cached_rows(store, "team_game_stats", {"league_id": comp})
    report = train(games, corners_by_game(stats))
    params = CornersParams(**report["params"])
    versions = []
    for comp in SCORED:
        row = {"version_id": f"{params.version_id()}-{comp.lower()}", "league_id": comp, "kind": "soccer_corners",
               "params": params.as_dict(), "trained_through": None,
               "training": {"method": "grid search on dev total-corners log loss; locked = last 20% per competition-season",
                            "grid": {k: list(v) for k, v in GRID.items()}, "grid_size": report["grid_size"],
                            "matches_with_corners": report["matches_with_corners"],
                            "trained_at": datetime.now(timezone.utc).isoformat(), "shared_across": list(SCORED)},
               "metrics": {"dev": report["dev"], "locked": report["locked"], "default_locked": report["default_locked"],
                           "baseline_locked": report["baseline_locked"]},
               "code_hash": None, "status": "challenger"}
        if store.get("model_versions", {"version_id": row["version_id"]}) is None:
            store.insert("model_versions", row)
        versions.append(row["version_id"])
    report["locked_looks"] = record_locked_look(store, "soccer_corners", {**report, "blocks": {}, "data_hash": params.version_id()},
                                                versions[0], "UCL")
    return versions, report
