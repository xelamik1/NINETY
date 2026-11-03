"""Soccer run-slate: freeze pregame forecasts for one competition's matches on a day.

Same rules as the NBA run-slate: before kickoff only, never overwritten, re-running with the
same inputs writes nothing. Markets (all settled on 90 minutes):
- 1x2: three rows (home, draw, away) summing to 1
- total: over/under at Kalshi's lines when stored, else 1.5 / 2.5 / 3.5
- btts: yes / no
- spread: at Kalshi's lines ("club wins by more than X" == that club at handicap -X)
No AI explanations yet: the soccer prompt layers are step P10.9.
"""
from datetime import datetime, timezone
import hashlib
import json
from ..features import soccer_lineup
from ..features.soccer import all_observations, game_packet
from ..models import plugins
from ..models.soccer import SoccerGrid
from ..sports.soccer import slate
from .forecast import ensure_registered, horizon_for
from ..times import Clock, instant as _instant

STANDARD_TOTALS = (1.5, 2.5, 3.5)


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def kalshi_lines(store, game):
    from .value import game_prices
    rows = game_prices(store, game["game_id"], venue="kalshi", match_status="matched")
    totals = sorted({r["line"] for r in rows if r["market_type"] == "total" and r["line"] is not None})
    spreads = sorted({(r["selection"], r["line"]) for r in rows if r["market_type"] == "spread" and r["line"]})
    return totals, spreads


CORNER_LINES = (8.5, 9.5, 10.5)
MIN_CORNER_MATCHES = 5          # each club needs this many matches with corner counts, else no corners forecast


def corner_rows(store, game, packet, add):
    """B12: total-corners rows at Kalshi's lines (else standard ones) from the corners plug-in."""
    from ..models.corners import prob_at_least
    known = {t: sum(1 for g in packet["history"] if t in (g["home_id"], g["away_id"]) and g["game_id"] in packet["corners"])
             for t in (game["home_id"], game["away_id"])}
    if min(known.values()) < MIN_CORNER_MATCHES:
        return None
    chosen = plugins.resolve(store, "soccer_corners", game["league_id"])
    if chosen["status"] != "champion":
        return None                  # C11d: no approved corners model (C14: no skill) -> nothing to store
    ensure_registered(store, chosen, game["league_id"])
    dist = chosen["plugin"].predict(packet, chosen["params"], chosen["version_id"])
    from .value import game_prices
    rows = game_prices(store, game["game_id"], venue="kalshi", market_type="corners_total")
    lines = sorted({r["line"] for r in rows if r["line"] is not None}) or list(CORNER_LINES)
    pmf = list(dist.pmf)
    distribution = {"start": 0, "probs": [round(p, 5) for p in pmf], "stat": "corners_total",
                    "settles_on": "whole match incl. extra time (Kalshi)", "notes": list(dist.notes)}
    for line in lines:
        over = prob_at_least(pmf, int(line) + 1)
        add("corners_total", "over", float(line), over, None, chosen, distribution)
        add("corners_total", "under", float(line), 1 - over, None, chosen, distribution)
    return dist


def forecast_game(store, game, now, run_id, observations=None, context=None, xi_history=None):
    packet = game_packet(store, game, now, observations)
    chosen = plugins.resolve(store, "soccer_poisson", game["league_id"])
    ensure_registered(store, chosen, game["league_id"])
    xi_detail = None
    if getattr(chosen["params"], "lineup_weight", 0.0):     # C16: this version reads the starting XIs
        lineups, xi_detail, notes = soccer_lineup.packet_lineups(store, game, packet["history"], now, xi_history or {})
        packet = {**packet, "lineups": lineups,
                  "missing": [m for m in packet["missing"] if not m.startswith("lineups and injuries")] + notes}
    dist = chosen["plugin"].predict(packet, chosen["params"], chosen["version_id"])
    grid = SoccerGrid(dist.home_mean, dist.away_mean, getattr(chosen["params"], "goal_size", 0.0))
    if context is not None:
        context.update({"grid": grid, "home_mean": dist.home_mean, "away_mean": dist.away_mean})
    horizon = horizon_for(_instant(game["scheduled_at"]) - now)
    inputs = {"role": "published", "model_version": chosen["version_id"], "model_status": chosen["status"],
              "cutoff": packet["cutoff"], "history_games": len(packet["history"]),
              "history_fingerprint": _hash([(g["game_id"], g["raw"].get("regulation_score")) for g in packet["history"]])[:16],
              "matches_known": packet["matches_known"]}
    if xi_detail is not None:
        inputs["xi_share"] = xi_detail                       # a new XI = new inputs = a new frozen forecast
    if getattr(chosen["params"], "xg_weight", 0.0):         # C8d: late-arriving match stats change the numbers
        inputs["shots_matches"] = len(packet.get("shots") or {})
    inputs_hash = _hash({k: v for k, v in inputs.items() if k != "cutoff"})
    distribution = {"home_mean": round(dist.home_mean, 4), "away_mean": round(dist.away_mean, 4),
                    "total_sd": round(dist.total_sd, 4), "margin_sd": round(dist.margin_sd, 4), "family": "poisson",
                    "goal_size": getattr(chosen["params"], "goal_size", 0.0),
                    "settles_on": "90 minutes"}
    rows = []

    def add(market, selection, line, probability, push=None, model=None, dist_json=None):
        model = model or chosen
        row_inputs = inputs if model is chosen else {**inputs, "model_version": model["version_id"],
                                                     "model_status": model["status"],
                                                     "corner_matches": len(packet["corners"])}
        row_hash = inputs_hash if model is chosen else _hash({k: v for k, v in row_inputs.items() if k != "cutoff"})
        key = [game["game_id"], market, selection, line, model["version_id"], row_hash]   # C11b: no horizon
        rows.append({"forecast_id": "fc:" + _hash(key)[:32], "run_id": run_id, "game_id": game["game_id"],
                     "league_id": game["league_id"], "horizon": horizon, "market_type": market, "selection": selection,
                     "player_id": None, "line": line, "probability": round(min(max(probability, 0.0), 1.0), 6),
                     "push_probability": None if push is None else round(push, 6),
                     "distribution": dist_json or distribution,
                     "model_version": model["version_id"], "inputs": row_inputs, "inputs_hash": row_hash,
                     "missing": packet["missing"], "decision": "research", "pass_reasons": [],
                     "cutoff_at": packet["cutoff"], "made_at": now.isoformat(), "scheduled_at": game["scheduled_at"]})
    home, draw, away = grid.one_x_two()
    add("1x2", game["home_id"], None, home)
    add("1x2", "draw", None, draw)
    add("1x2", game["away_id"], None, away)
    totals, spreads = kalshi_lines(store, game)
    for line in totals or STANDARD_TOTALS:
        over, under, push = grid.total(line)
        add("total", "over", float(line), over, push)
        add("total", "under", float(line), under, push)
    yes = grid.btts()
    add("btts", "btts_yes", None, yes)
    add("btts", "btts_no", None, 1 - yes)
    for team_id, x in spreads:
        side = "home" if team_id == game["home_id"] else "away"
        cover, _, push = grid.spread(side, -float(x))
        add("spread", team_id, -float(x), cover, push)
    corner_rows(store, game, packet, add)
    return rows


def run_slate(store, run, competition, day, now=None, fetch=None, settings=None, explain=True, ai_client=None):
    """explain: new main-line rows (most likely result, main total, BTTS) get a validated AI explanation
    (or the template) frozen with them (P10.9)."""
    now = now or datetime.now(timezone.utc)
    kw = {"fetch": fetch} if fetch else {}
    games = slate.pull(store, run, competition, day, now=now, standings=False, **kw)
    rows, refused = forecast_games(store, run, games, now, settings, explain, ai_client)
    return games, rows, refused


def forecast_games(store, run, games, now, settings=None, explain=True, ai_client=None):
    """Freeze forecasts for already-stored matches (no slate pull). -> (rows, refused). Used by run_slate
    and by the autopilot right after a starting XI is published (C16)."""
    clock = Clock(now)
    observations = all_observations(store)
    xi_history = soccer_lineup.read_history(soccer_lineup.history_path(settings)) if settings is not None else {}
    all_rows, refused = [], []
    for game in games:
        if game["status"] != "scheduled" or now >= _instant(game["scheduled_at"]):
            refused.append(game)
            run.count("not_pregame", 1)
            continue
        context = {}
        rows = forecast_game(store, game, now, run.run_id, observations, context, xi_history)
        known = store.get_many("forecasts", [r["forecast_id"] for r in rows])
        fresh = [r for r in rows if r["forecast_id"] not in known]
        if explain and fresh:
            from . import reason_soccer, value
            try:                # the explanation is optional: a broken prompt file must never stop the numbers (AUDIT-3 F27)
                names = {t["team_id"]: t["name"] for t in store.get_many("teams", [game["home_id"], game["away_id"]]).values()}
                for item in value.main_lines([{"forecast": r} for r in fresh]):
                    item["forecast"].update(reason_soccer.explain(store, run, settings, item["forecast"], game, context["grid"],
                                                                  context["home_mean"], context["away_mean"], names, now,
                                                                  client=ai_client))
            except Exception as exc:                   # noqa: BLE001
                run.error(f"{game['game_id']}: explanation skipped ({type(exc).__name__}: {str(exc)[:120]})")
        # made_at = when the numbers (and any explanation) were FINISHED; a game that tipped meanwhile gets
        # nothing (AUDIT-3 F1). cutoff_at stays the moment the inputs were taken.
        finished = clock()
        if fresh and finished >= _instant(game["scheduled_at"]):
            run.error(f"{game['game_id']}: finished after tip-off; not stored")
            run.count("not_pregame", 1)
            fresh = []
        for r in fresh:
            r["made_at"] = finished.isoformat()
        new = store.insert("forecasts", fresh) if fresh else 0
        run.count("forecasts_new", new)
        run.count("forecasts_unchanged", len(rows) - new)
        run.count("games_forecast", 1)
        all_rows.extend(rows)
    return all_rows, refused


def uses_lineups(store, league_id):
    """True when the version that forecasts this competition reads starting XIs (lineup_weight > 0)."""
    return bool(getattr(plugins.resolve(store, "soccer_poisson", league_id)["params"], "lineup_weight", 0.0))
