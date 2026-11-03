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
from ..times import instant as _instant

EPS = 1e-6


def _ll(p):
    return -math.log(min(max(p, EPS), 1 - EPS))


def game_rows(store, table, game, memo=None):
    """A game's forecasts (made_at order) or matched Kalshi snapshots (observed_at order), read once per
    `memo` dict: the scorecard and the closing-line check share the same reads."""
    key = (table, game["game_id"])
    if memo is not None and key in memo:
        return memo[key]
    if table == "forecasts":
        rows = store.select_all("forecasts", {"game_id": game["game_id"]}, order_by="made_at")
    else:   # every row (paged): a single read is capped at 1,000 and a game with props (C17) can pass that
        rows = store.select_all("price_snapshots", {"game_id": game["game_id"], "venue": "kalshi", "match_status": "matched"},
                                order_by="observed_at")
    if memo is not None:
        memo[key] = rows
    return rows


def final_batch(store, game, role="published", all_rows=None, memo=None):
    """Team-market rows of `role` from the newest batch made before tip-off (per model family)."""
    tip = _instant(game["scheduled_at"])
    if all_rows is None:
        all_rows = game_rows(store, "forecasts", game, memo)
    rows = [r for r in all_rows
            if (r["inputs"] or {}).get("role") == role and not r["market_type"].startswith("player_")
            and _instant(r["made_at"]) < tip]
    newest = {}
    for r in rows:
        newest[r["model_version"].split("-v")[0]] = r["inputs_hash"]
    keep = set(newest.values())
    return [r for r in rows if r["inputs_hash"] in keep]


def closing_prices(store, game, memo=None):
    """Newest Kalshi snapshot per instrument before tip-off -> list of rows with a usable mid."""
    tip = _instant(game["scheduled_at"])
    best = {}
    for r in game_rows(store, "price_snapshots", game, memo):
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
    closing = {}
    for q in prices:                                     # ONE line per player x stat: the main line (mid nearest 50%),
        if q["market_type"] in stat_of and q.get("player_id"):     # so a player with many lines isn't counted many times
            key = (q["market_type"], q["player_id"])     # (AUDIT-3 F9)
            if key not in closing or abs(q["mid"] - 0.5) < abs(closing[key]["mid"] - 0.5):
                closing[key] = q
    closing = list(closing.values())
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


def score_nba_game(store, game, memo=None):
    all_rows = game_rows(store, "forecasts", game, memo)
    rows, prices = final_batch(store, game, all_rows=all_rows), closing_prices(store, game, memo)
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
            if mh + ma > 0:                              # two zero mids: no usable book (AUDIT-3 F11)
                pm = mh / (mh + ma)
                market = _ll(pm if home_won else 1 - pm)
        out["moneyline"] = {"model": model, "market": market, "p": p, "y": home_won}
        # C13/C25 shadows: model + market at forecast time, 50/50 (moneyline_blend) and 20/80 (moneyline_blend20)
        for name, version in (("moneyline_blend", "market-blend-nba-v1-w50"), ("moneyline_blend20", "market-blend-nba-v1-w20")):
            mine = [r for r in all_rows if r["model_version"] == version]
            blend = {r["selection"]: r for r in final_batch(store, game, "shadow_blend", mine) if r["market_type"] == "moneyline"}
            if game["home_id"] in blend:
                pb = blend[game["home_id"]]["probability"]
                mix = blend[game["home_id"]]["distribution"] or {}
                out[name] = {"model": _ll(pb if home_won else 1 - pb), "market": market, "p": pb, "y": home_won,
                             "mix": (mix.get("model_p_home"), mix.get("market_p_home"))}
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


def score_soccer_game(store, game, result, memo=None):
    rows, prices = final_batch(store, game, memo=memo), closing_prices(store, game, memo)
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


def graded(store, league="NBA", days=14, now=None, memo=None):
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
            scored = score_nba_game(store, g, memo)
        else:
            reg = regulation(g)
            scored = score_soccer_game(store, g, reg, memo) if reg else {}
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
        sweep = blend_sweep(items)
        if sweep:
            report[market]["sweep"] = sweep
    return report


def blend_sweep(items, weights=(0.0, 0.1, 0.2, 0.3, 0.5, 0.7, 1.0)):
    """C25 diagnostic: log loss of w x model + (1 - w) x market (both as seen at forecast time, stored in each
    shadow row) for several model weights, on the same games. In-sample: shows the shape, the live w20
    shadow is the honest test. -> [(w, log loss)] or []."""
    mixes = [(s["mix"], s["y"]) for s in items if s.get("mix") and None not in s["mix"]]
    if not mixes:
        return []
    out = []
    for w in weights:
        losses = [_ll(p if y else 1 - p) for (m, k), y in mixes for p in [w * m + (1 - w) * k]]
        out.append((w, round(sum(losses) / len(losses), 4)))
    return out


# C25 closing line value: did Kalshi's price move TOWARD the model after its FIRST pre-tip forecast?
# Results take hundreds of games to judge; price moves show an edge (or its absence) much sooner,
# because the closing price is the best estimate there is. Per line: side = the model's side of the
# price at forecast time (+1 above, -1 below); clv = side x (closing mid - mid then), probability points.
ACT = 0.03                                  # "would act": model and price at least 3 points apart
CLV_SELECTIONS = {"moneyline": "home", "total": "over", "btts": "btts_yes", "1x2": None}   # one side per pair


def _mid(r):
    if r["yes_bid"] is None or r["yes_ask"] is None or r["yes_ask"] - r["yes_bid"] > 0.10:
        return None
    return (r["yes_bid"] + r["yes_ask"]) / 2


def _price_at(history, at):
    """Newest snapshot at/before `at` (prices are stored only when they change) -> mid or None."""
    then = [r for r in history if _instant(r["observed_at"]) <= at]
    return _mid(then[-1]) if then else None


def clv_game(store, game, memo=None):
    """-> {market: {"clv": mean, "act": mean over would-act lines or None, "lines", "act_lines"}} for one game."""
    from ..run.forecast import PROP_MARKETS
    from ..sports.nba.kalshi_props import prob_over
    tip = _instant(game["scheduled_at"])
    history = {}
    for r in game_rows(store, "price_snapshots", game, memo):
        if _instant(r["observed_at"]) < tip:
            history.setdefault(r["instrument"], []).append(r)
    if not history:
        return {}
    first = {}
    for r in game_rows(store, "forecasts", game, memo):
        if (r["inputs"] or {}).get("role") == "published" and _instant(r["made_at"]) < tip:
            key = (r["market_type"], r["player_id"]) if r["player_id"] else (r["market_type"], r["selection"], r["line"])
            first.setdefault(key, r)               # made_at order: the first forecast of each line wins
    props = set(PROP_MARKETS.values())
    lines = {}
    for snaps in history.values():
        q = snaps[0]
        market, sel = q["market_type"], q["selection"]
        if market in props and q.get("player_id"):
            f = first.get((market, q["player_id"]))
            p = prob_over(f, q["line"]) if f else None
            name = "props"
        elif market in CLV_SELECTIONS:
            want = CLV_SELECTIONS[market]
            if (want == "home" and sel != game["home_id"]) or (want not in (None, "home") and sel != want):
                continue
            f = first.get((market, sel, q["line"]))
            p = f["probability"] if f else None
            name = "match_result" if market == "1x2" else market
        else:
            continue
        if p is None:
            continue
        then, close = _price_at(snaps, _instant(f["made_at"])), _mid(snaps[-1])
        if then is None or close is None or p == then:
            continue
        clv = (close - then) * (1 if p > then else -1)
        lines.setdefault(name, []).append((clv, abs(p - then) >= ACT))
    out = {}
    for name, vals in lines.items():
        act = [c for c, a in vals if a]
        out[name] = {"clv": sum(c for c, _ in vals) / len(vals), "lines": len(vals),
                     "act": sum(act) / len(act) if act else None, "act_lines": len(act)}
    return out


def _mean_se(values):
    n = len(values)
    mean = sum(values) / n
    return mean, ((sum((v - mean) ** 2 for v in values) / max(1, n - 1)) ** 0.5 / n ** 0.5 if n > 1 else None)


def closing_line_value(store, league="NBA", days=14, now=None, memo=None):
    """-> {market: {"games", "lines", "clv", "se", "act": {...} or None, "verdict"}} over finished games
    (one item per game per market: a game's lines move together)."""
    now = now or datetime.now(timezone.utc)
    latest = {g["game_id"]: g for g in cached_rows(store, "games", {"league_id": league})}
    per = {}
    for g in sorted(latest.values(), key=lambda g: g["scheduled_at"]):
        if g["status"] == "final" and now - timedelta(days=days) <= _instant(g["scheduled_at"]) < now:
            for market, item in clv_game(store, g, memo).items():
                per.setdefault(market, []).append(item)
    report = {}
    for market, items in per.items():
        mean, se = _mean_se([s["clv"] for s in items])
        acts = [s["act"] for s in items if s["act"] is not None]
        act = None
        if acts:
            a_mean, a_se = _mean_se(acts)
            act = {"games": len(acts), "lines": sum(s["act_lines"] for s in items), "clv": a_mean, "se": a_se}
        report[market] = {"games": len(items), "lines": sum(s["lines"] for s in items), "clv": mean, "se": se,
                          "act": act, "verdict": _clv_verdict(mean, se)}
    return report


def _clv_verdict(mean, se):
    if se is None or se == 0:
        return "too few games"
    return ("price moves TOWARD the model" if mean - 2 * se > 0 else
            "price moves AWAY from the model" if mean + 2 * se < 0 else "not clear yet")


def describe_clv(league, days, report):
    if not report:
        return f"{league} closing-line check: no finished games with a forecast and two Kalshi prices in the last {days} days."
    lines = [f"{league} closing-line check, last {days} days — after the model's FIRST forecast, did Kalshi's price move toward it?"]
    for market, r in sorted(report.items()):
        se = f" ±{100 * r['se']:.1f}" if r["se"] is not None else ""
        lines.append(f"  {market:<13} games {r['games']:<4} lines {r['lines']:<5} average move {100 * r['clv']:+.2f} pts{se}: {r['verdict']}")
        a = r["act"]
        if a:
            ase = f" ±{100 * a['se']:.1f}" if a["se"] is not None else ""
            lines.append(f"      where the model disagreed by {100 * ACT:.0f}+ pts ({a['lines']} lines, {a['games']} games): "
                         f"{100 * a['clv']:+.2f} pts{ase}: {_clv_verdict(a['clv'], a['se'])}")
    lines.append("Positive = the market later agreed with the model (the sign of a real edge). 0 = the price did not move.")
    return "\n".join(lines)


def scorecard(store, league="NBA", days=14, now=None, memo=None):
    """-> {market: {"n", "model_log_loss", "market": {...paired...} or None, "calibration"}} over finished games.
    Pass the same `memo` dict to closing_line_value to reuse this call's reads."""
    return summarise(graded(store, league, days, now, memo))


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
        if r.get("sweep"):
            lines.append("      model weight vs market (same games, in-sample): "
                         + ", ".join(f"{w:.0%} model {ll:.3f}" for w, ll in r["sweep"]))
    lines.append("Lower = better. A few games prove nothing: give it several weeks (hundreds of games).")
    return "\n".join(lines)
