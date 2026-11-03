"""Pick reasoner (R2) at freeze time (roadmap P6.5).

For each NEW main-line forecast (moneyline favourite, main total, main spread) we build a
small data packet, assemble the layered prompt, ask the AI for an explanation, and VALIDATE it.
The explanation is frozen inside the forecast row, so it shows what was said BEFORE the game.

Auditor (R3, P6.4b): a fixed AUDIT_EVERY-th share of the AI explanations (chosen by forecast id, so
re-runs pick the same ones) get a second AI pass on the SAME packet before freezing. If it reports a
confirmed contract violation (with an exact quote, checked by code), the template is shown instead.
The audit is kept in reasoning_json either way; it can never change a number or make a pick eligible.

Whenever the AI can't be used (cap 0 / kill switch / over budget / error) or its output fails
validation, the deterministic template is stored instead, with the reason. The numbers are
never affected: they were computed before this step and the AI only sees them.
"""
import hashlib
from ..ai import assemble
from ..ai.client import AIClient, AIError
from ..ai.validate import band_word, template_reasoning, validate
from ..sports.nba import teams
from . import value

MAX_TOKENS = 1200               # was 700: long but valid replies were cut off mid-JSON (failed, still billed)
AUDIT_TOKENS = 900
AUDIT_EVERY = 4                 # audit 1 in 4 AI explanations (deterministic by forecast id)
NEAR_TIP = ("pregame_t60", "pregame_t15")


def priority_for(store, row, game_id):
    """A10: the first AI explanation of a game's market and the near-tip ones are what readers see most;
    mid-day re-explanations are 'low' and only use the AI while today's share of the budget lasts."""
    if row["horizon"] in NEAR_TIP:
        return "normal"
    earlier = store.select("forecasts", {"game_id": game_id, "market_type": row["market_type"]}, limit=1000)
    explained = any((r.get("reasoning_json") or {}).get("source") == "ai" for r in earlier)
    return "low" if explained else "normal"
MAX_REST_DAYS = 14


def _name(team_or_side):
    t = teams.team(team_or_side)
    return t.name if t else team_or_side


def metrics_for(row, game, dist, win, packet, price):
    m = {"p_selection": {"value": row["probability"], "kind": "probability"},
         "p_home_win": {"value": dist["p_home"], "kind": "probability"},
         "elo_p_home_shadow": {"value": win.home, "kind": "probability"},
         "exp_total": {"value": dist["total"], "kind": "points"},
         "exp_margin_home": {"value": dist["margin"], "kind": "points"},
         "total_sd": {"value": dist["total_sd"], "kind": "points"},
         "margin_sd": {"value": dist["margin_sd"], "kind": "points"}}
    if row["line"] is not None:
        m["line"] = {"value": row["line"], "kind": "points"}
        # the gap to the line is supplied too, so the AI never has to do arithmetic itself
        if row["market_type"] == "total":
            m["expected_minus_line"] = {"value": round(dist["total"] - row["line"], 2), "kind": "points"}
        elif row["market_type"] == "spread":
            margin = dist["margin"] if row["selection"] == game["home_id"] else -dist["margin"]
            m["expected_margin_plus_handicap"] = {"value": round(margin + row["line"], 2), "kind": "points"}
    for side in ("home", "away"):
        rest = packet["rest_days"].get(game[f"{side}_id"])
        if rest is not None and rest <= MAX_REST_DAYS:      # the summer break is not "rest" worth explaining
            m[f"rest_days_{side}"] = {"value": rest, "kind": "count"}
    if price and price.get("best"):
        best = price["best"]
        m["ask"] = {"value": best["ask"], "kind": "price"}
        m["fee"] = {"value": best["fee"], "kind": "price"}
        m["edge"] = {"value": best["edge"], "kind": "probability"}
    return m


def ai_packet(store, row, game, metrics, packet, price):
    player_ids = sorted({i["player_id"] for t in packet["availability"].values() for i in t["injuries"]}
                        | {p for t in packet["availability"].values() for p in t["starters"]})
    names = {pid: r["name"] for pid, r in store.get_many("players", player_ids).items()} if player_ids else {}
    availability = {}
    for team_id, info in packet["availability"].items():
        availability[_name(team_id)] = {
            "starters_status": info["starters_kind"] or "unknown",
            "starters": [names.get(p, p) for p in info["starters"]],
            "injury_list": [{"player": names.get(i["player_id"], i["player_id"]), "status": i["status"]}
                            for i in info["injuries"]]}
    selection = _name(row["selection"]) if row["selection"].startswith("nba:team:") else row["selection"]
    return {"game": f"{_name(game['away_id'])} at {_name(game['home_id'])}",
            "forecast": {"market": row["market_type"], "selection": selection, "line_metric": "line" if row["line"] is not None else None,
                         "probability_metric": "p_selection", "horizon": row["horizon"],
                         "model_version": row["model_version"]},
            "metrics": metrics, "availability": availability, "missing": row["missing"],
            "price_view": {"decision": price["decision"], "pass_reasons": price["reasons"]} if price else
                          {"decision": "no price checked", "pass_reasons": []},
            "confidence_word": band_word(row["probability"])}, list(names.values())


def explain(store, run, settings, row, game, dist, win, packet, now, client=None):
    """-> fields to put into the forecast row before it is frozen."""
    prices = value.latest_prices(store, game["game_id"], now)
    price = value.assess(row, value.quote_for(row, prices, game), 0.03) if prices else None
    metrics = metrics_for(row, game, dist, win, packet, price)
    data, player_names = ai_packet(store, row, game, metrics, packet, price)
    names = [_name(game["home_id"]), _name(game["away_id"])] + player_names
    lessons = assemble.lessons_for(store, game["league_id"], row["market_type"], [game["home_id"], game["away_id"]])
    assembled = assemble.assemble("reasoner", "nba", row["market_type"], data, lessons)
    assemble.register(store, assembled)
    source, errors, output, model = "template", [], None, None
    try:
        if client is None:
            from ..settings import Settings
            client = AIClient(settings or Settings(), store, run)      # no settings = AI off (cap 0)
        result = client.complete_json(assemble.messages(assembled), role="reasoner", max_tokens=MAX_TOKENS,
                                      prompt_hash=assembled["prompt_hash"], priority=priority_for(store, row, game["game_id"]))
        model = result.model
        errors = validate("reasoner", result.content, metrics, names, row["probability"])
        if not errors:
            source, output = "ai", result.content
    except AIError as exc:
        errors = [str(exc)[:200]]
    audit = None
    if source == "ai" and audited(row["forecast_id"]):
        audit = audit_explanation(store, run, client, row["market_type"], data, output, metrics, names, lessons)
        violations = [f for f in (audit.get("output") or {}).get("findings", [])
                      if f["classification"] == "confirmed_contract_violation"]
        if violations:
            source, output = "template", None
            errors = ["auditor: " + f["category"] + ": " + f["description"] for f in violations][:3]
            run.count("explanations_quarantined", 1)
    if output is None:
        output = template_reasoning(data["forecast"]["selection"], row["probability"], metrics, row["missing"])
        run.count("explanations_template", 1)
    else:
        run.count("explanations_ai", 1)
    return {"reasoning": output["summary"],
            "reasoning_json": {"source": source, "errors": errors, "packet_hash": assembled["packet_hash"], "output": output, "lessons": [l["lesson_id"] for l in lessons],
                               **({"audit": audit} if audit else {})},
            "prompt_hash": assembled["prompt_hash"], "ai_model": model}


def audited(forecast_id):
    return int(hashlib.sha256(forecast_id.encode()).hexdigest()[:8], 16) % AUDIT_EVERY == 0


def audit_explanation(store, run, client, market, data, explanation, metrics, names, lessons=()):
    """R3 on one validated AI explanation. -> {"source": "ai"|"rejected"|"none", ...}; never raises."""
    packet = {**data, "explanation_to_audit": explanation}
    assembled = assemble.assemble("auditor", "nba", market, packet, lessons)
    assemble.register(store, assembled)
    try:
        result = client.complete_json(assemble.messages(assembled), role="auditor", max_tokens=AUDIT_TOKENS,
                                      prompt_hash=assembled["prompt_hash"], priority="low")
    except AIError as exc:
        return {"source": "none", "errors": [str(exc)[:200]], "prompt_hash": assembled["prompt_hash"]}
    errors = validate("auditor", result.content, metrics, names, audited=explanation)
    if errors:
        run.count("audits_rejected", 1)
        return {"source": "rejected", "errors": errors[:5], "prompt_hash": assembled["prompt_hash"]}
    run.count("audits", 1)
    return {"source": "ai", "model": result.model, "output": result.content, "prompt_hash": assembled["prompt_hash"]}
