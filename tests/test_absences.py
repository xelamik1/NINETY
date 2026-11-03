"""Missing-player points (C4 v1). Synthetic sheets, no network."""
import unittest
from ninety.models import absences as ab


def row(game, team, pid, minutes, pts, dnp=False):
    return {"game_id": game, "team_id": team, "player_id": pid, "minutes_seconds": int(minutes * 60),
            "did_not_play": dnp, "stats": {"pts": pts}}


def season(n=6, star_out_in=None, box_missing=None):
    history, by_game = [], {}
    for i in range(n):
        gid = f"g{i}"
        history.append({"game_id": gid, "home_id": "A", "away_id": "B", "season": "2025-26"})
        if box_missing == i:
            continue
        rows = [row(gid, "A", "bench", 12, 4), row(gid, "B", "b1", 30, 12)]
        if star_out_in == i:
            rows.append(row(gid, "A", "star", 0, 0, dnp=True))
        else:
            rows.append(row(gid, "A", "star", 36, 30))
        by_game[gid] = rows
    return history, by_game


class AbsenceTest(unittest.TestCase):
    def test_star_missing_counts_his_value(self):
        history, by_game = season(star_out_in=4)
        out = ab.absences(history, by_game)
        self.assertEqual(out[("g4", "A")]["players"], ["star"])
        self.assertAlmostEqual(out[("g4", "A")]["points_lost"], 30 - 0.35 * 36, places=3)
        self.assertEqual(out[("g2", "A")]["players"], [])            # rotation not established before 3 games
        self.assertEqual(out[("g5", "A")]["players"], [])             # back
        self.assertNotIn("bench", out[("g4", "A")]["players"])        # 12 min: not rotation

    def test_missing_box_is_unknown_not_zero(self):
        history, by_game = season(box_missing=3)
        self.assertNotIn(("g3", "A"), ab.absences(history, by_game))

    def test_upcoming_uses_out_list_and_rotation_only(self):
        history, by_game = season()
        game = {"game_id": "next", "home_id": "A", "away_id": "B", "season": "2025-26"}
        out = ab.absences(history, by_game, {"game": game, "out": {"A": {"star", "bench", "stranger"}}})
        self.assertEqual(out[("next", "A")]["players"], ["star"])
        self.assertEqual(out[("next", "B")]["players"], [])
        new = dict(game, season="2026-27")                             # new season: no rotation known yet
        self.assertEqual(ab.absences(history, by_game, {"game": new, "out": {"A": {"star"}}})[("next", "A")]["players"], [])

    def test_season_start_uses_roster_and_own_recent_games(self):
        history, by_game = season()
        game = {"game_id": "next", "home_id": "C", "away_id": "B", "season": "2026-27"}   # star moved A -> C
        out = ab.absences(history, by_game, {"game": game, "out": {"C": {"star", "bench"}},
                                             "roster": {"C": {"star", "bench"}}})
        self.assertEqual(out[("next", "C")]["players"], ["star"])                  # regular in his own last games
        self.assertAlmostEqual(out[("next", "C")]["points_lost"], 30 - 0.35 * 36, places=3)
        no_roster = ab.absences(history, by_game, {"game": game, "out": {"C": {"star"}}})
        self.assertEqual(no_roster[("next", "C")]["players"], [])

    def test_out_players(self):
        avail = {"A": {"injuries": [{"player_id": "x", "status": "out"}, {"player_id": "y", "status": "questionable"},
                                    {"player_id": "z", "status": "doubtful"}]}}
        self.assertEqual(ab.out_players(avail), {"A": {"x", "z"}})


class TotalsWithAbsencesTest(unittest.TestCase):
    def test_weight_lowers_expectation_and_zero_is_old_model(self):
        from ninety.models import totals
        games = [{"game_id": f"t{i}", "scheduled_at": f"2026-01-{i + 1:02d}T00:00:00+00:00", "season": "2025-26",
                  "home_id": "A", "away_id": "B", "home_score": 110, "away_score": 105} for i in range(5)]
        lost = {("t4", "A"): {"points_lost": 10.0, "players": ["star"]}}
        plain = totals.replay(games, {}, totals.TotalsParams())
        zero = totals.replay(games, {}, totals.TotalsParams(), absences=lost)
        self.assertEqual(plain, zero)
        weighted = totals.replay(games, {}, totals.TotalsParams(injury_weight=1.0), absences=lost)
        self.assertAlmostEqual(plain[4]["exp_home"] - weighted[4]["exp_home"], 10.0, places=6)
        self.assertEqual(plain[4]["exp_away"], weighted[4]["exp_away"])
        self.assertEqual(plain[3], weighted[3])                       # earlier games untouched


if __name__ == "__main__":
    unittest.main()


class SeasonChangeTest(unittest.TestCase):
    def test_star_leaving_and_arriving(self):
        history, by_game = season()                                    # star (30 pts, 36 min) plays for A
        history.append({"game_id": "n1", "home_id": "C", "away_id": "A", "season": "2026-27"})
        by_game["n1"] = [row("n1", "C", "star", 36, 28), row("n1", "A", "bench", 30, 10)]
        out = ab.season_changes(history, by_game)
        star_value = 30 - 0.35 * 36
        self.assertAlmostEqual(out[("A", "2026-27")]["before"], star_value, places=3)   # A loses its star
        self.assertLess(out[("A", "2026-27")]["raw_delta"], 0)
        self.assertEqual(out[("A", "2026-27")]["delta"], 0.0)          # only team that season: centred to 0
        self.assertNotIn(("C", "2026-27"), out)                         # C had no previous season: no boundary
        upcoming = {"game": {"game_id": "u", "home_id": "B", "away_id": "A", "season": "2026-27"},
                    "roster": {"B": {"b1", "star"}}}
        out2 = ab.season_changes(season()[0], season()[1], upcoming)
        self.assertGreater(out2[("B", "2026-27")]["raw_delta"], 0)      # B's roster now includes the star

    def test_later_opener_never_moves_an_earlier_teams_change(self):
        # AUDIT-3 F18: centring on the whole season let a LATER opening game change an earlier team's number
        history, by_game = season()
        history.append({"game_id": "n1", "home_id": "C", "away_id": "A", "season": "2026-27"})
        by_game["n1"] = [row("n1", "C", "star", 36, 28), row("n1", "A", "bench", 30, 10)]
        before = ab.season_changes(history, by_game)[("A", "2026-27")]["delta"]
        history.append({"game_id": "n2", "home_id": "B", "away_id": "C", "season": "2026-27"})
        by_game["n2"] = [row("n2", "B", "b1", 36, 40), row("n2", "C", "star", 36, 28)]
        after = ab.season_changes(history, by_game)
        self.assertEqual(after[("A", "2026-27")]["delta"], before)
        self.assertIn(("B", "2026-27"), after)

    def test_simultaneous_games_never_see_each_other(self):
        # AUDIT-3 F17: two games with the same tip time shared league averages updated mid-group
        from ninety.models import totals
        g = lambda gid, h, a, day, hs: {"game_id": gid, "scheduled_at": f"2026-01-{day:02d}T00:00:00+00:00",
                                        "season": "2025-26", "home_id": h, "away_id": a, "home_score": hs, "away_score": 100}
        warm = [g(f"w{i}", "A", "B", i + 1, 110) for i in range(3)] + [g(f"v{i}", "C", "D", i + 1, 105) for i in range(3)]
        probe = lambda score: totals.replay(warm + [g("x1", "C", "D", 9, score), g("x2", "A", "B", 9, 110)], {},
                                            totals.TotalsParams(league_lr=0.5))[-1]["exp_total"]
        self.assertAlmostEqual(probe(100), probe(160), places=9)
        from ninety.models.soccer import replay as soccer_replay
        m = lambda gid, h, a, hs: {"game_id": gid, "league_id": "EPL", "season": "2025-26", "status": "final",
                                   "scheduled_at": "2026-01-09T15:00:00+00:00", "home_id": h, "away_id": a,
                                   "home_score": hs, "away_score": 0}
        goals = lambda n: soccer_replay([m("x1", "C", "D", n), m("x2", "A", "B", 1)])[-1]["home_exp"]
        self.assertAlmostEqual(goals(0), goals(6), places=9)

    def test_roster_weight_moves_offense_only_at_boundary(self):
        from ninety.models import totals
        g = lambda i, s: {"game_id": f"t{i}", "scheduled_at": f"2026-0{1 + i // 28}-{i % 28 + 1:02d}T00:00:00+00:00",
                          "season": s, "home_id": "A", "away_id": "B", "home_score": 110, "away_score": 105}
        games = [g(0, "2025-26"), g(1, "2025-26"), g(2, "2026-27")]
        changes = {("A", "2026-27"): {"delta": 10.0}}
        plain = totals.replay(games, {}, totals.TotalsParams())
        moved = totals.replay(games, {}, totals.TotalsParams(roster_weight=1.0), season_changes=changes)
        self.assertEqual(plain[:2], moved[:2])
        self.assertGreater(moved[2]["exp_home"], plain[2]["exp_home"])
