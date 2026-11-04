"""Brain report (roadmap P7.4 + P2.5 basics): how have the frozen forecasts done?

For graded forecasts in a time window, per league x role (published = shown, shadow = challenger):
- n, log loss with standard error, Brier, accuracy, calibration bands, outcomes, error classes.
- vs market: for the same forecasts that had a matched price BEFORE they were made, the market's
  probability = mid of bid/ask for that outcome, normalised across the market's outcomes (so the
  bookmaker margin is removed). Both are scored on exactly the same forecasts, so the comparison is
  fair; with few forecasts the difference is noise and the report says so.
- AI spend this month.
One week proves little: the report always prints n and the error range.
"""
from datetime import datetime, timedelta, timezone
import math
from ..ai.client import month_spend
from . import value
from ..times import instant as _instant

EPS = 1e-6


def _summary(pairs):
    from ..models import metrics
    return metrics.summary(pairs)


def clustered_se(values, clusters):
    """Standard error of the mean of `values` when rows of the same cluster (game) move together.
    AUDIT-3 F10: alternate lines, both sides and every re-forecast of one game are NOT independent, so the
    plain per-row error bar was too small. Each game counts once in the spread (cluster-robust SE)."""
    n = len(values)
    if n == 0:
        return None
    mean = sum(values) / n
    sums = {}
    for v, c in zip(values, clusters):
        sums[c] = sums.get(c, 0.0) + (v - mean)
    g = len(sums)
    if g < 2:
        return None
    return (sum(x * x for x in sums.values()) * g / (g - 1)) ** 0.5 / n


def _scored(rows):
    """rows: [(probability, happened, game_id)] -> summary with the error bar grouped by game."""
    from ..models import metrics
    out = _summary([(p, y) for p, y, _ in rows])
    if rows:
        se = clustered_se(metrics.log_losses([(p, y) for p, y, _ in rows]), [gid for _, _, gid in rows])
        out["log_loss_se"] = round(se, 5) if se is not None else None
        out["games"] = len({gid for _, _, gid in rows})
    return out


def market_probability(store, forecast, game, cache):
    """De-vigged market probability for the forecast's outcome at its made_at, or None."""
    key = forecast["game_id"]
    if key not in cache:
        cache[key] = value.game_prices(store, key, match_status="matched")
    moment = _instant(forecast["made_at"])
    best = {}
    for r in cache[key]:
        if _instant(r["observed_at"]) <= moment:
            best[(r["venue"], r["instrument"])] = r
    prices = list(best.values())

    def mid(selection):
        f = dict(forecast, selection=selection)
        quotes = [q for q in value.quote_for(f, prices, game) if q["ask"] is not None and q["bid"] is not None]
        return (quotes[0]["ask"] + quotes[0]["bid"]) / 2 if quotes else None
    market = forecast["market_type"]
    if market == "moneyline":
        outcomes = [game["home_id"], game["away_id"]]
    elif market == "1x2":
        outcomes = [game["home_id"], "draw", game["away_id"]]
    elif market == "total":
        outcomes = ["over", "under"]
    elif market == "btts":
        return None                      # BTTS "no" has its own row; keep the report to clear cases for now
    else:
        return None
    mids = {o: mid(o) for o in outcomes}
    if any(v is None for v in mids.values()):
        return None
    total = sum(mids.values())
    if total <= 0:
        return None
    return min(max(mids[forecast["selection"]] / total, EPS), 1 - EPS)


def build(store, days=7, league=None, now=None):
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    from .settle import current_reviews
    reviews = current_reviews([r for r in store.select_all("reviews", order_by="created_at")
                               if _instant(r["created_at"]) >= since])     # a corrected grade replaces the old one
    forecasts = store.get_many("forecasts", [r["forecast_id"] for r in reviews]) if reviews else {}
    games, cache = {}, {}
    groups = {}
    for r in reviews:
        f = forecasts.get(r["forecast_id"])
        if f is None or (league and f["league_id"] != league):
            continue
        role = (f["inputs"] or {}).get("role", "?")
        g = groups.setdefault((f["league_id"], role), {"pairs": [], "outcomes": {}, "classes": {}, "market": [],
                                                       "by": {}})
        g["outcomes"][r["outcome"]] = g["outcomes"].get(r["outcome"], 0) + 1
        g["classes"][r["error_class"]] = g["classes"].get(r["error_class"], 0) + 1
        if r["outcome"] not in ("win", "loss"):
            continue
        happened = r["outcome"] == "win"
        g["pairs"].append((f["probability"], happened, f["game_id"]))
        g["by"].setdefault((f["model_version"], f["market_type"]), []).append((f["probability"], happened, f["game_id"]))
        if role == "published" and f["market_type"] in ("moneyline", "1x2", "total"):
            if f["game_id"] not in games:
                rows = store.select("games", {"game_id": f["game_id"]}, order_by="observed_at", descending=True, limit=1)
                games[f["game_id"]] = rows[0] if rows else None
            game = games[f["game_id"]]
            if game:
                mp = market_probability(store, f, game, cache)
                if mp is not None:
                    g["market"].append((f["probability"], mp, happened, f["game_id"]))
    out = {}
    for key, g in groups.items():
        entry = {"model": _scored(g["pairs"]), "outcomes": g["outcomes"], "classes": g["classes"],
                 "by_version_market": {k: _scored(v) for k, v in sorted(g["by"].items())}}
        if g["market"]:
            model_pairs = [(p, y) for p, _, y, _ in g["market"]]
            market_pairs = [(m, y) for _, m, y, _ in g["market"]]
            diffs = [(-math.log(max(p if y else 1 - p, EPS))) - (-math.log(max(m if y else 1 - m, EPS)))
                     for p, m, y, _ in g["market"]]
            mean = sum(diffs) / len(diffs)
            se = clustered_se(diffs, [gid for *_, gid in g["market"]])
            entry["vs_market"] = {"n": len(diffs), "games": len({gid for *_, gid in g["market"]}),
                                  "model": _summary(model_pairs), "market": _summary(market_pairs),
                                  "model_minus_market_log_loss": round(mean, 4),
                                  "se": round(se, 4) if se is not None else None}
        out[key] = entry
    return {"days": days, "since": since.isoformat(), "groups": out, "ai_spend_month": round(month_spend(store, now), 4),
            "reviews": len(reviews)}


def _pm(se):
    return "±?" if se is None else f"±{se:.3f}"


def describe(report):
    lines = [f"Brain report — last {report['days']} days ({report['reviews']} graded forecasts). "
             f"AI spend this month ${report['ai_spend_month']:.4f}."]
    if not report["groups"]:
        lines.append("  Nothing graded yet in this window. Forecasts are graded the morning after games.")
    for (league, role), e in sorted(report["groups"].items()):
        m = e["model"]
        if m.get("n"):
            lines.append(f"  {league} {role:<9} n={m['n']:<4} ({m['games']} games) log loss {m['log_loss']:.3f} "
                         f"({_pm(m['log_loss_se'])})  Brier {m['brier']:.3f}  accuracy {m['accuracy']:.0%}")
            for (version, market), sub in e.get("by_version_market", {}).items():
                lines.append(f"      {market:<16} {version}: n={sub['n']} ({sub['games']} games) "
                             f"log loss {sub['log_loss']:.3f} ({_pm(sub['log_loss_se'])})")
        else:
            lines.append(f"  {league} {role:<9} nothing scored yet")
        lines.append(f"      outcomes {e['outcomes']}  error classes {e['classes']}")
        vm = e.get("vs_market")
        if vm:
            diff, se = vm["model_minus_market_log_loss"], vm["se"]
            verdict = ("too few games to judge" if se is None else
                       "better than the market" if diff + 2 * se < 0 else
                       "worse than the market" if diff - 2 * se > 0 else
                       "not distinguishable from the market yet")
            lines.append(f"      vs market (same {vm['n']} forecasts, {vm['games']} games): model "
                         f"{vm['model']['log_loss']:.3f} vs market {vm['market']['log_loss']:.3f} → difference "
                         f"{diff:+.3f} ({_pm(se)}): {verdict}")
        if role == "published" and m.get("calibration"):
            bands = ", ".join(f"{c['band']}: {c['mean_p']:.2f}→{c['observed']:.2f} (n={c['n']})" for c in m["calibration"])
            lines.append(f"      calibration (predicted→happened): {bands}")
    lines.append("Lower log loss / Brier = better. ± is grouped by game (lines of one game move together). "
                 "Small n = mostly noise; judge over many weeks.")
    return "\n".join(lines)
