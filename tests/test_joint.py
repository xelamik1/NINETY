"""Baseline joint score grid (roadmap B2): every market from one grid, invariants hold."""
import math
import unittest
from ninety.models.joint import grid_from
from ninety.models.outputs import ScoreDistribution


def dist(total=226.0, margin=3.0, total_sd=19.0, margin_sd=13.5):
    return ScoreDistribution(home_mean=(total + margin) / 2, away_mean=(total - margin) / 2,
                             total_sd=total_sd, margin_sd=margin_sd)


class GridInvariantsTest(unittest.TestCase):
    def setUp(self):
        self.grid = grid_from(dist())

    def test_sums_to_one_and_no_ties(self):
        self.assertAlmostEqual(sum(self.grid.cells.values()), 1.0, places=9)
        self.assertFalse(any(h == a for h, a in self.grid.cells))
        self.assertAlmostEqual(self.grid.p_home_win() + self.grid.p_away_win(), 1.0, places=9)

    def test_moneyline_matches_margin_distribution(self):
        # P(home wins) ~ P(margin > 0) with ties split by overtime
        expected = 1 - 0.5 * (1 + math.erf((0 - 3.0) / (13.5 * math.sqrt(2))))
        self.assertAlmostEqual(self.grid.p_home_win(), expected, delta=0.01)

    def test_symmetric_game_is_fifty_fifty(self):
        self.assertAlmostEqual(grid_from(dist(margin=0.0)).p_home_win(), 0.5, places=6)

    def test_totals_lines(self):
        for line in (210.5, 220, 226.5, 231, 240.5):
            over, under, push = self.grid.total(line)
            self.assertAlmostEqual(over + under + push, 1.0, places=9)
            self.assertGreaterEqual(min(over, under, push), 0)
            if line != int(line):
                self.assertEqual(push, 0)
        self.assertGreater(self.grid.total(220)[2], 0)           # whole-number line can push
        overs = [self.grid.total(line)[0] for line in (200.5, 210.5, 220.5, 230.5, 240.5)]
        self.assertEqual(overs, sorted(overs, reverse=True))    # higher line, lower over chance
        self.assertAlmostEqual(self.grid.total(226.5)[0], 0.5, delta=0.03)

    def test_spreads_and_consistency_with_moneyline(self):
        home_cover, _, push = self.grid.spread("home", -0.5)    # home -0.5 == home wins
        self.assertAlmostEqual(home_cover, self.grid.p_home_win(), places=9)
        self.assertEqual(push, 0)
        hc, hl, hp = self.grid.spread("home", -3)
        ac, al, ap = self.grid.spread("away", 3)
        self.assertAlmostEqual(hc, al, places=9)                 # same bet from both sides
        self.assertAlmostEqual(hp, ap, places=9)
        covers = [self.grid.spread("home", line)[0] for line in (-10.5, -5.5, -0.5, 4.5, 9.5)]
        self.assertEqual(covers, sorted(covers))

    def test_overtime_adds_points(self):
        tied_heavy = grid_from(dist(margin=0.0, margin_sd=2.0))  # lots of regulation ties
        self.assertGreater(tied_heavy.mean_total(), 226.0 + 2)

    def test_mean_total_close_to_input(self):
        self.assertAlmostEqual(self.grid.mean_total(), 226.0, delta=1.0)   # OT adds a little


if __name__ == "__main__":
    unittest.main()
