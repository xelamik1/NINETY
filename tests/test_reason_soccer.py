"""Soccer pick reasoner (P10.9): AI explains, validator guards, template fallback; numbers never change."""
from datetime import datetime, timezone
import unittest
from ninety.models.soccer import SoccerGrid
from ninety.run import reason_soccer
from ninety.runlog import RunLog
from ninety.sports.soccer import clubs
from ninety.store.local import LocalStore
from tests.test_reasoner import FakeAI

NOW = datetime(2026, 10, 21, 15, 0, tzinfo=timezone.utc)


class SoccerReasonTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", clubs.store_rows())
        rows = [r for r in clubs.store_rows() if r["league_id"] == "UCL"] or clubs.store_rows()
        self.home, self.away = rows[0], rows[1]
        self.game = {"game_id": "espn:soc:game:7", "league_id": "UCL", "home_id": self.home["team_id"],
                     "away_id": self.away["team_id"], "scheduled_at": "2026-10-21T19:00:00+00:00", "status": "scheduled"}
        self.grid = SoccerGrid(1.8, 1.1)
        h, d, a = self.grid.one_x_two()
        self.row = {"market_type": "1x2", "selection": self.home["team_id"], "line": None, "probability": round(h, 6),
                    "horizon": "pregame_early", "model_version": "soccer-x", "missing": [], "inputs": {"model_status": "default"}}
        self.names = {self.home["team_id"]: self.home["name"], self.away["team_id"]: self.away["name"]}

    def tearDown(self):
        self.store.close()

    def explain(self, ai):
        with RunLog(self.store, "run-slate", {}) as run:
            return reason_soccer.explain(self.store, run, None, dict(self.row), self.game, self.grid, 1.8, 1.1,
                                         self.names, NOW, client=ai)

    def test_valid_ai_kept_and_numbers_untouched(self):
        before = self.row["probability"]
        out = self.explain(FakeAI())
        self.assertEqual(out["reasoning_json"]["source"], "ai", out["reasoning_json"]["errors"])
        self.assertIn(self.home["name"], out["reasoning"])
        self.assertEqual(self.row["probability"], before)
        layers = self.store.select("prompt_versions", limit=50)
        self.assertTrue(layers)                                             # prompt registered

    def test_invented_number_falls_back_to_template(self):
        out = self.explain(FakeAI(invent=True))
        self.assertEqual(out["reasoning_json"]["source"], "template")
        self.assertTrue(out["reasoning_json"]["errors"])

    def test_metrics_for_totals_supply_gap(self):
        row = dict(self.row, market_type="total", selection="over", line=2.5)
        m = reason_soccer.metrics_for(row, self.game, self.grid, 1.8, 1.1, None)
        self.assertAlmostEqual(m["expected_minus_line"]["value"], 0.4)
        self.assertIn("p_draw", m)


if __name__ == "__main__":
    unittest.main()
