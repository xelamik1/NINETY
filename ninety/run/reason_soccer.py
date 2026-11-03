"""Pick reasoner (R2) for soccer forecasts at freeze time (roadmap P10.9).

Same contract as run/reason.py (NBA): the numbers are computed first and frozen; the AI only explains
them, its output is validated (every number must be a supplied one), and the deterministic template is
stored whenever the AI is off, over budget, fails, or writes something that doesn't validate.
Soccer packets carry no line-ups or injuries (the model doesn't use them yet), and say so.
"""
from ..ai import assemble
from ..ai.client import AIClient, AIError
from ..ai.validate import band_word, template_reasoning, validate
from . import value

MAX_TOKENS = 1200               # was 700: long replies were cut off mid-JSON
MARKET_LAYER = {"1x2": "match_result", "btts": "btts", "total": "soccer_total", "spread": "soccer_spread"}


def metrics_for(row, game, grid, home_mean, away_mean, price):
    home, draw, away = grid.one_x_two()
    m = {"p_selection": {"value": row["probability"], "kind": "probability"},
         "p_home_win": {"value": round(home, 4), "kind": "probability"},
         "p_draw": {"value": round(draw, 4), "kind": "probability"},
         "p_away_win": {"value": round(away, 4), "kind": "probability"},
         "p_both_teams_score": {"value": round(grid.btts(), 4), "kind": "probability"},
         "exp_goals_home": {"value": round(home_mean, 2), "kind": "goals"},
         "exp_goals_away": {"value": round(away_mean, 2), "kind": "goals"},
         "exp_total_goals": {"value": round(home_mean + away_mean, 2), "kind": "goals"}}
    if row["line"] is not None:
        m["line"] = {"value": row["line"], "kind": "goals"}
        if row["market_type"] == "total":
            m["expected_minus_line"] = {"value": round(home_mean + away_mean - row["line"], 2), "kind": "goals"}
        elif row["market_type"] == "spread":
            margin = home_mean - away_mean if row["selection"] == game["home_id"] else away_mean - home_mean
            m["expected_margin_plus_handicap"] = {"value": round(margin + row["line"], 2), "kind": "goals"}
    if price and price.get("best"):
        best = price["best"]
        m["ask"] = {"value": best["ask"], "kind": "price"}
        m["fee"] = {"value": best["fee"], "kind": "price"}
        m["edge"] = {"value": round(best["edge"], 4), "kind": "probability"}
    return m


def ai_packet(row, game, names, metrics, price):
    selection = {"btts_yes": "both teams score", "btts_no": "not both teams score"}.get(
        row["selection"], names.get(row["selection"], row["selection"]))
    return {"match": f"{names[game['home_id']]} v {names[game['away_id']]} ({game['league_id']})",
            "settles_on": "regulation and stoppage time; extra time and penalties do not count",
            "forecast": {"market": row["market_type"], "selection": selection,
                         "line_metric": "line" if row["line"] is not None else None,
                         "probability_metric": "p_selection", "horizon": row["horizon"],
                         "model_version": row["model_version"]},
            "metrics": metrics,
            "availability": "not used: the soccer model does not take line-ups or injuries into account yet",
            "missing": row["missing"],
            "price_view": {"decision": price["decision"], "pass_reasons": price["reasons"]} if price else
                          {"decision": "no price checked", "pass_reasons": []},
            "confidence_word": band_word(row["probability"])}


def explain(store, run, settings, row, game, grid, home_mean, away_mean, names, now, client=None):
    """-> fields to put into the soccer forecast row before it is frozen."""
    prices = value.latest_prices(store, game["game_id"], now)
    price = value.assess(row, value.quote_for(row, prices, game), 0.03) if prices else None
    metrics = metrics_for(row, game, grid, home_mean, away_mean, price)
    data = ai_packet(row, game, names, metrics, price)
    lessons = assemble.lessons_for(store, game["league_id"], row["market_type"], [game["home_id"], game["away_id"]])
    assembled = assemble.assemble("reasoner", "soccer", MARKET_LAYER[row["market_type"]], data, lessons)
    assemble.register(store, assembled)
    source, errors, output, model = "template", [], None, None
    try:
        if client is None:
            from ..settings import Settings
            client = AIClient(settings or Settings(), store, run)      # no settings = AI off (cap 0)
        from .reason import priority_for
        result = client.complete_json(assemble.messages(assembled), role="reasoner", max_tokens=MAX_TOKENS,
                                      prompt_hash=assembled["prompt_hash"], priority=priority_for(store, row, game["game_id"]))
        model = result.model
        errors = validate("reasoner", result.content, metrics, [names[game["home_id"]], names[game["away_id"]]],
                          row["probability"])
        if not errors:
            source, output = "ai", result.content
    except AIError as exc:
        errors = [str(exc)[:200]]
    if output is None:
        output = template_reasoning(data["forecast"]["selection"], row["probability"], metrics, row["missing"])
        run.count("explanations_template", 1)
    else:
        run.count("explanations_ai", 1)
    return {"reasoning": output["summary"],
            "reasoning_json": {"source": source, "errors": errors, "packet_hash": assembled["packet_hash"], "output": output, "lessons": [l["lesson_id"] for l in lessons]},
            "prompt_hash": assembled["prompt_hash"], "ai_model": model}
