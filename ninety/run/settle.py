"""settle: the AFTER slot. Record results, grade every frozen forecast, classify the error.

Grading (team markets):
- moneyline: win if the chosen team won (overtime included).
- total: over / under vs the line on total points INCLUDING overtime; a whole-number line
  can push.
- spread: the team's margin plus its handicap > 0 = win, = 0 = push.
- postponed / cancelled game -> void. Not final yet -> unresolved: nothing is written,
  it is graded on a later run.
Scores: probability the forecast gave to what happened, log loss and Brier score
(pushes and voids are not scored). For totals/spreads also z = how many standard
deviations the result was from the forecast.

Error classes (reviewer "rules-v1"). Same rules for wins AND losses: the class says how
the result relates to what the forecast knew and expected, not whether it "hit".
Checked in this order, first match wins:
  1. settlement  game void, or the result was corrected after an earlier grade
  2. data        the forecast was missing key inputs at its cutoff (starters unknown,
                 no injury snapshot, no history)
  3. late_info   starters known at tip differ from what the forecast saw
  4. rate_model  the result was far outside the forecast: |z| > 2, or (no distribution)
                 the outcome had under 10% probability
  5. variance    the result was within the forecast's normal range
`opportunity` (minutes / possessions) is used for player props later (C5).
"""
from datetime import datetime, timezone
import hashlib
import json
import math
from ..sports.nba import boxscore, slate

REVIEWER = "rules-v1"
VOID = {"postponed", "cancelled"}
CRITICAL_MISSING = ("starters unknown", "no injury snapshot", "no finished games")
Z_LIMIT = 2.0
SURPRISE = 0.10


def _instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def result_row(game, observed_at):
    status = "final" if game["status"] == "final" else game["status"] if game["status"] in VOID else None
    if status is None:
        return None
    content = {"game_id": game["game_id"], "status": status, "home_score": game["home_score"] if status == "final" else None,
               "away_score": game["away_score"] if status == "final" else None}
    revision = _hash(content)[:16]
    return {"id": f"result:{game['game_id']}:{revision}", "league_id": game["league_id"], **content,
            "revision": revision, "details": {"period": game.get("period")}, "source": game["source"],
            "observed_at": observed_at}


def grade(forecast, result, game):
    """-> (outcome, probability of that outcome)."""
    if result["status"] in VOID:
        return "void", None
    hs, as_ = result["home_score"], result["away_score"]
    p, push_p = forecast["probability"], forecast.get("push_probability") or 0.0
    market, sel, line = forecast["market_type"], forecast["selection"], forecast["line"]
    if market == "moneyline":
        won = (hs > as_) if sel == game["home_id"] else (as_ > hs)
        return ("win", p) if won else ("loss", 1 - p)
    if market == "total":
        total = hs + as_
        if total == line:
            return "push", push_p
        hit = total > line if sel == "over" else total < line
        return ("win", p) if hit else ("loss", max(0.0, 1 - p - push_p))
    if market == "spread":
        margin = (hs - as_) if sel == game["home_id"] else (as_ - hs)
        value = margin + line
        if value == 0:
            return "push", push_p
        return ("win", p) if value > 0 else ("loss", max(0.0, 1 - p - push_p))
    return "unresolved", None


def z_score(forecast, result, game):
    d = forecast.get("distribution") or {}
    if not d or result["status"] != "final":
        return None
    hs, as_ = result["home_score"], result["away_score"]
    if forecast["market_type"] == "total":
        return ((hs + as_) - (d["home_mean"] + d["away_mean"])) / d["total_sd"]
    margin, expected = hs - as_, d["home_mean"] - d["away_mean"]
    if forecast["market_type"] in ("spread", "moneyline"):
        return (margin - expected) / d["margin_sd"]
    return None


def starters_at_tip(store, game):
    tip = _instant(game["scheduled_at"])
    out = {}
    for team_id in (game["home_id"], game["away_id"]):
        rows = [r for r in store.select("availability", {"game_id": game["game_id"], "team_id": team_id,
                                                         "status": "starting"}, order_by="observed_at",
                                        descending=True, limit=50) if _instant(r["observed_at"]) <= tip]
        if rows:
            newest = rows[0]["observed_at"]
            out[team_id] = sorted(r["player_id"] for r in rows if r["observed_at"] == newest)
    return out


def classify(forecast, result, outcome, p_outcome, z, at_tip, corrected):
    if outcome == "void" or corrected:
        return "settlement"
    missing = " ".join(forecast.get("missing") or [])
    if any(item in missing for item in CRITICAL_MISSING):
        return "data"
    seen = (forecast.get("inputs") or {}).get("availability") or {}
    for team_id, starters in at_tip.items():
        if sorted((seen.get(team_id) or {}).get("starters") or []) != starters:
            return "late_info"
    if z is not None:
        return "rate_model" if abs(z) > Z_LIMIT else "variance"
    if p_outcome is not None and p_outcome < SURPRISE:
        return "rate_model"
    return "variance"


def review_row(forecast, result, game, at_tip, corrected):
    outcome, p_outcome = grade(forecast, result, game)
    scored = outcome in ("win", "loss") and p_outcome is not None
    y = 1.0 if outcome == "win" else 0.0
    z = z_score(forecast, result, game)
    metrics = {"role": (forecast.get("inputs") or {}).get("role"), "z": None if z is None else round(z, 3),
               "horizon": forecast["horizon"], "market_type": forecast["market_type"]}
    return {"review_id": "review:" + _hash([forecast["forecast_id"], result["id"], REVIEWER])[:32],
            "forecast_id": forecast["forecast_id"], "result_id": result["id"], "outcome": outcome,
            "probability_of_outcome": None if p_outcome is None else round(p_outcome, 6),
            "log_loss": round(-math.log(min(max(p_outcome, 1e-12), 1.0)), 6) if scored else None,
            "brier": round((forecast["probability"] - y) ** 2, 6) if scored else None,
            "crps": None,
            "error_class": classify(forecast, result, outcome, p_outcome, z, at_tip, corrected),
            "metrics": metrics, "reviewer_version": REVIEWER}


def settle_game(store, game, now):
    """-> (result row or None, review rows). Nothing for unfinished games."""
    result = result_row(game, now.isoformat())
    if result is None:
        return None, []
    forecasts = store.select("forecasts", {"game_id": game["game_id"]}, order_by="made_at", limit=1000)
    earlier = store.select("results", {"game_id": game["game_id"]}, limit=50)
    corrected = any(r["revision"] != result["revision"] for r in earlier)
    at_tip = starters_at_tip(store, game)
    return result, [review_row(f, result, game, at_tip, corrected) for f in forecasts]


def settle(store, run, day, now=None, fetch=None):
    now = now or datetime.now(timezone.utc)
    kw = {"fetch": fetch} if fetch else {}
    games = slate.pull(store, run, day, now=now, standings=False, **kw)
    boxscore.pull(store, run, games, now=now, **kw)
    reviews = []
    for game in games:
        result, rows = settle_game(store, game, now)
        if result is None:
            if store.select("forecasts", {"game_id": game["game_id"]}, limit=1):
                run.count("games_unresolved", 1)
            continue
        if not store.get("results", {"id": result["id"]}):
            store.insert("results", result)
            run.count("results_new", 1)
        known = store.get_many("reviews", [r["review_id"] for r in rows])
        fresh = [r for r in rows if r["review_id"] not in known]
        for i in range(0, len(fresh), 400):
            store.insert("reviews", fresh[i:i + 400])
        run.count("reviews_new", len(fresh))
        run.count("reviews_unchanged", len(rows) - len(fresh))
        reviews.extend(rows)
    return games, reviews


def summary(reviews):
    """Average scores by role (published vs shadow) and error-class counts."""
    out = {}
    for r in reviews:
        role = r["metrics"].get("role") or "?"
        s = out.setdefault(role, {"n": 0, "log_loss": 0.0, "brier": 0.0, "classes": {}, "outcomes": {}})
        s["outcomes"][r["outcome"]] = s["outcomes"].get(r["outcome"], 0) + 1
        s["classes"][r["error_class"]] = s["classes"].get(r["error_class"], 0) + 1
        if r["log_loss"] is not None:
            s["n"] += 1
            s["log_loss"] += r["log_loss"]
            s["brier"] += r["brier"]
    for s in out.values():
        if s["n"]:
            s["log_loss"] /= s["n"]
            s["brier"] /= s["n"]
    return out
