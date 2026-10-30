"""Choose Elo settings honestly, then record the result as a challenger model version.

How the games are split (by time, never shuffled):
- WARM-UP: the first 15% of the first season. Ratings need games to settle; never scored.
- LOCKED: the last 20% of EACH season's games. Never used to choose settings. It is
  scored once at the end, so its numbers are an honest preview of unseen games.
- DEV: everything else, cut into calendar-month blocks.

Choosing settings: every combination in GRID replays all games (each probability is
made before its game, so a replay never peeks), and is scored on DEV games only.
Rolling-origin check: each DEV month is also scored with the settings that were best
on the months BEFORE it, which shows how well "choose, then predict" works forward
in time, not just in hindsight.

A trained model is only a challenger. It becomes champion only through `promote`,
which needs Alex's explicit approval.
"""
from collections import OrderedDict
from datetime import datetime, timezone
import hashlib
import itertools
import json
from . import metrics
from .elo import EloParams, replay
from .games import finished_games
from .ratings import version_row

WARMUP_SHARE = 0.15
LOCKED_SHARE = 0.20
GRID = {"k": (15.0, 20.0, 25.0, 30.0, 37.5, 45.0), "home_edge": (40.0, 60.0, 80.0, 100.0),
        "carry_over": (0.6, 0.75, 0.9, 1.0), "b2b_penalty": (0.0, 25.0, 50.0, 75.0)}
MIN_GAMES = 200


def split(games):
    """game_id -> 'warmup' | 'locked' | 'dev:<YYYY-MM>'."""
    labels, by_season = {}, OrderedDict()
    for g in games:                       # games arrive in time order
        by_season.setdefault(g["season"], []).append(g)
    for index, (season, rows) in enumerate(by_season.items()):
        n = len(rows)
        locked_from = n - int(round(n * LOCKED_SHARE))
        warmup_to = int(round(n * WARMUP_SHARE)) if index == 0 else 0
        for i, g in enumerate(rows):
            if i < warmup_to:
                labels[g["game_id"]] = "warmup"
            elif i >= locked_from:
                labels[g["game_id"]] = "locked"
            else:
                labels[g["game_id"]] = "dev:" + g["scheduled_at"][:7]
    return labels


def _pairs(predictions, keep):
    return [(p["p_home"], p["home_won"]) for p in predictions if keep(p)]


def candidates():
    keys = list(GRID)
    for values in itertools.product(*(GRID[k] for k in keys)):
        yield EloParams(**dict(zip(keys, values)))


def data_hash(games):
    rows = [(g["game_id"], g["scheduled_at"], g["home_id"], g["away_id"], g["home_score"], g["away_score"])
            for g in games]
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def train(games, grid=None):
    """Pure: games -> report dict (no store access)."""
    if len(games) < MIN_GAMES:
        raise ValueError(f"need at least {MIN_GAMES} finished games to train, have {len(games)}")
    labels = split(games)
    months = sorted({v[4:] for v in labels.values() if v.startswith("dev:")})
    full_grid = grid is None
    grid = list(grid or candidates())
    locked_ids = frozenset(gid for gid, v in labels.items() if v == "locked")
    scored = []
    for params in grid:
        predictions, _, _ = replay(games, params, no_update=locked_ids)   # choosing: locked results unseen
        per_month = {m: _pairs(predictions, lambda p, m=m: labels[p["game_id"]] == "dev:" + m) for m in months}
        dev = [pair for m in months for pair in per_month[m]]
        scored.append({"params": params, "predictions": predictions, "per_month": per_month,
                       "dev_log_loss": metrics.log_loss(dev)})
    best = min(scored, key=lambda s: (s["dev_log_loss"], json.dumps(s["params"].as_dict(), sort_keys=True)))

    rolling = []
    for i, month in enumerate(months[1:], 1):
        earlier = months[:i]
        def earlier_loss(s):
            return metrics.log_loss([pair for m in earlier for pair in s["per_month"][m]])
        chosen = min(scored, key=lambda s: (earlier_loss(s), json.dumps(s["params"].as_dict(), sort_keys=True)))
        rolling.extend(chosen["per_month"][month])

    # Reporting: normal replay (every result updates, as in real use) with the chosen settings.
    best = dict(best, predictions=replay(games, best["params"])[0])
    default_predictions = replay(games, EloParams())[0]
    dev_games = [p for p in best["predictions"] if labels[p["game_id"]].startswith("dev:")]
    home_rate = sum(p["home_won"] for p in dev_games) / len(dev_games)
    is_locked = lambda p: labels[p["game_id"]] == "locked"
    locked_games = [p for p in best["predictions"] if is_locked(p)]
    report = {
        "params": best["params"].as_dict(),
        "grid_size": len(grid),
        "blocks": {"warmup": sum(v == "warmup" for v in labels.values()), "dev_months": months,
                   "dev": len(dev_games), "locked": len(locked_games)},
        "dev": metrics.summary(_pairs(best["predictions"], lambda p: labels[p["game_id"]].startswith("dev:"))),
        "rolling_origin": metrics.summary(rolling),
        "locked": metrics.summary(_pairs(best["predictions"], is_locked)),
        "baselines": {
            "default_elo_locked": metrics.summary(_pairs(default_predictions, is_locked)),
            "home_rate_locked": metrics.summary([(home_rate, p["home_won"]) for p in locked_games]),
            "home_rate": round(home_rate, 4),
        },
        # same locked games, model vs alternative (negative = this model better)
        "paired": {
            "vs_default_elo": metrics.paired_difference(
                metrics.log_losses(_pairs(best["predictions"], is_locked)),
                metrics.log_losses(_pairs(default_predictions, is_locked))),
            "vs_home_rate": metrics.paired_difference(
                metrics.log_losses(_pairs(best["predictions"], is_locked)),
                metrics.log_losses([(home_rate, p["home_won"]) for p in locked_games])),
        },
        "edge_of_grid": [k for k, values in GRID.items() if full_grid
                         and best["params"].as_dict()[k] in (min(values), max(values))],
        "data_hash": data_hash(games),
        "trained_through": max(p["scheduled_at"] for p in dev_games),
        "games": len(games),
        "first_game": games[0]["scheduled_at"], "last_game": games[-1]["scheduled_at"],
    }
    return report


def challenger_row(report, league_id="NBA"):
    params = EloParams(**report["params"])
    row = version_row(params, league_id, status="challenger",
                      trained_through=report["trained_through"],
                      training={"method": "grid search on dev months; locked = last 20% of each season",
                                "grid": {k: list(v) for k, v in GRID.items()}, "grid_size": report["grid_size"],
                                "blocks": report["blocks"], "data_hash": report["data_hash"],
                                "games": report["games"], "first_game": report["first_game"],
                                "last_game": report["last_game"],
                                "trained_at": datetime.now(timezone.utc).isoformat()},
                      metrics={k: report[k] for k in ("dev", "rolling_origin", "locked", "baselines")})
    row["version_id"] = f"{params.version_id(league_id)}-d{report['data_hash'][:8]}"
    return row


def run_training(store, run, league_id="NBA"):
    games = finished_games(store, league_id)
    run.count("games", len(games))
    report = train(games)
    row = challenger_row(report, league_id)
    existing = store.get("model_versions", {"version_id": row["version_id"]})
    if existing is None:
        store.insert("model_versions", row)
        run.count("versions_new", 1)
    else:
        run.count("versions_existing", 1)     # same settings on the same data: already recorded
    report["locked_looks"] = record_locked_look(store, "elo", report, row["version_id"], league_id)
    return row["version_id"], report


def promote(store, version_id, approved_by, now=None):
    """Make a challenger the champion for its kind; the previous champion is retired."""
    row = store.get("model_versions", {"version_id": version_id})
    if row is None:
        raise ValueError(f"no model version {version_id}")
    if row["status"] not in ("challenger", "retired"):
        raise ValueError(f"{version_id} is {row['status']}; only a challenger (or retired) version can be promoted")
    if not approved_by or not approved_by.strip():
        raise ValueError("--approved-by is required")
    stamp = (now or datetime.now(timezone.utc)).isoformat()
    retired = []
    for other in store.select_all("model_versions", {"league_id": row["league_id"], "kind": row["kind"],
                                                     "status": "champion"}, order_by="version_id"):
        store.update("model_versions", {"version_id": other["version_id"]}, {"status": "retired"})
        retired.append(other["version_id"])
    store.update("model_versions", {"version_id": version_id},
                 {"status": "champion", "approved_by": approved_by.strip(), "approved_at": stamp})
    return retired


def champion(store, kind="elo", league_id="NBA"):
    rows = store.select("model_versions", {"league_id": league_id, "kind": kind, "status": "champion"}, limit=2)
    return rows[0] if rows else None


# ---------------- totals (P2.3) ----------------

TOTALS_GRID = {"rate_lr": (0.015, 0.02, 0.03, 0.045), "pace_lr": (0.15, 0.2, 0.3),
               "carry_over": (0.4, 0.5, 0.6), "home_edge": (0.0, 0.5, 1.0, 1.5),
               "ot_adjust": (True,), "injury_weight": (0.15, 0.2, 0.25),
               "roster_weight": (0.0, 0.1, 0.2, 0.3)}      # C4a (diagnostic 2026-10-22: 0.25 best early, 0.5+ worse)   # C1b: around the C4 choice, past its edges


def totals_candidates():
    from .totals import TotalsParams
    keys = list(TOTALS_GRID)
    for values in itertools.product(*(TOTALS_GRID[k] for k in keys)):
        yield TotalsParams(**dict(zip(keys, values)))


def _baseline_rows(games, labels):
    """Simple baseline: total = average of all earlier totals; margin = dev-average home margin."""
    rows, seen = [], []
    for g in games:
        total = g["home_score"] + g["away_score"]
        rows.append({"game_id": g["game_id"], "exp_total": sum(seen) / len(seen) if seen else 225.0,
                     "total": total, "margin": g["home_score"] - g["away_score"]})
        seen.append(total)
    dev = [r for r in rows if labels[r["game_id"]].startswith("dev:")]
    home_margin = sum(r["margin"] for r in dev) / len(dev)
    for r in rows:
        r["exp_margin"] = home_margin
    return rows


def train_totals(games, boxes, grid=None, absences=None, compare=None, season_changes=None):
    """Pure: games + team boxes -> report. Settings chosen on dev CRPS (total + margin); locked scored once.
    absences: missing-player points per (game, team) (C4); compare: TotalsParams of the current champion,
    scored on the same locked games (paired) so promotion is judged against what forecasts today."""
    from . import totals as tm
    if len(games) < MIN_GAMES:
        raise ValueError(f"need at least {MIN_GAMES} finished games to train, have {len(games)}")
    labels = split(games)
    is_dev = lambda r: labels[r["game_id"]].startswith("dev:")
    is_locked = lambda r: labels[r["game_id"]] == "locked"
    full_grid = grid is None
    grid = list(grid or totals_candidates())
    locked_ids = frozenset(gid for gid, v in labels.items() if v == "locked")
    scored = []
    for params in grid:
        rows = tm.replay(games, boxes, params, no_update=locked_ids, absences=absences, season_changes=season_changes)   # choosing: locked unseen
        dev = [r for r in rows if is_dev(r)]
        s_total, s_margin = tm.residual_sigma(dev, "exp_total", "total"), tm.residual_sigma(dev, "exp_margin", "margin")
        objective = tm.score(dev, "exp_total", "total", s_total)["crps"] + tm.score(dev, "exp_margin", "margin", s_margin)["crps"]
        scored.append({"params": params, "rows": rows, "sigma_total": s_total, "sigma_margin": s_margin,
                       "objective": objective})
    best = min(scored, key=lambda s: (s["objective"], json.dumps(s["params"].as_dict(), sort_keys=True)))
    best = dict(best, rows=tm.replay(games, boxes, best["params"], absences=absences, season_changes=season_changes))   # reporting: normal replay
    base = _baseline_rows(games, labels)
    base_dev = [r for r in base if is_dev(r)]
    b_total, b_margin = tm.residual_sigma(base_dev, "exp_total", "total"), tm.residual_sigma(base_dev, "exp_margin", "margin")
    dev_rows = [r for r in best["rows"] if is_dev(r)]
    locked_rows = [r for r in best["rows"] if is_locked(r)]
    base_locked = [r for r in base if is_locked(r)]
    vs_champion = {}
    if compare is not None:
        champ_rows = tm.replay(games, boxes, compare, absences=absences, season_changes=season_changes)
        champ_dev = [r for r in champ_rows if is_dev(r)]
        c_total = tm.residual_sigma(champ_dev, "exp_total", "total")
        c_margin = tm.residual_sigma(champ_dev, "exp_margin", "margin")
        champ_locked = [r for r in champ_rows if is_locked(r)]
        vs_champion = {
            "params": compare.as_dict(),
            "locked": {"total": tm.score(champ_locked, "exp_total", "total", c_total),
                       "margin": tm.score(champ_locked, "exp_margin", "margin", c_margin)},
            "total": metrics.paired_difference(
                [tm.crps_normal(r["total"], r["exp_total"], best["sigma_total"]) for r in locked_rows],
                [tm.crps_normal(r["total"], r["exp_total"], c_total) for r in champ_locked]),
            "margin": metrics.paired_difference(
                [tm.crps_normal(r["margin"], r["exp_margin"], best["sigma_margin"]) for r in locked_rows],
                [tm.crps_normal(r["margin"], r["exp_margin"], c_margin) for r in champ_locked])}
    return {
        "params": best["params"].as_dict(), "vs_champion": vs_champion,
        "absences_known": sum(1 for v in (absences or {}).values() if v["players"]),
        "sigma_total": round(best["sigma_total"], 3), "sigma_margin": round(best["sigma_margin"], 3),
        "grid_size": len(grid),
        "edge_of_grid": [k for k, v in TOTALS_GRID.items() if full_grid and not isinstance(v[0], bool)
                         and best["params"].as_dict()[k] in (min(v), max(v))],
        "blocks": {"warmup": sum(v == "warmup" for v in labels.values()), "dev": len(dev_rows), "locked": len(locked_rows)},
        "possessions_known_share": round(sum(r["possessions_known"] for r in best["rows"]) / len(best["rows"]), 3),
        "dev": {"total": tm.score(dev_rows, "exp_total", "total", best["sigma_total"]),
                "margin": tm.score(dev_rows, "exp_margin", "margin", best["sigma_margin"])},
        "locked": {"total": tm.score(locked_rows, "exp_total", "total", best["sigma_total"]),
                   "margin": tm.score(locked_rows, "exp_margin", "margin", best["sigma_margin"])},
        "paired": {"total_crps_vs_baseline": metrics.paired_difference(
                       [tm.crps_normal(r["total"], r["exp_total"], best["sigma_total"]) for r in locked_rows],
                       [tm.crps_normal(r["total"], r["exp_total"], b_total) for r in base_locked]),
                   "margin_crps_vs_baseline": metrics.paired_difference(
                       [tm.crps_normal(r["margin"], r["exp_margin"], best["sigma_margin"]) for r in locked_rows],
                       [tm.crps_normal(r["margin"], r["exp_margin"], b_margin) for r in base_locked])},
        "baselines": {"locked": {"total": tm.score(base_locked, "exp_total", "total", b_total),
                                 "margin": tm.score(base_locked, "exp_margin", "margin", b_margin)},
                      "description": "total = average of all earlier totals; margin = dev-average home margin"},
        "data_hash": data_hash(games),
        "trained_through": max(r["scheduled_at"] for r in dev_rows),
        "games": len(games), "first_game": games[0]["scheduled_at"], "last_game": games[-1]["scheduled_at"],
    }


EARLY_BOOSTS = (0.0, 1.0, 2.0, 3.0)        # C18: searched around the champion (train --kind totals --early)
LUCK_WEIGHTS = (0.0, 0.25, 0.5, 0.75, 1.0)  # C19: searched around the champion (train --kind totals --luck)
B2B_EDGES = (0.0, 1.0, 2.0, 3.0, 4.0)       # C21: margin points lost on a back-to-back (train --kind totals --b2b)


def totals_inputs(store, league_id="NBA"):
    """Everything the totals replay reads: (finished games, team boxes, absences, summer roster changes)."""
    from .absences import absences as missing_players, season_changes as roster_changes
    from .boxsums import league_log_rows, team_boxes
    from ..features.nba import _logs_by_game
    games = finished_games(store, league_id)
    log_rows = league_log_rows(store, league_id)
    boxes = team_boxes(store, league_id, rows=log_rows)
    by_game = _logs_by_game(log_rows, datetime.max.replace(tzinfo=timezone.utc))
    return games, boxes, missing_players(games, by_game), roster_changes(games, by_game)


def run_totals_training(store, run, league_id="NBA", early=False, luck=False, b2b=False):
    """early=True (C18) / luck=True (C19) / b2b=True (C21): keep the champion's settings, search only that setting."""
    from .totals import TotalsParams
    from .totals import TotalsParams as _TP
    games, boxes, absences, changes = totals_inputs(store, league_id)
    current = champion(store, "totals", league_id)
    compare = _TP(**{k: v for k, v in current["params"].items() if k in _TP.__dataclass_fields__}) if current else None
    run.count("games", len(games))
    if early or luck or b2b:
        from dataclasses import replace
        grid = ([replace(compare or _TP(), early_boost=b, early_games=20) for b in EARLY_BOOSTS] if early
                else [replace(compare or _TP(), luck_weight=w) for w in LUCK_WEIGHTS] if luck
                else [replace(compare or _TP(), b2b_edge=e) for e in B2B_EDGES])
        report = train_totals(games, boxes, grid=grid, absences=absences, compare=compare, season_changes=changes)
    else:
        report = train_totals(games, boxes, absences=absences, compare=compare, season_changes=changes)
    report["season_changes"] = {"teams": len(changes),
                                "largest": sorted(((k[0], v["delta"]) for k, v in changes.items()), key=lambda x: -abs(x[1]))[:5]}
    if current:
        report["vs_champion"]["version_id"] = current["version_id"]
    params = TotalsParams(**report["params"])
    row = {"version_id": f"{params.version_id(league_id)}-d{report['data_hash'][:8]}", "league_id": league_id,
           "kind": "totals", "params": {**params.as_dict(), "sigma_total": report["sigma_total"],
                                        "sigma_margin": report["sigma_margin"]},
           "trained_through": report["trained_through"],
           "training": {"method": "grid search on dev CRPS (total + margin); locked = last 20% of each season",
                        "grid": {k: list(v) for k, v in TOTALS_GRID.items()}, "grid_size": report["grid_size"],
                        "blocks": report["blocks"], "data_hash": report["data_hash"], "games": report["games"],
                        "possessions_known_share": report["possessions_known_share"],
                        "trained_at": datetime.now(timezone.utc).isoformat()},
           "metrics": {k: report[k] for k in ("dev", "locked", "baselines")}, "code_hash": None,
           "status": "challenger"}
    if store.get("model_versions", {"version_id": row["version_id"]}) is None:
        store.insert("model_versions", row)
        run.count("versions_new", 1)
    else:
        run.count("versions_existing", 1)
    report["locked_looks"] = record_locked_look(store, "totals", report, row["version_id"], league_id)
    return row["version_id"], report


# ---------------- locked-block budget (C1 / P2.2c) ----------------

LOCKED_LOOK_WARNING = 5


def record_locked_look(store, kind, report, version_id, league_id="NBA"):
    """Every training run that scores the locked block is logged as an experiment. The more often the
    locked games are looked at, the less 'unseen' they are; the count is printed with every report."""
    import hashlib as _h
    key = json.dumps([kind, report["data_hash"], version_id], sort_keys=True)
    row = {"experiment_id": "exp:locked:" + _h.sha256(key.encode()).hexdigest()[:24],
           "hypothesis": f"{kind} settings chosen on dev blocks generalise to the locked block",
           "design": {"kind": kind, "league_id": league_id, "data_hash": report["data_hash"], "version_id": version_id,
                      "blocks": report["blocks"], "what": "locked-block evaluation (one look)"},
           "result": {"locked": report.get("locked"), "paired": report.get("paired")},
           "decision": "pending Alex (promote or not)", "league_id": league_id}
    if store.get("experiments", {"experiment_id": row["experiment_id"]}) is None:
        store.insert("experiments", row)
    looks = [e for e in store.select_all("experiments", order_by="experiment_id")
             if (e.get("design") or {}).get("what") == "locked-block evaluation (one look)"
             and (e.get("design") or {}).get("kind") == kind]
    return len(looks)
