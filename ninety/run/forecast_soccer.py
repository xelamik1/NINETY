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
from ..features.soccer import all_observations, game_packet
from ..models import plugins
from ..models.soccer import SoccerGrid
from ..sports.soccer import slate
from .forecast import ensure_registered, horizon_for

STANDARD_TOTALS = (1.5, 2.5, 3.5)


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def kalshi_lines(store, game):
    rows = store.select("price_snapshots", {"game_id": game["game_id"], "venue": "kalshi", "match_status": "matched"},
                        limit=1000)
    totals = sorted({r["line"] for r in rows if r["market_type"] == "total" and r["line"] is not None})
    spreads = sorted({(r["selection"], r["line"]) for r in rows if r["market_type"] == "spread" and r["line"]})
    return totals, spreads


def forecast_game(store, game, now, run_id, observations=None, context=None):
    packet = game_packet(store, game, now, observations)
    chosen = plugins.resolve(store, "soccer_poisson", game["league_id"])
    ensure_registered(store, chosen, game["league_id"])
    dist = chosen["plugin"].predict(packet, chosen["params"], chosen["version_id"])
    grid = SoccerGrid(dist.home_mean, dist.away_mean)
    if context is not None:
        context.update({"grid": grid, "home_mean": dist.home_mean, "away_mean": dist.away_mean})
    horizon = horizon_for(_instant(game["scheduled_at"]) - now)
    inputs = {"role": "published", "model_version": chosen["version_id"], "model_status": chosen["status"],
              "cutoff": packet["cutoff"], "history_games": len(packet["history"]),
              "history_fingerprint": _hash([(g["game_id"], g["raw"].get("regulation_score")) for g in packet["history"]])[:16],
              "matches_known": packet["matches_known"]}
    inputs_hash = _hash({k: v for k, v in inputs.items() if k != "cutoff"})
    distribution = {"home_mean": round(dist.home_mean, 4), "away_mean": round(dist.away_mean, 4),
                    "total_sd": round(dist.total_sd, 4), "margin_sd": round(dist.margin_sd, 4), "family": "poisson",
                    "settles_on": "90 minutes"}
    rows = []

    def add(market, selection, line, probability, push=None):
        key = [game["game_id"], market, selection, line, chosen["version_id"], horizon, inputs_hash]
        rows.append({"forecast_id": "fc:" + _hash(key)[:32], "run_id": run_id, "game_id": game["game_id"],
                     "league_id": game["league_id"], "horizon": horizon, "market_type": market, "selection": selection,
                     "player_id": None, "line": line, "probability": round(min(max(probability, 0.0), 1.0), 6),
                     "push_probability": None if push is None else round(push, 6), "distribution": distribution,
                     "model_version": chosen["version_id"], "inputs": inputs, "inputs_hash": inputs_hash,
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
    return rows


def run_slate(store, run, competition, day, now=None, fetch=None, settings=None, explain=True, ai_client=None):
    """explain: new main-line rows (most likely result, main total, BTTS) get a validated AI explanation
    (or the template) frozen with them (P10.9)."""
    now = now or datetime.now(timezone.utc)
    kw = {"fetch": fetch} if fetch else {}
    games = slate.pull(store, run, competition, day, now=now, standings=False, **kw)
    observations = all_observations(store)
    all_rows, refused = [], []
    for game in games:
        if game["status"] != "scheduled" or now >= _instant(game["scheduled_at"]):
            refused.append(game)
            run.count("not_pregame", 1)
            continue
        context = {}
        rows = forecast_game(store, game, now, run.run_id, observations, context)
        known = store.get_many("forecasts", [r["forecast_id"] for r in rows])
        fresh = [r for r in rows if r["forecast_id"] not in known]
        if explain and fresh:
            from . import reason_soccer, value
            names = {t["team_id"]: t["name"] for t in store.get_many("teams", [game["home_id"], game["away_id"]]).values()}
            for item in value.main_lines([{"forecast": r} for r in fresh]):
                item["forecast"].update(reason_soccer.explain(store, run, settings, item["forecast"], game, context["grid"],
                                                              context["home_mean"], context["away_mean"], names, now,
                                                              client=ai_client))
        new = store.insert("forecasts", fresh) if fresh else 0
        run.count("forecasts_new", new)
        run.count("forecasts_unchanged", len(rows) - new)
        run.count("games_forecast", 1)
        all_rows.extend(rows)
    return games, all_rows, refused
