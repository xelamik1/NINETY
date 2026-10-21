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

    def test_out_players(self):
        avail = {"A": {"injuries": [{"player_id": "x", "status": "out"}, {"player_id": "y", "status": "questionable"},
                                    {"player_id": "z", "status": "doubtful"}]}}
        self.assertEqual(ab.out_players(avail), {"A": {"x", "z"}})


if __name__ == "__main__":
    unittest.main()
