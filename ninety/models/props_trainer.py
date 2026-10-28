"""Fit the props baseline's settings on past games (roadmap C5a).

For a sample of past games, every player who actually played gets the forecast the live model would
have made from EARLIER games only (same histories, same league prior), and is scored by the log
probability the model gave his real count. Dev cases are built without any locked
game (not even as an earlier input), so locked results never take part in choosing; locked cases use
every earlier game, as in real use.
The pmf is "if he plays", so only players who played are scored (DNP voids a prop).
Games are sampled (every SAMPLE_EVERY-th dev game, every locked game) to keep the run to minutes.
"""
from dataclasses import asdict
from datetime import datetime, timezone
import itertools
import json
import math
from .props import PropsParams, STATS, predict_player
from .trainer import data_hash, split

SAMPLE_EVERY = 4
GRID = {"prior_minutes": (50.0, 150.0, 400.0), "min_minutes_sd": (3.0, 5.0),
        "dispersion_scale": (0.8, 1.0, 1.3), "own_prior": (True,),       # C5b: shrink toward the player's own rate
        "long_minutes_weight": (0.0, 0.3, 0.6)}                           # C5b2
EPS = 1e-9
ROLE_GRID = ((False, 0.0), (True, 6.0), (True, 8.0), (True, 10.0), (True, 12.0))   # C5c: (role_minutes, new_starter_bump)
LUCK_GRID = (0.0, 0.5, 0.75, 1.0)                                                   # C19b: luck_weight
OPPONENT_GRID = (0.0, 0.25, 0.5, 0.75, 1.0)                                         # C20: opponent_weight
BLOWOUT_GRID = (0.0, 0.05, 0.1, 0.15, 0.2)                                          # C23: blowout_weight


def candidates():
    keys = list(GRID)
    for values in itertools.product(*(GRID[k] for k in keys)):
        yield PropsParams(**dict(zip(keys, values)))


def cases(games, by_game, labels, sample_every=SAMPLE_EVERY, margins=None):
    """-> list of (label, packet stub, team_id, player_id, {stat: actual}) for sampled games.
    Built once; independent of the settings being compared.
    margins (C23): {"dev": {game_id: expected margin}, "locked": {...}} from the team model; dev margins come from
    a replay that never learned from locked games."""
    from ..features.nba import _stat_value, allowed_ratios, player_histories, player_long_rates, prop_priors
    out, dev_seen = [], 0
    for i, g in enumerate(games):
        label = labels[g["game_id"]]
        if label == "warmup":
            continue
        if label.startswith("dev:"):
            dev_seen += 1
            if dev_seen % sample_every:
                continue
        earlier = games[:i]
        if label != "locked":       # choosing must not even SEE locked results as inputs (e.g. last season's locked block)
            earlier = [e for e in earlier if labels[e["game_id"]] != "locked"]
        priors = prop_priors(earlier, by_game)
        allowed = allowed_ratios(earlier, by_game, (g["home_id"], g["away_id"]))
        for team_id in (g["home_id"], g["away_id"]):
            players, team_games = player_histories(earlier, by_game, team_id)
            starters = sorted(r["player_id"] for r in by_game.get(g["game_id"], []) if r["team_id"] == team_id and r.get("starter"))
            confirmed = {team_id: {"starters": starters, "starters_kind": "confirmed", "injuries": []}} if len(starters) == 5 else {}
            margin = ((margins or {}).get("locked" if label == "locked" else "dev") or {}).get(g["game_id"])
            packet = {"home_id": g["home_id"], "away_id": g["away_id"], "allowed": allowed, "expected_margin": margin,
                      "availability": confirmed, "players": {team_id: players}, "team_recent_games": {team_id: team_games},
                      "prop_priors": priors, "player_long": player_long_rates(earlier, by_game, set(players))}
            for r in by_game.get(g["game_id"], []):
                if r["team_id"] != team_id or r["did_not_play"] or not r["minutes_seconds"] or r["player_id"] not in players:
                    continue
                actual = {stat: _stat_value(r["stats"] or {}, stat) for stat in STATS}
                out.append(("locked" if label == "locked" else "dev", packet, team_id, r["player_id"], actual))
    return out


def score(case_list, params, block):
    """Mean negative log probability of the actual counts (per stat and overall) on one block."""
    per_stat = {s: [] for s in STATS}
    for label, packet, team_id, player_id, actual in case_list:
        if label != block:
            continue
        for stat in STATS:
            if actual[stat] is None:
                continue
            dist, _ = predict_player(packet, team_id, player_id, stat, params)
            if dist is None:
                continue
            k = int(actual[stat])
            p = dist.pmf[k] if k < len(dist.pmf) else 0.0
            per_stat[stat].append(-math.log(max(p, EPS)))
    allv = [x for v in per_stat.values() for x in v]
    return {"n": len(allv), "log_score": round(sum(allv) / len(allv), 5) if allv else None,
            "per_stat": {s: (round(sum(v) / len(v), 4) if v else None) for s, v in per_stat.items()},
            "losses": allv}


def train(games, by_game, grid=None, compare=None, margins=None):
    """compare: settings of the current champion (default: PropsParams()), scored on the same locked cases."""
    labels = split(games)
    full_grid = grid is None
    grid = list(grid or candidates())
    case_list = cases(games, by_game, labels, margins=margins)
    scored = [(score(case_list, p, "dev"), p) for p in grid]
    best_dev, best = min(scored, key=lambda sp: (sp[0]["log_score"], json.dumps(sp[1].as_dict(), sort_keys=True)))
    from . import metrics
    locked, default_locked = score(case_list, best, "locked"), score(case_list, compare or PropsParams(), "locked")
    strip = lambda d: {k: v for k, v in d.items() if k != "losses"}
    return {"params": asdict(best), "grid_size": len(grid),
            "dev": strip(best_dev), "locked": strip(locked), "default_locked": strip(default_locked),
            "paired_vs_default": metrics.paired_difference(locked["losses"], default_locked["losses"]),
            "edge_of_grid": [k for k, v in GRID.items() if full_grid and len(v) > 1 and not isinstance(v[0], bool)
                             and getattr(best, k) in (min(v), max(v))],
            "cases": len(case_list), "data_hash": data_hash(games),
            "trained_through": max(g["scheduled_at"] for g in games if labels[g["game_id"]].startswith("dev:"))}


def team_margins(store, games, by_game, labels, league_id="NBA", log_rows=None):
    """C23: expected home margin per game from the champion team model (totals), recorded before each game.
    -> {"dev": ..., "locked": ...}: the dev replay never learns from locked games (no leak into choosing)."""
    from .absences import absences as missing_players, season_changes
    from .boxsums import team_boxes
    from .plugins import resolve
    from .totals import replay
    chosen = resolve(store, "totals", league_id)
    params = chosen["params"]
    boxes = team_boxes(store, league_id, rows=log_rows)
    extra = {"absences": missing_players(games, by_game), "season_changes": season_changes(games, by_game)}
    locked = frozenset(g["game_id"] for g in games if labels[g["game_id"]] == "locked")
    return {"dev": {r["game_id"]: r["exp_margin"] for r in replay(games, boxes, params, no_update=locked, **extra)},
            "locked": {r["game_id"]: r["exp_margin"] for r in replay(games, boxes, params, **extra)}}


def run_training(store, run, league_id="NBA", roles=False, luck=False, opponent=False, blowout=False):
    """roles=True (C5c): keep the champion's settings, search only the role-aware minutes settings."""
    from ..features.nba import _logs_by_game
    from .boxsums import league_log_rows
    from .games import finished_games
    from .trainer import record_locked_look
    games = finished_games(store, league_id)
    log_rows = league_log_rows(store, league_id)
    by_game = _logs_by_game(log_rows, datetime.max.replace(tzinfo=timezone.utc))
    run.count("games", len(games))
    current = store.select("model_versions", {"league_id": league_id, "kind": "props_baseline", "status": "champion"}, limit=1)
    compare = PropsParams(**{k: v for k, v in current[0]["params"].items() if k in PropsParams.__dataclass_fields__}) if current else None
    margins = team_margins(store, games, by_game, split(games), league_id, log_rows)      # C23 (used only by blowout versions)
    if roles or luck or opponent or blowout:
        from dataclasses import replace
        base = compare or PropsParams()
        grid = ([replace(base, role_minutes=r, new_starter_bump=b) for r, b in ROLE_GRID] if roles
                else [replace(base, luck_weight=w) for w in LUCK_GRID] if luck
                else [replace(base, opponent_weight=w) for w in OPPONENT_GRID] if opponent
                else [replace(base, blowout_weight=w) for w in BLOWOUT_GRID])
        report = train(games, by_game, grid=grid, compare=compare, margins=margins)
    else:
        report = train(games, by_game, compare=compare, margins=margins)
    report["compared_with"] = current[0]["version_id"] if current else "default settings"
    params = PropsParams(**report["params"])
    row = {"version_id": f"{params.version_id(league_id)}-d{report['data_hash'][:8]}", "league_id": league_id,
           "kind": "props_baseline", "params": params.as_dict(), "trained_through": report["trained_through"],
           "training": {"method": "grid search on sampled dev games, log score of actual counts; locked reported",
                        "grid": {k: list(v) for k, v in GRID.items()}, "grid_size": report["grid_size"],
                        "sample_every": SAMPLE_EVERY, "cases": report["cases"], "data_hash": report["data_hash"],
                        "trained_at": datetime.now(timezone.utc).isoformat()},
           "metrics": {"dev": report["dev"], "locked": report["locked"], "default_locked": report["default_locked"]},
           "code_hash": None, "status": "challenger"}
    if store.get("model_versions", {"version_id": row["version_id"]}) is None:
        store.insert("model_versions", row)
        run.count("versions_new", 1)
    report["locked_looks"] = record_locked_look(store, "props_baseline", {**report, "blocks": {"cases": report["cases"]},
                                                                          "paired": report["paired_vs_default"]},
                                                row["version_id"], league_id)
    return row["version_id"], report
