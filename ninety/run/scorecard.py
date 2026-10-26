"""Scorecard (roadmap C6 / P7): the honest live judge, one number per game per market.

`report` grades every stored line; lines of one game are near-copies of each other, so their count says
nothing about evidence. Here each finished game counts ONCE per market:
- moneyline (NBA) / match result (soccer): the model's probabilities from its LAST forecast batch made
  before tip-off, vs Kalshi's last prices before tip-off (mid of bid/ask; soccer's three markets
  normalised to add to one). Score = log loss of what happened.
- game total (NBA): Kalshi's main line before tip-off (mid closest to 50%), the model's P(over) at that
  same line from its own score grid, vs the market's mid.
- player props (NBA, C17): Kalshi's main line per player x stat stored just before tip (props_close);
  the model's P(over) from its last pre-tip pmf for that player; DNP voids (skipped). One game = ONE
  item (the mean over its props), because a game's props move together and would fake precision.
Paired differences (model minus market, same games) with a standard error; negative = model better.
Games without a market price are scored for the model only.
"""
from datetime import datetime, timedelta, timezone
import math
from ..models import metrics
from ..models.joint import grid_from
from ..models.outputs import ScoreDistribution
from ..store.cache import cached_rows

EPS = 1e-6


def _instant(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _ll(p):
    return -math.log(min(max(p, EPS), 1 - EPS))


def final_batch(store, game, role="published", all_rows=None):
    """Team-market rows of `role` from the newest batch made before tip-off (per model family)."""
    tip = _instant(game["scheduled_at"])
    if all_rows is None:
        all_rows = store.select_all("forecasts", {"game_id": game["game_id"]}, order_by="made_at")
    rows = [r for r in all_rows
            if (r["inputs"] or {}).get("role") == role and not r["market_type"].startswith("player_")
            and _instant(r["made_at"]) < tip]
    newest = {}
    for r in rows:
        newest[r["model_version"].split("-v")[0]] = r["inputs_hash"]
    keep = set(newest.values())
    return [r for r in rows if r["inputs_hash"] in keep]


def closing_prices(store, game):
    """Newest Kalshi snapshot per instrument before tip-off -> list of rows with a usable mid."""
    tip = _instant(game["scheduled_at"])
    best = {}
    # every row (paged): a single read is capped at 1,000 and a game with props (C17) can pass that
    for r in store.select_all("price_snapshots", {"game_id": game["game_id"], "venue": "kalshi", "match_status": "matched"},
                              order_by="observed_at"):
        if _instant(r["observed_at"]) < tip:
            best[r["instrument"]] = r
    out = []
    for r in best.values():
        if r["yes_bid"] is not None and r["yes_ask"] is not None and r["yes_ask"] - r["yes_bid"] <= 0.10:
            out.append({**r, "mid": (r["yes_bid"] + r["yes_ask"]) / 2})
    return out


def score_props(store, game, all_rows, prices):
    """C17 -> per-game props item (means over the game's priced props) or None."""
    from ..features.nba import _stat_value
    from ..run.forecast import PROP_MARKETS
    from ..sports.nba.kalshi_props import prob_over
    tip = _instant(game["scheduled_at"])
    stat_of = {market: stat for stat, market in PROP_MARKETS.items()}
    newest = {}
    for r in all_rows:                                   # made_at order: the last pre-tip row per player x market wins
        if (r["market_type"] in stat_of and (r["inputs"] or {}).get("role") == "published"
                and _instant(r["made_at"]) < tip):
            newest[(r["market_type"], r["player_id"])] = r
    closing = [q for q in prices if q["market_type"] in stat_of and q.get("player_id")]
    if not closing or not newest:
        return None
    logs = {}
    for row in store.select_all("player_game_logs", {"game_id": game["game_id"]}, order_by="observed_at"):
        logs[row["player_id"]] = row                     # newest correction wins
    pairs, model, market = [], [], []
    for q in closing:
        f, log = newest.get((q["market_type"], q["player_id"])), logs.get(q["player_id"])
        if f is None or log is None or log.get("did_not_play") or not log.get("minutes_seconds"):
            continue                                     # no forecast, or he didn't play (Kalshi voids at fair price)
        actual = _stat_value(log.get("stats") or {}, stat_of[q["market_type"]])
        p = prob_over(f, q["line"])
        if actual is None or p is None:
            continue
        y = actual > q["line"]
        model.append(_ll(p if y else 1 - p))
        market.append(_ll(q["mid"] if y else 1 - q["mid"]))
        pairs.append((p, y))
    if not pairs:
        return None
    return {"model": sum(model) / len(model), "market": sum(market) / len(market),
            "p": sum(p for p, _ in pairs) / len(pairs), "y": None, "pairs": pairs, "props": len(pairs)}


def score_nba_game(store, game):
    all_rows = store.select_all("forecasts", {"game_id": game["game_id"]}, order_by="made_at")
    rows, prices = final_batch(store, game, all_rows=all_rows), closing_prices(store, game)
    out = {}
    ml = {r["selection"]: r for r in rows if r["market_type"] == "moneyline"}
    home_won = game["home_score"] > game["away_score"]
    if game["home_id"] in ml:
        p = ml[game["home_id"]]["probability"]
        model = _ll(p if home_won else 1 - p)
        mkt = [q for q in prices if q["market_type"] == "moneyline" and q["selection"] in (game["home_id"], game["away_id"])]
        market = None
        if len({q["selection"] for q in mkt}) == 2:
            mh = next(q["mid"] for q in mkt if q["selection"] == game["home_id"])
            ma = next(q["mid"] for q in mkt if q["selection"] == game["away_id"])
            pm = mh / (mh + ma)
            market = _ll(pm if home_won else 1 - pm)
        out["moneyline"] = {"model": model, "market": market, "p": p, "y": home_won}
        blend = {r["selection"]: r["probability"] for r in final_batch(store, game, "shadow_blend", all_rows)
                 if r["market_type"] == "moneyline"}
        if game["home_id"] in blend:                  # C13 shadow: 50/50 model + market at forecast time
            pb = blend[game["home_id"]]
            out["moneyline_blend"] = {"model": _ll(pb if home_won else 1 - pb), "market": market, "p": pb, "y": home_won}
        dist = ml[game["home_id"]]["distribution"] or {}
        totals = [q for q in prices if q["market_type"] == "total" and q["selection"] == "over" and q["line"] is not None]
        if totals and "home_mean" in dist:
            main = min(totals, key=lambda q: (abs(q["mid"] - 0.5), q["line"]))
            grid = grid_from(ScoreDistribution(home_mean=dist["home_mean"], away_mean=dist["away_mean"],
                                               total_sd=dist["total_sd"], margin_sd=dist["margin_sd"]))
            over, _, push = grid.total(main["line"])
            total = game["home_score"] + game["away_score"]
            if total != main["line"]:
                y = total > main["line"]
                p_over = over / max(1e-9, 1 - push)
                out["total"] = {"model": _ll(p_over if y else 1 - p_over), "market": _ll(main["mid"] if y else 1 - main["mid"]),
                                "p": p_over, "y": y, "line": main["line"]}
    item = score_props(store, game, all_rows, prices)
    if item:
        out["props"] = item
    return out


def score_soccer_game(store, game, result):
    rows, prices = final_batch(store, game), closing_prices(store, game)
    p = {r["selection"]: r["probability"] for r in rows if r["market_type"] == "1x2"}
    if len(p) < 3:
        return {}
    hs, as_ = result
    actual = game["home_id"] if hs > as_ else game["away_id"] if as_ > hs else "draw"
    # calibration is tracked on the home-win probability (a 3-way "probability of what happened" can't be)
    out = {"match_result": {"model": _ll(p[actual]), "market": None, "p": p[game["home_id"]], "y": actual == game["home_id"]}}
    mk = {q["selection"]: q["mid"] for q in prices if q["market_type"] == "1x2"}
    if set(mk) >= {game["home_id"], game["away_id"], "draw"}:
        total = sum(mk[k] for k in (game["home_id"], game["away_id"], "draw"))
        out["match_result"]["market"] = _ll(mk[actual] / total)
    # goals total: Kalshi's main line (mid closest to 50%) among lines the model priced
    over = {r["line"]: r["probability"] for r in rows if r["market_type"] == "total" and r["selection"] == "over"}
    lines = [q for q in prices if q["market_type"] == "total" and q["selection"] == "over" and q["line"] in over]
    if lines:
        main = min(lines, key=lambda q: (abs(q["mid"] - 0.5), q["line"]))
        y = hs + as_ > main["line"]                      # soccer lines are x.5: no push
        p = over[main["line"]]
        out["total"] = {"model": _ll(p if y else 1 - p), "market": _ll(main["mid"] if y else 1 - main["mid"]),
                        "p": p, "y": y, "line": main["line"]}
    btts = next((r["probability"] for r in rows if r["market_type"] == "btts" and r["selection"] == "btts_yes"), None)
    if btts is not None:
        y = hs > 0 and as_ > 0
        q = next((q["mid"] for q in prices if q["market_type"] == "btts" and q["selection"] == "btts_yes"), None)
        out["btts"] = {"model": _ll(btts if y else 1 - btts), "market": None if q is None else _ll(q if y else 1 - q),
                       "p": btts, "y": y}
    return out


def graded(store, league="NBA", days=14, now=None):
    """-> {market: [per-game {"model", "market", "p", "y"}]} over finished games (one per game per market)."""
    from ..models.soccer import regulation
    now = now or datetime.now(timezone.utc)
    latest = {}
    for g in cached_rows(store, "games", {"league_id": league}):
        latest[g["game_id"]] = g
    games = [g for g in latest.values() if g["status"] == "final" and now - timedelta(days=days) <= _instant(g["scheduled_at"]) < now]
    per = {}
    for g in sorted(games, key=lambda g: g["scheduled_at"]):
        if league == "NBA":
            scored = score_nba_game(store, g)
        else:
            reg = regulation(g)
            scored = score_soccer_game(store, g, reg) if reg else {}
        for market, s in scored.items():
            per.setdefault(market, []).append(s)
    return per


def summarise(per):
    report = {}
    for market, items in per.items():
        model = [s["model"] for s in items]
        both = [s for s in items if s["market"] is not None]
        report[market] = {
            "n": len(items), "model_log_loss": round(sum(model) / len(model), 4),
            "vs_market": ({"n": len(both), "model": round(sum(s["model"] for s in both) / len(both), 4),
                           "market": round(sum(s["market"] for s in both) / len(both), 4),
                           **metrics.paired_difference([s["model"] for s in both], [s["market"] for s in both])}
                          if both else None),
            "calibration": metrics.calibration([pair for s in items for pair in (s.get("pairs") or [(s["p"], s["y"])])],
                                               bins=5)}
    return report


def scorecard(store, league="NBA", days=14, now=None):
    """-> {market: {"n", "model_log_loss", "market": {...paired...} or None, "calibration"}} over finished games."""
    return summarise(graded(store, league, days, now))


def describe(league, days, report):
    if not report:
        return f"{league}: no finished games with forecasts in the last {days} days."
    lines = [f"{league} scorecard, last {days} days — one forecast per game per market (last before tip-off):"]
    for market, r in sorted(report.items()):
        lines.append(f"  {market:<13} games {r['n']:<4} model log loss {r['model_log_loss']:.3f}")
        vm = r["vs_market"]
        if vm and vm.get("n"):
            verdict = {"A better": "model better", "B better": "MARKET better", "not distinguishable": "not distinguishable yet"}
            lines.append(f"      vs Kalshi closing price on {vm['n']} games: model {vm['model']:.3f} vs market {vm['market']:.3f} "
                         f"-> difference {vm['mean_difference']:+.3f} (±{vm['se']:.3f}): {verdict[vm['verdict']]}")
        else:
            lines.append("      no closing market prices for these games")
        cal = ", ".join(f"{c['band']}: {c['mean_p']:.2f}->{c['observed']:.2f} (n={c['n']})" for c in r["calibration"])
        lines.append(f"      calibration (predicted -> happened): {cal}")
    lines.append("Lower = better. A few games prove nothing: give it several weeks (hundreds of games).")
    return "\n".join(lines)
