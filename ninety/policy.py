"""One shared gate; value never promotes an unvalidated model."""
from datetime import datetime, timezone
from .contracts import closed, require, number, utc


def data_issues(facts, cutoff, required_fields):
    issues = []
    require(len({f.evidence_id for f in facts}) == len(facts), "duplicate evidence ID")
    for name in required_fields:
        rows = [f for f in facts if f.field == name]
        if not rows:
            issues.append({"field": name, "reason": "missing_required_field"})
        for fact in rows:
            if fact.issue(cutoff):
                issues.append({"field": name, "reason": fact.issue(cutoff)})
    for fact in facts:
        if fact.critical and fact.field not in required_fields and fact.issue(cutoff):
            issues.append({"field": fact.field, "reason": fact.issue(cutoff)})
    return issues


def price(probability, quote, contract_hash, now):
    closed(quote, ("quote_id", "contract_hash", "venue", "region", "observed_at",
                   "max_age_seconds", "decimal", "fee_per_unit", "stake", "available_stake",
                   "rules_verified"))
    require(quote["contract_hash"] == contract_hash, "quote belongs to another contract")
    decimal = number(quote["decimal"], 1)
    fee = number(quote["fee_per_unit"], 0)
    stake = number(quote["stake"], 0.01)
    depth = number(quote["available_stake"], 0)
    age = (utc(now) - utc(quote["observed_at"])).total_seconds()
    issues = []
    if age < 0 or age > number(quote["max_age_seconds"], 1):
        issues.append("quote_stale_or_future")
    if depth < stake:
        issues.append("insufficient_depth_at_requested_size")
    if quote["rules_verified"] is not True:
        issues.append("rules_unverified")
    # No execution entitlement is inferred from a venue's display name.
    if quote["region"] != "US-NJ" or quote["venue"] not in {"kalshi", "polymarket_us", "bet365_manual"}:
        issues.append("venue_access_unverified")
    return {"net_ev_per_unit": probability.win*(decimal-1)-probability.loss-fee,
            "break_even_decimal": None if probability.win == 0 else
                1+(probability.loss+fee)/probability.win,
            "price_issues": issues, "quote_id": quote["quote_id"]}


def decide(issues, valuation, temporal_class, artifact_kind):
    reasons = [i["reason"] for i in issues]
    if temporal_class != "pregame":
        reasons.append("not_pregame")
    if valuation is None:
        reasons.append("no_exact_quote")
    else:
        reasons.extend(valuation["price_issues"])
        if valuation["net_ev_per_unit"] <= 0:
            reasons.append("no_positive_estimated_value")
    if artifact_kind == "synthetic_fixture":
        reasons.append("synthetic_fixture_not_a_prediction")
    # Phase 1 has no approval writer or bypass. Future promotion must use a scoped approval artifact.
    reasons.append("model_not_promoted")
    return {"status": "invalid" if issues else "research", "action": "PASS",
            "reasons": sorted(set(reasons)), "real_money_ready": False}
