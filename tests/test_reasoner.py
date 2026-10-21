"""Pick reasoner wired into run-slate (roadmap P6.5). Fake AI clients: no network, no spend."""
import unittest
from unittest import mock
from ninety.ai.client import AIResult, BudgetExceeded
from ninety.run import forecast
from ninety.runlog import RunLog
from tests.test_plugins import CUTOFF, UPCOMING, store_with_games


class FakeAI:
    """Answers with an explanation built from the packet it was sent (like a well-behaved model)."""

    def __init__(self, invent=False, hype=False):
        self.invent, self.hype, self.calls = invent, hype, 0

    def complete_json(self, messages, role, max_tokens=800, prompt_hash=None, temperature=0.2):
        import json
        self.calls += 1
        data = json.loads(messages[1]["content"].split("\n", 1)[1])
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

