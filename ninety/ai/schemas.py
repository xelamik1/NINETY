"""JSON shapes the AI must return, per role (roadmap section 7.1). Kept small and strict.

Each field: (type, required, max length or item rules). Extra keys are rejected, so the
AI can't smuggle in a number field like "probability".
"""

# R2 — pick reasoner: explains frozen numbers, never changes them.
REASONER = {
    "summary": {"type": str, "required": True, "max": 600},
    "key_drivers": {"type": list, "required": True, "min_items": 1, "max_items": 5,
                    "item": {"metric_id": {"type": str, "required": True, "max": 64},
                             "direction": {"type": str, "required": True, "choices": ("for", "against", "neutral")},
                             "plain_text": {"type": str, "required": True, "max": 240}}},
    "risks": {"type": list, "required": True, "max_items": 5, "item_type": str, "item_max": 240},
    "why_this_line": {"type": str, "required": True, "max": 300},
    "value_note": {"type": str, "required": True, "max": 300},
    "confidence_words": {"type": str, "required": True, "choices": ("lean", "moderate", "strong")},
    "unknowns": {"type": list, "required": True, "max_items": 6, "item_type": str, "item_max": 200},
}

# R4 — postgame reviewer: compares BEFORE with AFTER, proposes hypotheses, never rewrites the forecast.
REVIEWER = {
    "discrepancies": {"type": list, "required": True, "max_items": 6, "item_type": str, "item_max": 240},
    "supported_diagnostics": {"type": list, "required": True, "max_items": 6,
                              "item": {"metric_id": {"type": str, "required": True, "max": 64},
                                       "plain_text": {"type": str, "required": True, "max": 240}}},
    "hypotheses": {"type": list, "required": True, "max_items": 4,
                   "item": {"claim": {"type": str, "required": True, "max": 240},
                            "test_needed": {"type": str, "required": True, "max": 240}}},
    "not_inferable": {"type": list, "required": True, "max_items": 6, "item_type": str, "item_max": 200},
}

# R5 — conclusion writer: drafts lessons + experiments from segment stats; cannot set a lesson's status.
CONCLUSION_WRITER = {
    "lesson_drafts": {"type": list, "required": True, "max_items": 5,
                      "item": {"statement": {"type": str, "required": True, "max": 240},
                               "scope": {"type": str, "required": True,
                                         "choices": ("league", "market", "team", "player")},
                               "scope_key": {"type": str, "required": True, "max": 64},
                               "evidence_refs": {"type": list, "required": True, "min_items": 1, "max_items": 6,
                                                 "item_type": str, "item_max": 64},
                               "proposed_test": {"type": str, "required": True, "max": 240}}},
    "experiment_proposals": {"type": list, "required": True, "max_items": 3,
                             "item": {"hypothesis": {"type": str, "required": True, "max": 240},
                                      "design": {"type": str, "required": True, "max": 300},
                                      "evidence_refs": {"type": list, "required": True, "min_items": 1,
                                                        "max_items": 6, "item_type": str, "item_max": 64}}},
}

# R3 — explanation auditor: points at problems in a pregame explanation (exact quotes); changes nothing.
AUDIT_CATEGORIES = ("number_reading", "direction", "support", "missingness", "outside_knowledge", "value_claim", "rules")
AUDITOR = {
    "status": {"type": str, "required": True, "choices": ("no_issue_found", "review_required")},
    "findings": {"type": list, "required": True, "max_items": 5,
                 "item": {"category": {"type": str, "required": True, "choices": AUDIT_CATEGORIES},
                          "classification": {"type": str, "required": True,
                                             "choices": ("confirmed_contract_violation", "supported_risk",
                                                         "unresolved_conflict")},
                          "quote": {"type": str, "required": True, "max": 240},
                          "metric_ids": {"type": list, "required": True, "max_items": 4, "item_type": str, "item_max": 64},
                          "description": {"type": str, "required": True, "max": 240}}},
    "unresolved_questions": {"type": list, "required": True, "max_items": 4, "item_type": str, "item_max": 200},
}

SCHEMAS = {"reasoner": REASONER, "reviewer": REVIEWER, "conclusion_writer": CONCLUSION_WRITER, "auditor": AUDITOR}
