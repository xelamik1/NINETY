"""Pick reasoner wired into run-slate (roadmap P6.5). Fake AI clients: no network, no spend."""
import unittest
from unittest import mock
from ninety.ai.client import AIResult, BudgetExceeded
from ninety.run import forecast
from ninety.runlog import RunLog
from tests.test_plugins import CUTOFF, UPCOMING, store_with_games


class FakeAI:
    """Answers with an explanation built from the packet it was sent (like a well-behaved model)."""

    def __init__(self, invent=False, hype=False, audit="clean"):
        self.invent, self.hype, self.audit, self.calls, self.audits = invent, hype, audit, 0, 0

    def complete_json(self, messages, role, max_tokens=800, prompt_hash=None, temperature=0.2, priority="normal"):
        import json
        data = json.loads(messages[1]["content"].split("\n", 1)[1])
        if role == "auditor":
            self.audits += 1
            said = data["explanation_to_audit"]["summary"]
            finding = {"category": "number_reading", "classification": "confirmed_contract_violation",
                       "quote": said if self.audit == "violation" else "words the writer never wrote",
                       "metric_ids": ["p_selection"], "description": "Calls the selection a favourite below even odds."}
            content = ({"status": "no_issue_found", "findings": [], "unresolved_questions": []} if self.audit == "clean"
                       else {"status": "review_required", "findings": [finding], "unresolved_questions": []})
            return AIResult(content, 500, 80, 0.0004, "ai:fake-audit", "deepseek-chat")
        self.calls += 1
        p = data["metrics"]["p_selection"]["value"]
        summary = f"The model gives {data['forecast']['selection']} {p * 100:.1f}%."
        if self.invent:
            summary += " They won 9 of their last 10."
        if self.hype:
            summary += " This is a lock."
        content = {"summary": summary,
                   "key_drivers": [{"metric_id": "p_selection", "direction": "for", "plain_text": "Model probability."}],
                   "risks": ["Single games vary."], "why_this_line": "Standard line from the model.",
                   "value_note": "No price was checked.", "confidence_words": data["confidence_word"],
                   "unknowns": data["missing"][:2]}
        return AIResult(content, 400, 120, 0.0005, "ai:fake", "deepseek-chat")


class OffAI:
    calls = 0

    def complete_json(self, *a, **k):
        raise BudgetExceeded("AI monthly cap is 0 (AI off).")


class ReasonerTest(unittest.TestCase):
    def setUp(self):
        self.store = store_with_games()

    def tearDown(self):
        self.store.close()

    def run_slate(self, client, now=CUTOFF):
        with mock.patch.object(forecast.slate, "pull", lambda *a, **k: [dict(UPCOMING)]):
            with RunLog(self.store, "run-slate", {}) as run:
                rows, _ = forecast.run_slate(self.store, run, "d", now=now, ai_client=client)
        return run, rows

    def explained(self, rows):
        return [r for r in rows if r.get("reasoning_json")]

    def test_only_main_lines_explained(self):
        run, rows = self.run_slate(FakeAI())
        done = self.explained(rows)
        self.assertEqual(sorted(r["market_type"] for r in done), ["moneyline", "spread", "total"])
        self.assertTrue(all(r["inputs"]["role"] == "published" for r in done))
        self.assertEqual(run.counts["explanations_ai"], 3)

    def test_good_ai_output_is_frozen_with_prompt_hash(self):
        _, rows = self.run_slate(FakeAI())
        stored = self.store.get("forecasts", {"forecast_id": self.explained(rows)[0]["forecast_id"]})
        self.assertEqual(stored["reasoning_json"]["source"], "ai")
        self.assertEqual(stored["reasoning_json"]["errors"], [])
        self.assertIn("The model gives", stored["reasoning"])
        self.assertEqual(stored["ai_model"], "deepseek-chat")
        self.assertIsNotNone(self.store.get("prompt_versions", {"prompt_hash": stored["prompt_hash"]}))

    def test_made_at_is_when_the_work_finished_and_late_work_is_refused(self):
        # AUDIT-3 F1: made_at was the run's START; slow work could finish after tip and still look pre-game
        from datetime import timedelta
        with mock.patch.object(forecast, "Clock", lambda now: type("C", (), {"__call__": lambda s: now + timedelta(minutes=2)})()):
            _, rows = self.run_slate(FakeAI())
        stored = self.store.get("forecasts", {"forecast_id": rows[0]["forecast_id"]})
        self.assertEqual(stored["made_at"], (CUTOFF + timedelta(minutes=2)).isoformat())
        self.assertEqual(stored["cutoff_at"], rows[0]["cutoff_at"])
        late = lambda now: type("C", (), {"__call__": lambda s: forecast._instant(UPCOMING["scheduled_at"])})()
        self.store.close()
        self.store = store_with_games()
        with mock.patch.object(forecast, "Clock", late):
            run, rows = self.run_slate(FakeAI())
        self.assertEqual(self.store.select("forecasts"), [])
        self.assertTrue(any("finished after tip-off" in e for e in run.errors))

    def test_packet_hash_differs_per_forecast(self):
        _, rows = self.run_slate(FakeAI())
        hashes = {r["reasoning_json"]["packet_hash"] for r in self.explained(rows)}
        self.assertEqual(len(hashes), 3)                     # AUDIT-3 F28: one per request's data, not per system prompt

    def test_broken_prompt_setup_never_stops_the_numbers(self):
        # AUDIT-3 F27: prompt loading ran outside the fallback; a missing layer file aborted the whole slate
        from ninety.ai import assemble
        with mock.patch.object(assemble, "assemble", side_effect=FileNotFoundError("layer gone")):
            run, rows = self.run_slate(FakeAI())
        self.assertTrue(rows)
        self.assertEqual(self.explained(rows), [])
        self.assertTrue(any("explanation skipped" in e for e in run.errors))

    def test_invented_number_falls_back_to_template(self):
        run, rows = self.run_slate(FakeAI(invent=True))
        r = self.explained(rows)[0]
        self.assertEqual(r["reasoning_json"]["source"], "template")
        self.assertTrue(any("not supplied" in e for e in r["reasoning_json"]["errors"]))
        self.assertEqual(run.counts["explanations_template"], 3)
        self.assertIn("Automatic summary", r["reasoning"])

    def test_hype_falls_back(self):
        _, rows = self.run_slate(FakeAI(hype=True))
        self.assertTrue(all(r["reasoning_json"]["source"] == "template" for r in self.explained(rows)))

    def test_ai_off_uses_template_and_numbers_unchanged(self):
        _, with_ai = self.run_slate(FakeAI())
        other = store_with_games()
        try:
            self.store, keep = other, self.store
            _, without = self.run_slate(OffAI())
        finally:
            self.store.close()
            self.store = keep
        probs = lambda rows: sorted((r["market_type"], r["selection"], r["line"], r["probability"]) for r in rows)
        self.assertEqual(probs(with_ai), probs(without))          # AI never changes a number
        r = self.explained(without)[0]
        self.assertEqual(r["reasoning_json"]["source"], "template")
        self.assertIn("AI monthly cap is 0", r["reasoning_json"]["errors"][0])

    def test_audit_sample_is_deterministic_quarter(self):
        from ninety.run import reason
        picked = [reason.audited(f"fc:{i}") for i in range(4000)]
        self.assertAlmostEqual(sum(picked) / len(picked), 1 / reason.AUDIT_EVERY, delta=0.03)
        self.assertEqual(picked, [reason.audited(f"fc:{i}") for i in range(4000)])

    def audited_run(self, ai):
        from ninety.run import reason
        with mock.patch.object(reason, "AUDIT_EVERY", 1):           # audit every explanation
            return self.run_slate(ai)

    def test_clean_audit_keeps_explanation(self):
        ai = FakeAI(audit="clean")
        run, rows = self.audited_run(ai)
        self.assertEqual(ai.audits, 3)
        for r in self.explained(rows):
            self.assertEqual(r["reasoning_json"]["source"], "ai")
            self.assertEqual(r["reasoning_json"]["audit"]["source"], "ai")
            self.assertEqual(r["reasoning_json"]["audit"]["output"]["status"], "no_issue_found")
        self.assertEqual(run.counts["audits"], 3)

    def test_confirmed_violation_shows_template_numbers_unchanged(self):
        _, clean = self.audited_run(FakeAI(audit="clean"))
        other = store_with_games()
        try:
            self.store, keep = other, self.store
            run, flagged = self.audited_run(FakeAI(audit="violation"))
        finally:
            self.store.close()
            self.store = keep
        for r in self.explained(flagged):
            self.assertEqual(r["reasoning_json"]["source"], "template")
            self.assertIn("Automatic summary", r["reasoning"])
            self.assertTrue(r["reasoning_json"]["errors"][0].startswith("auditor: number_reading"))
            self.assertEqual(r["reasoning_json"]["audit"]["output"]["status"], "review_required")
        self.assertEqual(run.counts["explanations_quarantined"], 3)
        probs = lambda rows: sorted((r["market_type"], r["selection"], r["line"], r["probability"]) for r in rows)
        self.assertEqual(probs(clean), probs(flagged))               # the auditor never changes a number

    def test_audit_with_invented_quote_is_void(self):
        run, rows = self.audited_run(FakeAI(audit="bad_quote"))
        for r in self.explained(rows):
            self.assertEqual(r["reasoning_json"]["source"], "ai")      # explanation kept
            self.assertEqual(r["reasoning_json"]["audit"]["source"], "rejected")
            self.assertIn("quote not found in the explanation", r["reasoning_json"]["audit"]["errors"])
        self.assertEqual(run.counts["audits_rejected"], 3)

    def test_priority_first_and_near_tip_normal_else_low(self):
        from ninety.run import reason

        class Rows:
            def __init__(self, rows):
                self.rows = rows

            def select(self, table, where, limit=100):
                return [r for r in self.rows if all(r.get(k) == v for k, v in where.items())]

        row = {"game_id": "g1", "market_type": "total", "horizon": "pregame_early"}
        ai_row = {"game_id": "g1", "market_type": "total", "reasoning_json": {"source": "ai"}}
        template_row = {**ai_row, "reasoning_json": {"source": "template"}}
        self.assertEqual(reason.priority_for(Rows([]), row, "g1"), "normal")                # first explanation
        self.assertEqual(reason.priority_for(Rows([template_row]), row, "g1"), "normal")    # never had an AI one yet
        self.assertEqual(reason.priority_for(Rows([ai_row]), row, "g1"), "low")              # mid-day re-explanation
        self.assertEqual(reason.priority_for(Rows([ai_row]), dict(row, horizon="pregame_t15"), "g1"), "normal")
        self.assertEqual(reason.priority_for(Rows([ai_row]), dict(row, market_type="spread"), "g1"), "normal")

    def test_rerun_does_not_call_ai_again(self):
        ai = FakeAI()
        self.run_slate(ai)
        self.run_slate(ai)
        self.assertEqual(ai.calls, 3)


if __name__ == "__main__":
    unittest.main()


class OffseasonRestTest(unittest.TestCase):
    def test_summer_break_not_sent_as_rest(self):
        from ninety.run import reason
        row = {"probability": 0.6, "line": None, "market_type": "moneyline", "selection": "nba:team:LAL"}
        game = {"home_id": "nba:team:LAL", "away_id": "nba:team:GSW"}
        dist = {"p_home": 0.6, "total": 220.0, "margin": 4.0, "total_sd": 18.0, "margin_sd": 14.0}
        win = type("W", (), {"home": 0.6})()
        m = reason.metrics_for(row, game, dist, win, {"rest_days": {"nba:team:LAL": 192, "nba:team:GSW": 1}}, None)
        self.assertNotIn("rest_days_home", m)
        self.assertEqual(m["rest_days_away"]["value"], 1)

