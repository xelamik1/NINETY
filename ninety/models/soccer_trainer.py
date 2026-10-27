"""Fit the soccer goal model's settings on past matches (roadmap C8a). Same honesty rules as the NBA trainer.

Blocks, per competition and season, in time order:
- warm-up: the first 15% of each competition's FIRST season (ratings start from zero; not scored)
- locked:  the last 20% of every competition-season. While choosing settings these matches are
           predicted but never learned from, and their results never pick anything.
- dev:     everything else, grouped by month. Settings are chosen on dev 1X2 log loss.
History-only leagues (Norway, Portugal, ...) update ratings but are never scored: we don't forecast them.
Only 90-minute scores are used (markets settle on 90 minutes).
"""
from collections import OrderedDict
from datetime import datetime, timezone
import hashlib
import itertools
from dataclasses import replace
import json
import math
from . import metrics
from .soccer import SoccerParams, outcome_probs, regulation, replay

SCORED = ("EPL", "LALIGA", "LIGUE1", "BUNDESLIGA", "MLS", "UCL", "UEL", "UECL")
WARMUP_SHARE, LOCKED_SHARE = 0.15, 0.20
MIN_SCORED = 300
GRID = {"lr": (0.03, 0.04, 0.05), "home_edge": (0.2, 0.25, 0.3), "carry_over": (0.7, 0.85, 1.0),
        "league_lr": (0.0, 0.01), "base_lr": (0.02, 0.03), "strength_scale": (0.7, 0.8, 0.9),   # C8b
        "goal_size": (0.0, 6.0, 12.0, 25.0),                                                     # C8c
        "xg_weight": (0.0, 0.5, 0.75)}                                                           # C8d
EPS = 1e-12
LINEUP_WEIGHTS = (0.0, 0.25, 0.5)        # C16: searched around the champion's settings (train --kind soccer --lineups)
LINEUP_HOME_EDGES = (0.2, 0.25)          # champions differ here (6 leagues 0.2, UEL/UECL 0.25)


def finished(observations):
    """Latest observation per match -> finished matches with a 90-minute score, in time order."""
    latest = {}
    for row in observations:
        current = latest.get(row["game_id"])
        if current is None or row["observed_at"] >= current["observed_at"]:
            latest[row["game_id"]] = row
    out = [g for g in latest.values() if g["status"] == "final" and regulation(g) is not None]
    out.sort(key=lambda g: (g["scheduled_at"], g["game_id"]))
    return out


def split(games):
    """game_id -> 'warmup' | 'locked' | 'dev:<YYYY-MM>' | 'history' (updates only, never scored)."""
    groups, first_season = OrderedDict(), {}
    for g in games:
        groups.setdefault((g["league_id"], g["season"]), []).append(g)
        first_season.setdefault(g["league_id"], g["season"])
    labels = {}
    for (league, season), rows in groups.items():
        n = len(rows)
        locked_from = n - int(round(n * LOCKED_SHARE))
        warmup_to = int(round(n * WARMUP_SHARE)) if first_season[league] == season else 0
        for i, g in enumerate(rows):
            if league not in SCORED:
                labels[g["game_id"]] = "history"
            elif i < warmup_to:
                labels[g["game_id"]] = "warmup"
            elif i >= locked_from:
                labels[g["game_id"]] = "locked"
            else:
                labels[g["game_id"]] = "dev:" + g["scheduled_at"][:7]
    return labels


def _outcome(score):
    h, a = score
    return 0 if h > a else 1 if h == a else 2


def _scored(predictions, labels, keep, size=0.0):
    """-> list of per-match dicts with the 1X2 / BTTS / over-2.5 probabilities and what happened."""
    out = []
    for p in predictions:
        if p["score"] is None or not keep(labels.get(p["game_id"], "")):
            continue
        home, draw, away, btts, over = outcome_probs(p["home_exp"], p["away_exp"], size=size)
        h, a = p["score"]
        out.append({"game_id": p["game_id"], "p": (home, draw, away), "outcome": _outcome(p["score"]),
                    "btts": (btts, h > 0 and a > 0), "over": (over, h + a > 2.5),
                    "goals": h + a, "expected": p["home_exp"] + p["away_exp"]})
    return out


def score_loss(p, size=0.0):
    """-log P(exact 90-minute score) under two independent Poissons: one number that covers every
    soccer market (1X2, totals, BTTS, spreads). Chooses settings since C8b."""
    from .soccer import goal_pmf
    h, a = p["score"]
    def nll(lam, k):
        if size and size > 0:
            return -math.log(max(goal_pmf(lam, k, size)[k], EPS))
        return lam - k * math.log(max(lam, EPS)) + math.lgamma(k + 1)
    return nll(p["home_exp"], h) + nll(p["away_exp"], a)


def _losses(rows):
    return [-math.log(max(r["p"][r["outcome"]], EPS)) for r in rows]


def _summary(rows):
    if not rows:
        return {"n": 0}
    losses = _losses(rows)
    n = len(losses)
    mean = sum(losses) / n
    se = (sum((x - mean) ** 2 for x in losses) / max(1, n - 1)) ** 0.5 / n ** 0.5
    return {"n": n, "log_loss_1x2": round(mean, 5), "se": round(se, 5),
            "btts_log_loss": round(metrics.log_loss([r["btts"] for r in rows]), 5),
            "over25_log_loss": round(metrics.log_loss([r["over"] for r in rows]), 5),
            "goals_bias": round(sum(r["expected"] - r["goals"] for r in rows) / n, 3),
            "btts_rate": round(sum(r["btts"][1] for r in rows) / n, 4),
            "btts_predicted": round(sum(r["btts"][0] for r in rows) / n, 4)}


def xg_calibration(predictions, labels, keep):
    """Per team: expected goals band -> mean predicted vs mean actual (is the model too extreme?)."""
    bands = {}
    for p in predictions:
        if p["score"] is None or not keep(labels.get(p["game_id"], "")):
            continue
        for exp, got in ((p["home_exp"], p["score"][0]), (p["away_exp"], p["score"][1])):
            band = min(int(exp * 2) / 2, 3.0)
            bands.setdefault(band, []).append((exp, got))
    return [{"band": f"{b:.1f}+" if b == 3.0 else f"{b:.1f}-{b + 0.5:.1f}", "n": len(v),
             "predicted": round(sum(e for e, _ in v) / len(v), 2), "actual": round(sum(g for _, g in v) / len(v), 2)}
            for b, v in sorted(bands.items())]


def extreme_lines(predictions, labels, size, keep=lambda l: l == "locked", floor=0.85):
    """C8c check: every goal line 0.5..5.5 (over and under) the model rated >= floor -> (n, predicted, happened)."""
    from .soccer import SoccerGrid
    pairs = []
    for p in predictions:
        if p["score"] is None or not keep(labels.get(p["game_id"], "")):
            continue
        grid, goals = SoccerGrid(p["home_exp"], p["away_exp"], size), sum(p["score"])
        for line in (0.5, 1.5, 2.5, 3.5, 4.5, 5.5):
            over = grid.total(line)[0]
            for prob, hit in ((over, goals > line), (1 - over, goals < line)):
                if prob >= floor:
                    pairs.append((prob, hit))
    n = len(pairs)
    return {"n": n, "predicted": round(sum(p for p, _ in pairs) / n, 4) if n else None,
            "happened": round(sum(1 for _, y in pairs if y) / n, 4) if n else None}


def candidates():
    keys = list(GRID)
    for values in itertools.product(*(GRID[k] for k in keys)):
        yield SoccerParams(**dict(zip(keys, values)))


def data_hash(games):
    rows = [(g["game_id"], g["scheduled_at"], g["home_id"], g["away_id"], regulation(g)) for g in games]
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def train(games, grid=None, lineups=None, shots=None):
    """Pure: finished matches (all competitions incl. history-only) -> report dict.
    lineups: {game_id: {team_id: xi_share}} (C16) used by every replay; None = no XI information."""
    labels = split(games)
    dev_keep = lambda label: label.startswith("dev:")
    locked_keep = lambda label: label == "locked"
    if sum(1 for v in labels.values() if dev_keep(v)) < MIN_SCORED:
        raise ValueError(f"need at least {MIN_SCORED} dev matches in our competitions to train")
    full_grid = grid is None
    grid = list(grid or candidates())
    locked_ids = frozenset(gid for gid, v in labels.items() if v == "locked")
    scored = []
    for params in grid:
        predictions = replay(games, params, no_update=locked_ids, lineups=lineups, shots=shots)   # choosing: locked unseen
        dev = [score_loss(p, params.goal_size) for p in predictions if p["score"] is not None and dev_keep(labels.get(p["game_id"], ""))]
        scored.append({"params": params, "dev_loss": sum(dev) / len(dev)})
    best = min(scored, key=lambda s: (s["dev_loss"], json.dumps(s["params"].as_dict(), sort_keys=True)))["params"]

    # Reporting: normal replay (every result updates, as in real use) for chosen and default settings.
    chosen_predictions = replay(games, best, lineups=lineups, shots=shots)
    chosen_rows = _scored(chosen_predictions, labels, lambda label: True, best.goal_size)
    default_predictions = replay(games, SoccerParams())
    default_rows = _scored(default_predictions, labels, lambda label: True)
    by = lambda rows, keep: [r for r in rows if keep(labels[r["game_id"]])]
    dev_rows = by(chosen_rows, dev_keep)
    base = [sum(r["outcome"] == k for r in dev_rows) / len(dev_rows) for k in range(3)]   # dev home/draw/away rates
    locked_chosen, locked_default = by(chosen_rows, locked_keep), by(default_rows, locked_keep)
    baseline_rows = [dict(r, p=tuple(base)) for r in locked_chosen]
    league_of = {g["game_id"]: g["league_id"] for g in games}
    per_competition = {}
    for comp in SCORED:
        rows = [r for r in locked_chosen if league_of[r["game_id"]] == comp]
        if rows:
            per_competition[comp] = _summary(rows)
    return {
        "params": best.as_dict(), "grid_size": len(grid),
        "objective": "exact-score log loss on dev (C8b; covers 1X2, totals, BTTS)",
        "score_loss": {k: round(sum(score_loss(p, size) for p in preds if p["score"] is not None
                                    and labels.get(p["game_id"]) == "locked")
                                / max(1, sum(1 for p in preds if p["score"] is not None and labels.get(p["game_id"]) == "locked")), 4)
                       for k, preds, size in (("chosen", chosen_predictions, best.goal_size), ("default", default_predictions, 0.0))},
        "blocks": {k: sum(1 for v in labels.values() if (v.startswith("dev:") if k == "dev" else v == k))
                   for k in ("warmup", "dev", "locked", "history")},
        "dev": _summary(dev_rows),
        "locked": _summary(locked_chosen),
        "baselines": {"default_settings_locked": _summary(locked_default),
                      "base_rates_locked": _summary(baseline_rows),
                      "base_rates": [round(x, 4) for x in base]},
        "paired": {"vs_default_settings": metrics.paired_difference(_losses(locked_chosen), _losses(locked_default)),
                   "vs_base_rates": metrics.paired_difference(_losses(locked_chosen), _losses(baseline_rows))},
        "per_competition_locked": per_competition,
        "vs_same_without_lineups": (metrics.paired_difference(
            _losses(locked_chosen), _losses(by(_scored(replay(games, replace(best, lineup_weight=0.0), shots=shots), labels,
                                                       lambda label: True, best.goal_size), locked_keep)))
            if lineups is not None else None),
        "xg_calibration_locked": xg_calibration(chosen_predictions, labels, locked_keep),
        "extreme_goal_lines_locked": {"chosen": extreme_lines(chosen_predictions, labels, best.goal_size),
                                      "default": extreme_lines(default_predictions, labels, 0.0)},
        "max_xg_locked": round(max(max(p["home_exp"], p["away_exp"]) for p in chosen_predictions
                                   if labels.get(p["game_id"]) == "locked"), 2),
        "edge_of_grid": [k for k, values in GRID.items() if full_grid and getattr(best, k) in (min(values), max(values))],
        "data_hash": data_hash(games), "games": len(games),
        "trained_through": max(r for r in (g["scheduled_at"] for g in games if dev_keep(labels[g["game_id"]]))),
    }


def run_training(store, run, lineups=False, around=None):
    """Train on every stored soccer match; one challenger row per competition (same settings), so each
    competition's champion can be promoted (all at once with `promote --kind soccer`).
    lineups=True (C16): keep the current EPL champion's settings and search only lineup_weight, with
    XI shares from the stored player lines."""
    from ..features.soccer import all_observations
    from .trainer import record_locked_look
    from ..features.soccer import shots_as_of
    games = finished(all_observations(store))
    shots = shots_as_of(store)                                      # C8d: every model in the grid may learn from them
    run.count("games", len(games))
    run.count("team_matches_with_shots", len(shots))
    if lineups:
        from ..features import soccer_lineup
        from . import plugins
        if around:                                   # start from a given version (e.g. a newer challenger)
            row = store.get("model_versions", {"version_id": around})
            if row is None or row["kind"] != "soccer_poisson":
                raise ValueError(f"{around} is not a stored soccer version")
            from .soccer import SoccerPlugin
            champion = SoccerPlugin.params_from(row)
        else:
            champion = plugins.resolve(store, "soccer_poisson", "EPL")["params"]
        teams = {t for g in games if g["league_id"] in SCORED for t in (g["home_id"], g["away_id"])}
        shares, _ = soccer_lineup.history_shares(games, soccer_lineup.team_logs(store, teams))
        run.count("xi_shares", sum(len(v) for v in shares.values()))
        grid = [replace(champion, lineup_weight=w, home_edge=h) for w in LINEUP_WEIGHTS for h in LINEUP_HOME_EDGES]
        report = train(games, grid=grid, lineups=shares, shots=shots)
    else:
        report = train(games, shots=shots)
    params = SoccerParams(**report["params"])
    versions = []
    for comp in SCORED:
        row = {"version_id": f"{params.version_id()}-{comp.lower()}-d{report['data_hash'][:8]}", "league_id": comp,
               "kind": "soccer_poisson", "params": params.as_dict(), "trained_through": report["trained_through"],
               "training": {"method": "grid search on dev 1X2 log loss; locked = last 20% of each competition-season",
                            "grid": {k: list(v) for k, v in GRID.items()}, "grid_size": report["grid_size"],
                            "blocks": report["blocks"], "data_hash": report["data_hash"], "games": report["games"],
                            "trained_at": datetime.now(timezone.utc).isoformat(), "shared_across": list(SCORED)},
               "metrics": {"dev": report["dev"], "locked": report["locked"], "baselines": report["baselines"],
                           "competition_locked": report["per_competition_locked"].get(comp)},
               "code_hash": None, "status": "challenger"}
        if store.get("model_versions", {"version_id": row["version_id"]}) is None:
            store.insert("model_versions", row)
            run.count("versions_new", 1)
        versions.append(row["version_id"])
    report["locked_looks"] = record_locked_look(store, "soccer_poisson", report, versions[0], "UCL")
    return versions, report
