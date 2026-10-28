"""AI postgame reviewer (R4, roadmap P4.3), run at settle time.

Only for forecasts that were explained before the game (the main lines: favourite, main total,
main spread), so the cost stays small. The AI sees the frozen BEFORE slot, the AFTER slot and
the deterministic error class chosen by code, and writes discrepancies, supported diagnostics,
hypotheses to test later, and what one game cannot tell us. It cannot change the grade or the
error class. Output is validated like the reasoner's; if it fails (or the AI is off), the review
simply has no AI part. The deterministic grade and class are always there.
"""
from ..ai import assemble
from ..ai.client import AIClient, AIError
from ..ai.validate import validate
from ..sports.nba import teams

MAX_TOKENS = 1400               # was 700: 64% of reviews were cut off mid-JSON (failed, still billed)


def _name(x):
    t = teams.team(x)
    return t.name if t else x


def metrics_for(forecast, result, review):
    hs, as_ = result["home_score"], result["away_score"]
    m = {"p_selection": {"value": forecast["probability"], "kind": "probability"},
         "home_score": {"value": hs, "kind": "count"}, "away_score": {"value": as_, "kind": "count"},
         "total_points": {"value": hs + as_, "kind": "points"}, "margin_home": {"value": hs - as_, "kind": "points"}}
    d = forecast.get("distribution") or {}
    if d.get("home_mean") is not None:
        m["exp_total"] = {"value": d["home_mean"] + d["away_mean"], "kind": "points"}
        m["exp_margin_home"] = {"value": d["home_mean"] - d["away_mean"], "kind": "points"}
    if forecast["line"] is not None:
        m["line"] = {"value": forecast["line"], "kind": "points"}
    if review["log_loss"] is not None:
        m["log_loss"] = {"value": review["log_loss"], "kind": "points"}
    if review["metrics"].get("z") is not None:
        m["z"] = {"value": review["metrics"]["z"], "kind": "points"}
    return m


def packet_for(forecast, result, review, game, metrics):
    sel = forecast["selection"]
    return {"game": f"{_name(game['away_id'])} at {_name(game['home_id'])}",
            "before": {"market": forecast["market_type"], "selection": _name(sel), "line_metric": "line" if forecast["line"] is not None else None,
                       "probability_metric": "p_selection", "horizon": forecast["horizon"],
                       "missing_at_cutoff": forecast["missing"],
                       "pregame_explanation": forecast.get("reasoning")},
            "after": {"outcome": review["outcome"], "error_class_by_code": review["error_class"],
                      "overtime": ((result.get("details") or {}).get("period") or 0) > 4},
            "metrics": metrics}


def wants_review(forecast):
    return ((forecast.get("inputs") or {}).get("role") == "published" and forecast.get("reasoning_json")
            and forecast["market_type"] in ("moneyline", "total", "spread") and forecast["league_id"] == "NBA")


def review_fields(store, run, settings, forecast, result, review, game, client=None):
    """-> {"ai_review": ..., "prompt_hash": ...} to put on the review row before it is stored."""
    metrics = metrics_for(forecast, result, review)
    data = packet_for(forecast, result, review, game, metrics)
    assembled = assemble.assemble("reviewer", "nba", forecast["market_type"], data)
    assemble.register(store, assembled)
    try:
        if client is None:
            from ..settings import Settings
            client = AIClient(settings or Settings(), store, run)
        # A10: low priority - the grade and error class (code) always exist; the AI's words are extra
        result_ai = client.complete_json(assemble.messages(assembled), role="reviewer", max_tokens=MAX_TOKENS,
                                         prompt_hash=assembled["prompt_hash"], priority="low")
        errors = validate("reviewer", result_ai.content, metrics, [_name(game["home_id"]), _name(game["away_id"])])
        if errors:
            run.count("ai_reviews_rejected", 1)
            return {"ai_review": {"source": "rejected", "errors": errors}, "prompt_hash": assembled["prompt_hash"]}
        run.count("ai_reviews", 1)
        return {"ai_review": {"source": "ai", "model": result_ai.model, "output": result_ai.content},
                "prompt_hash": assembled["prompt_hash"]}
    except AIError as exc:
        return {"ai_review": {"source": "none", "errors": [str(exc)[:200]]}, "prompt_hash": assembled["prompt_hash"]}
