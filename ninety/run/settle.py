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
from ..store.base import StoreError
from ..times import instant as _instant

REVIEWER = "rules-v1"
VOID = {"postponed", "cancelled"}
CRITICAL_MISSING = ("starters unknown", "no injury snapshot", "no finished games")
Z_LIMIT = 2.0
SURPRISE = 0.10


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


def grade(forecast, result, game, player_stat=None):
    """-> (outcome, probability of that outcome). player_stat: {player_id: value | "dnp" | "unresolved"}."""
    if result["status"] in VOID:
        return "void", None
    hs, as_ = result["home_score"], result["away_score"]
    p, push_p = forecast["probability"], forecast.get("push_probability") or 0.0
    market, sel, line = forecast["market_type"], forecast["selection"], forecast["line"]
    if market == "1x2":
        if sel == "draw":
            return ("win", p) if hs == as_ else ("loss", 1 - p)
        won = (hs > as_) if sel == game["home_id"] else (as_ > hs)
        return ("win", p) if won else ("loss", 1 - p)
    if market == "btts":
        both = hs > 0 and as_ > 0
        hit = both if sel == "btts_yes" else not both
        return ("win", p) if hit else ("loss", 1 - p)
    if market == "moneyline":
        won = (hs > as_) if sel == game["home_id"] else (as_ > hs)
        return ("win", p) if won else ("loss", 1 - p)
    if market == "total":
        total = hs + as_
        if total == line:
            return "push", push_p
        hit = total > line if sel == "over" else total < line
        return ("win", p) if hit else ("loss", max(0.0, 1 - p - push_p))
    if market == "corners_total":
        corners = (result.get("details") or {}).get("corners_total")
        if corners is None:
            return "unresolved", None
        if corners == line:
            return "push", push_p          # a whole-number line can land exactly (was graded as a loss)
        hit = corners > line if sel == "over" else corners < line
        return ("win", p) if hit else ("loss", 1 - p)
    if market == "team_total":
        team_id, direction = sel.split("|")
        points = hs if team_id == game["home_id"] else as_
        if points == line:
            return "push", push_p
        hit = points > line if direction == "over" else points < line
        return ("win", p) if hit else ("loss", max(0.0, 1 - p - push_p))
    if market.startswith("player_"):
        stat = player_stat.get(forecast["player_id"]) if player_stat else None
        if stat is None or stat == "unresolved":
            return "unresolved", None
        if stat == "dnp":
            return "void", None
        if stat == line:
            return "push", push_p
        hit = stat > line if sel == "over" else stat < line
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
    if not d or result["status"] != "final" or forecast["market_type"] not in ("total", "spread", "moneyline"):
        return None
    if d.get("family") == "poisson":
        return None          # z for few goals is misleading; soccer misses use the outcome probability instead
    if "home_mean" not in d or "total_sd" not in d:
        return None          # e.g. the market-blend shadow (C13) stores its blend inputs, not a score distribution
    hs, as_ = result["home_score"], result["away_score"]
    if forecast["market_type"] == "total":
        return ((hs + as_) - (d["home_mean"] + d["away_mean"])) / d["total_sd"]
    margin, expected = hs - as_, d["home_mean"] - d["away_mean"]
    if forecast["market_type"] in ("spread", "moneyline"):
        return (margin - expected) / d["margin_sd"]
    return None


PROP_STATS = {"player_points": ("pts",), "player_rebounds": ("reb",), "player_assists": ("ast",),
              "player_threes": ("fg3m",), "player_pra": ("pts", "reb", "ast")}


def player_lines(store, game_id):
    """{player_id: latest box-score row} for one game."""
    latest = {}
    for r in store.select("player_game_logs", {"game_id": game_id}, order_by="observed_at", limit=1000):
        latest[r["player_id"]] = r
    return latest


FULL_BOX = 10      # a team's box score counts as complete only with this many player lines: ESPN lists every
                   # active player (13+, DNPs included), so 5 could be a partial feed (AUDIT-3 F13)


def prop_value(lines, forecast):
    row = lines.get(forecast["player_id"])
    if row is None:
        # not in the box score at all: inactive (= did not play, the prop voids) once his team's box score is
        # in; before that we can't tell, so it waits (was: ungraded forever)
        team = (forecast.get("inputs") or {}).get("team_id")
        team_rows = sum(1 for r in lines.values() if r["team_id"] == team)
        return "dnp" if team and team_rows >= FULL_BOX else "unresolved"
    if row["did_not_play"]:
        return "dnp"
    parts = [(row["stats"] or {}).get(k) for k in PROP_STATS[forecast["market_type"]]]
    return "unresolved" if any(v is None for v in parts) else sum(parts)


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


def classify(forecast, result, outcome, p_outcome, z, at_tip, corrected, minutes=None):
    if outcome == "void" or corrected:
        return "settlement"
    missing = " ".join(forecast.get("missing") or [])
    if any(item in missing for item in CRITICAL_MISSING):
        return "data"
    inputs = forecast.get("inputs") or {}
    if "starters_seen" in inputs:                                 # C11b rows
        seen = {t: {"starters": s} for t, s in inputs["starters_seen"].items()}
    else:
        seen = inputs.get("availability") or {}                    # rows frozen before C11b
    for team_id, starters in at_tip.items():
        if sorted((seen.get(team_id) or {}).get("starters") or []) != starters:
            return "late_info"
    inputs = forecast.get("inputs") or {}
    if minutes is not None and inputs.get("minutes_mean") is not None and inputs.get("minutes_sd"):
        if abs(minutes - inputs["minutes_mean"]) > Z_LIMIT * inputs["minutes_sd"]:
            return "opportunity"             # minutes far outside what the forecast expected
    if z is not None:
        return "rate_model" if abs(z) > Z_LIMIT else "variance"
    if p_outcome is not None and p_outcome < SURPRISE:
        return "rate_model"
    return "variance"


def review_row(forecast, result, game, at_tip, corrected, lines=None):
    player_stat, minutes = None, None
    if forecast["market_type"].startswith("player_"):
        player_stat = {forecast["player_id"]: prop_value(lines or {}, forecast)}
        row = (lines or {}).get(forecast["player_id"])
        if row and not row["did_not_play"] and row["minutes_seconds"] is not None:
            minutes = row["minutes_seconds"] / 60
        at_tip = {}                               # starters checks apply to team markets
    outcome, p_outcome = grade(forecast, result, game, player_stat)
    if outcome == "unresolved":
        return None
    scored = outcome in ("win", "loss") and p_outcome is not None
    y = 1.0 if outcome == "win" else 0.0
    z = z_score(forecast, result, game)
    metrics = {"role": (forecast.get("inputs") or {}).get("role"), "z": None if z is None else round(z, 3),
               "horizon": forecast["horizon"], "market_type": forecast["market_type"]}
    error_class = classify(forecast, result, outcome, p_outcome, z, at_tip, corrected, minutes)
    if error_class == "data":
        # the label stays "data" (inputs were missing), but also record what the result says about the
        # model itself, so missing starters don't hide every model / luck signal
        complete = dict(forecast, missing=[])
        metrics["class_if_inputs_complete"] = classify(complete, result, outcome, p_outcome, z, at_tip, corrected, minutes)
    return {"review_id": "review:" + _hash([forecast["forecast_id"], result["id"], REVIEWER])[:32],
            "forecast_id": forecast["forecast_id"], "result_id": result["id"], "outcome": outcome,
            "probability_of_outcome": None if p_outcome is None else round(p_outcome, 6),
            "log_loss": round(-math.log(min(max(p_outcome, 1e-12), 1.0)), 6) if scored else None,
            "brier": round((forecast["probability"] - y) ** 2, 6) if scored else None,
            "crps": None,
            "error_class": error_class,
            "metrics": metrics, "reviewer_version": REVIEWER}


def _insert_result(store, run, result):
    """Insert a result; if another run (e.g. the autopilot catching up) stored the same result a moment
    earlier, that is fine: same id = same game, status and score (the id is a hash of them)."""
    try:
        store.insert("results", result)
        run.count("results_new", 1)
    except StoreError:
        if store.get("results", {"id": result["id"]}) is None:
            raise
        run.count("results_stored_by_other_run", 1)


def soccer_result_row(game, observed_at):
    """Soccer results use the 90-MINUTE score (markets settle on it); final incl. extra time kept in details.
    A final whose 90-minute score is unknown returns None: graded later, never on the wrong score."""
    from ..models.soccer import regulation
    status = "final" if game["status"] == "final" else game["status"] if game["status"] in VOID else None
    if status is None:
        return None
    score = regulation(game) if status == "final" else None
    if status == "final" and score is None:
        return None
    content = {"game_id": game["game_id"], "status": status, "home_score": score[0] if score else None,
               "away_score": score[1] if score else None}
    revision = _hash(content)[:16]
    return {"id": f"result:{game['game_id']}:{revision}", "league_id": game["league_id"], **content,
            "revision": revision, "source": game["source"], "observed_at": observed_at,
            "details": {"scored_on": "90 minutes", "final_home": game.get("home_score"),
                        "final_away": game.get("away_score"), "extra_time": (game.get("raw") or {}).get("extra_time"),
                        "shootout": (game.get("raw") or {}).get("shootout")}}


def settle_soccer(store, run, competition, day, now=None, fetch=None):
    from ..sports.soccer import slate as soccer_slate
    now = now or datetime.now(timezone.utc)
    kw = {"fetch": fetch} if fetch else {}
    games = soccer_slate.pull(store, run, competition, day, now=now, standings=False, **kw)
    from ..sports.soccer import boxscore as soccer_boxscore
    soccer_boxscore.pull(store, run, competition, games, now=now, **kw)      # player lines for new finals
    reviews = []
    for game in games:
        result = soccer_result_row(game, now.isoformat())
        if result is None:
            if store.select("forecasts", {"game_id": game["game_id"]}, limit=1):
                run.count("games_unresolved", 1)
            continue
        forecasts = store.select_all("forecasts", {"game_id": game["game_id"]}, order_by="made_at")
        earlier = store.select("results", {"game_id": game["game_id"]}, limit=50)
        corrected = any(r["revision"] != result["revision"] for r in earlier)
        if not store.get("results", {"id": result["id"]}):
            _insert_result(store, run, result)
        # corners are graded from team_game_stats (stored with the box score just pulled); not part of the
        # result row, so a late corner count can still grade later without a new result revision
        stats = store.select("team_game_stats", {"game_id": game["game_id"]}, order_by="observed_at", limit=20)
        per_team = {}
        for s in stats:
            if (s.get("stats") or {}).get("corners") is not None:
                per_team[s["team_id"]] = s["stats"]["corners"]
        grading = result
        if game["home_id"] in per_team and game["away_id"] in per_team:
            grading = {**result, "details": {**(result.get("details") or {}),
                                             "corners_total": per_team[game["home_id"]] + per_team[game["away_id"]]}}
        rows = [r for r in (review_row(f, grading, game, {}, corrected) for f in forecasts) if r is not None]
        known = store.get_many("reviews", [r["review_id"] for r in rows])
        fresh = new_reviews(rows, known)
        known.update(store.get_many("reviews", [r["review_id"] for r in fresh if r["review_id"] not in known]))
        fresh = [r for r in fresh if r["review_id"] not in known]
        for i in range(0, len(fresh), 400):
            store.insert("reviews", fresh[i:i + 400])
        run.count("reviews_new", len(fresh))
        run.count("reviews_unchanged", len(rows) - len(fresh))
        reviews.extend(rows)
    return games, reviews


def settle_game(store, game, now):
    """-> (result row or None, review rows, forecasts by id). Nothing for unfinished games."""
    result = result_row(game, now.isoformat())
    if result is None:
        return None, [], {}
    forecasts = store.select_all("forecasts", {"game_id": game["game_id"]}, order_by="made_at")
    earlier = store.select("results", {"game_id": game["game_id"]}, limit=50)
    corrected = any(r["revision"] != result["revision"] for r in earlier)
    at_tip = starters_at_tip(store, game)
    lines = player_lines(store, game["game_id"]) if any(f["market_type"].startswith("player_") for f in forecasts) else {}
    rows = [review_row(f, result, game, at_tip, corrected, lines) for f in forecasts]
    return result, [r for r in rows if r is not None], {f["forecast_id"]: f for f in forecasts}


def settle(store, run, day, now=None, fetch=None, settings=None, review_client=None, ai_reviews=True):
    now = now or datetime.now(timezone.utc)
    kw = {"fetch": fetch} if fetch else {}
    games = slate.pull(store, run, day, now=now, standings=False, **kw)
    boxscore.pull(store, run, games, now=now, **kw)
    reviews = []
    for game in games:
        result, rows, by_id = settle_game(store, game, now)
        if result is None:
            if store.select("forecasts", {"game_id": game["game_id"]}, limit=1):
                run.count("games_unresolved", 1)
            continue
        if not store.get("results", {"id": result["id"]}):
            _insert_result(store, run, result)
        known = store.get_many("reviews", [r["review_id"] for r in rows])
        fresh = new_reviews(rows, known)
        known.update(store.get_many("reviews", [r["review_id"] for r in fresh if r["review_id"] not in known]))
        fresh = [r for r in fresh if r["review_id"] not in known]
        if ai_reviews and result["status"] == "final":
            from . import review as ai_review
            for r in fresh:
                f = by_id.get(r["forecast_id"])
                if f and r["outcome"] in ("win", "loss") and ai_review.wants_review(f):
                    r.update(ai_review.review_fields(store, run, settings, f, result, r, game, client=review_client))
        for i in range(0, len(fresh), 400):
            store.insert("reviews", fresh[i:i + 400])
        run.count("reviews_new", len(fresh))
        run.count("reviews_unchanged", len(rows) - len(fresh))
        reviews.extend(rows)
    return games, reviews


def new_reviews(rows, known):
    """Rows not stored yet. A stored review whose grade CHANGED (a corrected stat or corner count across the line)
    is never rewritten: the corrected grade is appended under its own id, pointing at the one it replaces (F5)."""
    fresh = []
    for r in rows:
        old = known.get(r["review_id"])
        if old is None:
            fresh.append(r)
        elif (old["outcome"], old["probability_of_outcome"]) != (r["outcome"], r["probability_of_outcome"]):
            fresh.append({**r, "review_id": "review:" + _hash([r["review_id"], r["outcome"], r["probability_of_outcome"]])[:32],
                          "metrics": {**r["metrics"], "corrects": r["review_id"]}})
    return fresh


def current_reviews(reviews):
    """Newest review per forecast (a corrected grade replaces the earlier one in every average)."""
    latest = {}
    for r in sorted(reviews, key=lambda r: r.get("created_at") or ""):
        latest[r["forecast_id"]] = r
    return list(latest.values())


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
