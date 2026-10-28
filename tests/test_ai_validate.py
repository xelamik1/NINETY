"""AI output validation (roadmap P6.2). Adversarial cases: the AI must not invent numbers or hype."""
import copy
import unittest
from ninety.ai.validate import allowed_numbers, band_word, template_reasoning, validate

METRICS = {"p_home_win": {"value": 0.536, "kind": "probability"},
           "elo_p_home": {"value": 0.640, "kind": "probability"},
           "exp_total": {"value": 225.24, "kind": "points"},
           "rest_days_home": {"value": 2, "kind": "count"},
           "kalshi_ask": {"value": 0.49, "kind": "price"}}
NAMES = ("Philadelphia 76ers", "Detroit Pistons")
GOOD = {"summary": "Detroit are slight favourites at 53.6% in the published model; Elo is higher at 64%.",
        "key_drivers": [{"metric_id": "p_home_win", "direction": "for", "plain_text": "Home edge and form give 54%."},
                        {"metric_id": "rest_days_home", "direction": "for", "plain_text": "Detroit had 2 days of rest."}],
        "risks": ["Opening night rotations are uncertain."],
        "why_this_line": "Kalshi lists the total near 225.2, close to our expectation.",
        "value_note": "Ask 0.49 vs model 53.6% before fees.",
        "confidence_words": "lean",
        "unknowns": ["Starters not confirmed yet."]}


def check(output, probability=0.536):
    return validate("reasoner", output, METRICS, NAMES, probability)


class AuditorValidateTest(unittest.TestCase):
    FINDING = {"category": "missingness", "classification": "confirmed_contract_violation",
               "quote": "Starters not   confirmed yet.", "metric_ids": ["p_home_win"],
               "description": "Fine wording; used only to test the checks."}

    def audit(self, **changes):
        out = {"status": "review_required", "findings": [dict(self.FINDING)], "unresolved_questions": []}
        out.update(changes)
        return validate("auditor", out, METRICS, NAMES, audited=GOOD)

    def test_clean_and_quoted_findings_pass(self):
        self.assertEqual(self.audit(), [])                                   # whitespace / case don't matter
        self.assertEqual(self.audit(status="no_issue_found", findings=[]), [])

    def test_quote_must_be_in_the_explanation(self):
        bad = dict(self.FINDING, quote="Detroit won 9 straight.")
        self.assertIn("quote not found in the explanation", self.audit(findings=[bad]))
        self.assertIn("quote not found in the explanation", self.audit(findings=[dict(self.FINDING, quote="  ")]))

    def test_status_ids_numbers_and_shape(self):
        self.assertIn("status must be review_required exactly when there are findings", self.audit(status="no_issue_found"))
        self.assertIn("status must be review_required exactly when there are findings", self.audit(findings=[]))
        self.assertIn("unknown metric_id 'p_away'", self.audit(findings=[dict(self.FINDING, metric_ids=["p_away"])]))
        self.assertTrue(any("not supplied" in e for e in
                            self.audit(findings=[dict(self.FINDING, description="They won 71% of road games.")])))
        self.assertTrue(self.audit(findings=[dict(self.FINDING, classification="probably_wrong")]))
        self.assertTrue(self.audit(probability=0.3))                         # no extra keys (no numbers to smuggle)


class ValidateTest(unittest.TestCase):
    def test_good_output_passes(self):
        self.assertEqual(check(GOOD), [])

    def test_invented_or_misrounded_numbers_rejected(self):
        for bad in ("Detroit win 58% of these.", "The model says 53.7%.", "Expect 231 points.",
                    "They are 7-2 at home.", "A 3.5 point edge."):
            out = dict(GOOD, summary=bad)
            self.assertTrue(any("not supplied" in e for e in check(out)), bad)

    def test_any_correct_rounding_allowed_but_not_wrong_ones(self):
        for ok in ("0.536", "53.6%", "54%", "53.60%", "225.24", "225", "0.49", "49%", "about 50%"):
            self.assertEqual(check(dict(GOOD, summary=f"Value {ok}.")), [], ok)
        for bad in ("0.55", "53.7%", "227", "0.62"):
            self.assertTrue(check(dict(GOOD, summary=f"Value {bad}.")), bad)

    def test_names_with_digits_allowed(self):
        self.assertEqual(check(dict(GOOD, summary="The Philadelphia 76ers visit Detroit at 53.6%.")), [])

    def test_unknown_metric_id(self):
        out = copy.deepcopy(GOOD)
        out["key_drivers"][0]["metric_id"] = "secret_sauce"
        self.assertIn("unknown metric_id 'secret_sauce'", check(out))

    def test_banned_words(self):
        for phrase in ("This is a lock.", "Guaranteed winner.", "You can't lose here.", "Free money tonight."):
            self.assertTrue(any("banned" in e for e in check(dict(GOOD, value_note=phrase))), phrase)
        self.assertEqual(check(dict(GOOD, risks=["Blocks and locker-room news unknown."])), [])   # not 'lock'

    def test_confidence_must_match_band(self):
        self.assertTrue(check(dict(GOOD, confidence_words="strong")))
        self.assertEqual((band_word(0.54), band_word(0.55), band_word(0.65), band_word(0.66)),
                         ("lean", "moderate", "moderate", "strong"))

    def test_shape_rules(self):
        self.assertIn("output must be an object", validate("reasoner", ["x"], METRICS))
        self.assertTrue(any("unexpected fields" in e for e in check(dict(GOOD, probability=0.9))))
        self.assertTrue(any("is required" in e for e in check({k: v for k, v in GOOD.items() if k != "summary"})))
        self.assertTrue(any("longer than" in e for e in check(dict(GOOD, summary="x" * 700))))
        self.assertTrue(any("1-5 items" in e for e in check(dict(GOOD, key_drivers=[]))))
        out = copy.deepcopy(GOOD)
        out["key_drivers"][0]["direction"] = "huge"
        self.assertTrue(check(out))

    def test_reviewer_schema(self):
        review = {"discrepancies": ["Total landed far above 225.2."],
                  "supported_diagnostics": [{"metric_id": "exp_total", "plain_text": "Expected 225.2."}],
                  "hypotheses": [{"claim": "Pace was underestimated.", "test_needed": "Compare possessions over many later games."}],
                  "not_inferable": ["Whether the coach planned the rotation."]}
        self.assertEqual(validate("reviewer", review, METRICS), [])
        review["hypotheses"][0]["claim"] = "Pace was 12 possessions higher."
        self.assertTrue(validate("reviewer", review, METRICS))

    def test_conclusion_writer_refs(self):
        out = {"lesson_drafts": [{"statement": "Home favourites on back-to-backs were overrated.", "scope": "league",
                                  "scope_key": "NBA", "evidence_refs": ["seg-b2b-home-fav"],
                                  "proposed_test": "Check the same segment on later games."}],
               "experiment_proposals": []}
        self.assertEqual(validate("conclusion_writer", out, METRICS, refs=["seg-b2b-home-fav"]), [])
        out["lesson_drafts"][0]["evidence_refs"] = ["made-up-segment"]
        self.assertIn("unknown evidence ref 'made-up-segment'", validate("conclusion_writer", out, METRICS, refs=["x"]))
        out["lesson_drafts"][0]["scope"] = "planet"
        self.assertTrue(validate("conclusion_writer", out, METRICS))

    def test_template_always_valid(self):
        out = template_reasoning("Detroit Pistons", 0.536, METRICS, ["home: starters unknown"])
        self.assertEqual(validate("reasoner", out, METRICS, NAMES, 0.536), [])

    def test_allowed_forms(self):
        allowed = allowed_numbers(METRICS)
        for form in ("54.0", "53.6", "64.0", "225.0", "225.2", "2.0", "49.0", "0.5"):
            self.assertIn(form, allowed, form)


if __name__ == "__main__":
    unittest.main()
