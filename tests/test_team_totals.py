"""Team totals (B11): read off the same score grid; Kalshi quotes; grading."""
import unittest
from ninety.models.joint import grid_from
from ninety.models.outputs import ScoreDistribution
from ninety.run import settle, value

GAME = {"game_id": "g", "home_id": "nba:team:ORL", "away_id": "nba:team:ATL"}


class TeamTotalTest(unittest.TestCase):
    def setUp(self):
        self.grid = grid_from(ScoreDistribution(home_mean=116.0, away_mean=110.0, total_sd=18.5, margin_sd=14.3))

    def test_grid_consistent(self):
        over, under, push = self.grid.team_total("home", 115.5)
        self.assertAlmostEqual(over + under + push, 1.0)
        self.assertEqual(push, 0.0)
        self.assertGreater(over, 0.5)                                   # mean 116 > 115.5
        self.assertLess(self.grid.team_total("away", 115.5)[0], 0.5)
        self.assertGreater(self.grid.team_total("home", 110)[2], 0.0)   # whole-number line can push
        # team totals add up to the game total: P(home > 200) is ~0, P(over 0.5) ~1
        self.assertAlmostEqual(self.grid.team_total("home", 0.5)[0], 1.0, places=6)

    def test_quote_yes_for_over_no_for_under(self):
        snap = {"market_type": "team_total", "selection": "nba:team:ORL|over", "line": 116.5, "venue": "kalshi",
                "yes_ask": 0.48, "yes_bid": 0.46, "no_ask": 0.54, "no_bid": 0.52, "id": "s", "instrument": "i"}
        over = {"market_type": "team_total", "selection": "nba:team:ORL|over", "line": 116.5}
        under = dict(over, selection="nba:team:ORL|under")
        other = dict(over, selection="nba:team:ATL|over")
        self.assertEqual(value.quote_for(over, [snap], GAME)[0]["ask"], 0.48)
        self.assertEqual(value.quote_for(under, [snap], GAME)[0]["ask"], 0.54)
        self.assertEqual(value.quote_for(other, [snap], GAME), [])
        self.assertEqual(value.quote_for(dict(over, line=118.5), [snap], GAME), [])

    def test_grading(self):
        result = {"status": "final", "home_score": 117, "away_score": 105}
        f = {"market_type": "team_total", "selection": "nba:team:ORL|over", "line": 116.5, "probability": 0.55,
             "push_probability": 0.0}
        self.assertEqual(settle.grade(f, result, GAME), ("win", 0.55))
        self.assertEqual(settle.grade(dict(f, selection="nba:team:ATL|over"), result, GAME)[0], "loss")
        self.assertEqual(settle.grade(dict(f, line=117.0, push_probability=0.02), result, GAME), ("push", 0.02))
        self.assertEqual(settle.grade(dict(f, selection="nba:team:ATL|under", line=105.5), result, GAME)[0], "win")


class NearestLinesTest(unittest.TestCase):
    def test_keeps_lines_near_model_centre(self):
        from ninety.run.forecast import nearest_lines
        dist = ScoreDistribution(home_mean=116.0, away_mean=110.0, total_sd=18.5, margin_sd=14.3)   # total 226, margin +6
        lines = {"total": [200.5 + 2 * i for i in range(29)],
                 "spread": [("nba:team:ORL", x + 0.5) for x in range(0, 20)] + [("nba:team:ATL", x + 0.5) for x in range(0, 8)],
                 "team_total": [("nba:team:ORL", 116.5)]}
        kept = nearest_lines(lines, dist, GAME, keep=3)
        self.assertEqual(kept["total"], [224.5, 226.5, 228.5])
        self.assertEqual(kept["spread"], [("nba:team:ORL", 4.5), ("nba:team:ORL", 5.5), ("nba:team:ORL", 6.5)])
        self.assertEqual(kept["team_total"], lines["team_total"])
        dog = ScoreDistribution(home_mean=106.0, away_mean=112.0, total_sd=18.5, margin_sd=14.3)  # margin -6
        self.assertEqual(nearest_lines(lines, dog, GAME, keep=2)["spread"], [("nba:team:ATL", 5.5), ("nba:team:ATL", 6.5)])


if __name__ == "__main__":
    unittest.main()
