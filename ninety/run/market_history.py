"""market-history (roadmap H1): judge a totals-model version against Kalshi's own past prices.

The model is replayed through every stored finished game in time order (each game predicted from earlier games
only, as in training), then compared with the Kalshi quotes saved by sports/nba/kalshi_history.py:
- moneyline: P(home wins) vs the home market's mid at the last hourly candle before tip ("close") and 8 h
  before ("morning");
- game total: P(over) at Kalshi's main line (the stored line whose closing mid is nearest 50%), pushes skipped.
Paired log-loss differences (model minus market, same games) with a standard error, for the whole period and
for its first and second halves (an edge that only shows in one half is not an edge).

Caveat: the replay sees who actually played (absences from box scores), slightly more than a real pre-game
forecast knows, so these numbers flatter the model a little, never the market.
"""
import math
from ..models import metrics
from ..models.joint import grid_from
from ..models.outputs import ScoreDistribution

EPS = 1e-6
MAX_SPREAD = 0.10                    # a quote counts only with a real two-sided book


def _ll(p, y):
    return -math.log(min(max(p if y else 1 - p, EPS), 1 - EPS))


def _mid(q):
    if not q or q["ask"] - q["bid"] > MAX_SPREAD:
        return None
    return (q["bid"] + q["ask"]) / 2


def version_row(store, version_id=None, league_id="NBA"):
    from ..models.trainer import champion
    if version_id:
        row = store.get("model_versions", {"version_id": version_id})
        if row is None or row["kind"] != "totals":
            raise ValueError(f"no totals model version {version_id!r}")
        return row
    row = champion(store, "totals", league_id)
    if row is None:
        raise ValueError("no totals champion yet")
    return row


def replay_version(store, row, league_id="NBA"):
    """-> {game_id: {"at", "season", "dist": ScoreDistribution, "total", "margin"}} (walk-forward replay)."""
    from ..models.totals import TotalsParams, replay
    from ..models.trainer import totals_inputs
    games, boxes, absences, changes = totals_inputs(store, league_id)
    params = TotalsParams(**{k: v for k, v in row["params"].items() if k in TotalsParams.__dataclass_fields__})
    out = {}
    for r in replay(games, boxes, params, absences=absences, season_changes=changes):
        dist = ScoreDistribution(home_mean=r["exp_home"], away_mean=r["exp_away"],
                                 total_sd=row["params"]["sigma_total"], margin_sd=row["params"]["sigma_margin"])
        out[r["game_id"]] = {"at": r["scheduled_at"], "season": r["season"], "dist": dist,
                             "total": r["total"], "margin": r["margin"]}
    return out


def pairs(history, predictions):
    """-> {market: [(at, model loss, market loss)]} over games with both a prediction and a usable quote."""
    out = {}
    for gid, h in history["games"].items():
        pred = predictions.get(gid)
        if pred is None:
            continue
        grid = grid_from(pred["dist"])
        ml = h.get("moneyline") or {}
        if pred["margin"] != 0:
            y, p = pred["margin"] > 0, grid.p_home_win()
            for name in ("close", "morning"):
                mid = _mid(ml.get(name))
                if mid is not None:
                    out.setdefault(f"moneyline ({name})", []).append((pred["at"], _ll(p, y), _ll(mid, y)))
        quotes = [(abs(_mid(t["close"]) - 0.5), t["line"], _mid(t["close"])) for t in h.get("total") or []
                  if _mid(t.get("close")) is not None]
        if quotes:
            _, line, mid = min(quotes)
            if pred["total"] != line:
                over, _, push = grid.total(line)
                y, p = pred["total"] > line, over / max(1e-9, 1 - push)
                out.setdefault("total (close)", []).append((pred["at"], _ll(p, y), _ll(mid, y)))
    return out


def _summary(rows):
    model, market = [r[1] for r in rows], [r[2] for r in rows]
    return {"n": len(rows), "model": round(sum(model) / len(model), 4), "market": round(sum(market) / len(market), 4),
            **metrics.paired_difference(model, market)}


def judge(history, predictions):
    """-> {market: {"all": {...}, "first_half": {...}, "second_half": {...}, "from", "to"}}."""
    report = {}
    for market, rows in pairs(history, predictions).items():
        rows.sort()
        half = len(rows) // 2
        report[market] = {"all": _summary(rows), "from": rows[0][0][:10], "to": rows[-1][0][:10]}
        if half >= 2:
            report[market]["first_half"], report[market]["second_half"] = _summary(rows[:half]), _summary(rows[half:])
    return report


def describe(version_id, report):
    if not report:
        return "market-history: no stored Kalshi history matches the replayed games (run with --fetch first)."
    verdict = {"A better": "MODEL better", "B better": "MARKET better", "not distinguishable": "too close to call"}
    lines = [f"market-history for {version_id} — replayed model vs Kalshi's own past prices (lower log loss = better):"]
    for market, r in sorted(report.items()):
        a = r["all"]
        lines.append(f"  {market:<20} {a['n']:>5} games {r['from']}..{r['to']}: model {a['model']:.4f} vs market {a['market']:.4f} "
                     f"-> {a['mean_difference']:+.4f} (±{a['se']:.4f}) {verdict[a['verdict']]}")
        if "first_half" in r:
            lines.append(f"      first half {r['first_half']['mean_difference']:+.4f} (±{r['first_half']['se']:.4f}), "
                         f"second half {r['second_half']['mean_difference']:+.4f} (±{r['second_half']['se']:.4f})")
    lines.append("The replay knows who actually played, so it flatters the model slightly. An edge must show in BOTH halves.")
    return "\n".join(lines)
