"""Brain report + AI postgame reviewer (roadmap B9a)."""
from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest import mock
from ninety.ai.client import AIResult
from ninety.run import forecast, report, settle
from ninety.runlog import RunLog
from tests.test_plugins import CUTOFF, UPCOMING, store_with_games
from tests.test_reasoner import FakeAI

TIP = datetime.fromisoformat(UPCOMING["scheduled_at"])


class FakeReviewer:
    def __init__(self, invent=False):
        self.invent, self.calls = invent, 0

    def complete_json(self, messages, role, max_tokens=800, prompt_hash=None, temperature=0.2, priority="normal"):
        self.calls += 1
        data = json.loads(messages[1]["content"].split("\n", 1)[1])
        total = data["metrics"]["total_points"]["value"]
        text = f"The game finished with {total} points." + (" The pace was 104 possessions." if self.invent else "")
        return AIResult({"discrepancies": [text],
                         "supported_diagnostics": [{"metric_id": "total_points", "plain_text": "Final total from the box score."}],
                         "hypotheses": [{"claim": "Pace may be underestimated.", "test_needed": "Compare pace on many later games."}],
                         "not_inferable": ["Whether this repeats."]}, 300, 90, 0.0004, "ai:r", "deepseek-chat")


class ReviewReportTest(unittest.TestCase):
    def setUp(self):
        self.store = store_with_games()
        with mock.patch.object(forecast.slate, "pull", lambda *a, **k: [dict(UPCOMING)]):
            with RunLog(self.store, "run-slate", {}) as run:
                self.rows, _ = forecast.run_slate(self.store, run, "d", now=CUTOFF, ai_client=FakeAI())

    def tearDown(self):
        self.store.close()

    def settle(self, reviewer, hs=110, as_=100):
        final = dict(UPCOMING, id="final", status="final", home_score=hs, away_score=as_, period=4,
                     observed_at=(TIP + timedelta(hours=3)).isoformat())
        with mock.patch.object(settle.slate, "pull", lambda *a, **k: [final]), \
                mock.patch.object(settle.boxscore, "pull", lambda *a, **k: {"stored": 0, "failed": 0}):
            with RunLog(self.store, "settle", {}) as run:
                _, reviews = settle.settle(self.store, run, "d", now=TIP + timedelta(hours=4), review_client=reviewer)
        self.run = run
        return reviews

    def stored_reviews(self):
        return self.store.select("reviews", limit=1000)

    def test_only_explained_main_lines_get_ai_reviews(self):
        reviewer = FakeReviewer()
        self.settle(reviewer)
        with_ai = [r for r in self.stored_reviews() if r["ai_review"]]
        explained = [r for r in self.rows if r.get("reasoning_json")]
        self.assertEqual(reviewer.calls, len(explained))
        self.assertEqual(len(with_ai), len(explained))
        self.assertTrue(all(r["ai_review"]["source"] == "ai" for r in with_ai))
        self.assertTrue(all(r["prompt_hash"] for r in with_ai))

    def test_invented_number_rejected_grade_untouched(self):
        self.settle(FakeReviewer(invent=True))
        with_ai = [r for r in self.stored_reviews() if r["ai_review"]]
        self.assertTrue(all(r["ai_review"]["source"] == "rejected" for r in with_ai))
        self.assertTrue(all(r["error_class"] and r["outcome"] for r in with_ai))   # code's grade/class always there
        self.assertEqual(self.run.counts["ai_reviews_rejected"], len(with_ai))

    def test_report_groups_and_market_comparison(self):
        base = {"venue": "kalshi", "league_id": "NBA", "game_id": UPCOMING["game_id"], "match_status": "matched",
                "market_type": "moneyline", "observed_at": (CUTOFF - timedelta(hours=1)).isoformat()}
        self.store.insert("price_snapshots", [
            {**base, "id": "k1", "instrument": "KX-H", "selection": UPCOMING["home_id"], "yes_bid": 0.55, "yes_ask": 0.57,
             "no_bid": 0.43, "no_ask": 0.45},
            {**base, "id": "k2", "instrument": "KX-A", "selection": UPCOMING["away_id"], "yes_bid": 0.44, "yes_ask": 0.46,
             "no_bid": 0.54, "no_ask": 0.56}])
        self.settle(FakeReviewer())
        rep = report.build(self.store, days=7)
        published = rep["groups"][("NBA", "published")]
        shadow = rep["groups"][("NBA", "shadow")]
        self.assertGreater(published["model"]["n"], 0)
        self.assertEqual(shadow["model"]["n"], 2)
        vm = published["vs_market"]
        self.assertEqual(vm["n"], 2)                                   # both moneyline sides had prices
        home_mid = 0.56 / (0.56 + 0.45)                                # de-vigged
        self.assertAlmostEqual(vm["market"]["log_loss"], (-__import__("math").log(home_mid) - __import__("math").log(1 - 0.45 / 1.01)) / 2, places=3)
        text = report.describe(rep)
        self.assertIn("vs market", text)
        self.assertIn("calibration", text)

    def test_error_bar_grouped_by_game(self):
        # AUDIT-3 F10: copying every game's rows 5 times (alternate lines) must not shrink the error bar
        values = [0.2, 0.9, 0.4, 0.7, 0.3, 1.1]
        games = ["a", "b", "c", "d", "e", "f"]
        once = report.clustered_se(values, games)
        five = report.clustered_se(values * 5, games * 5)
        self.assertAlmostEqual(once, five, places=9)
        plain = (sum((v - sum(values) / 6) ** 2 for v in values * 5) / 29) ** 0.5 / 30 ** 0.5
        self.assertLess(plain, five * 0.6)                                   # the old per-row bar was too small
        self.assertIsNone(report.clustered_se([0.5, 0.6], ["a", "a"]))      # one game: no error bar at all

    def test_report_splits_versions_and_markets(self):
        self.settle(FakeReviewer())
        rep = report.build(self.store, days=7)
        by = rep["groups"][("NBA", "published")]["by_version_market"]
        self.assertTrue(by and all(sub["games"] == 1 for sub in by.values()))
        self.assertIn("moneyline", {market for _, market in by})
        self.assertIn("1 games", report.describe(rep))

    def test_report_window_and_empty(self):
        self.settle(FakeReviewer())
        # the window counts forecasts by when they were GRADED (real clock), not the game date
        rep = report.build(self.store, days=7, now=datetime.now(timezone.utc) + timedelta(days=30))
        self.assertEqual(rep["groups"], {})
        self.assertIn("Nothing graded yet", report.describe(rep))


if __name__ == "__main__":
    unittest.main()
