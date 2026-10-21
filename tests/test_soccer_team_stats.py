"""Soccer team match stats (B12): corners etc. from the summary; unknown stays unknown."""
import unittest
from ninety.sports.soccer import boxscore, clubs
from ninety.store.local import LocalStore


class TeamStatsTest(unittest.TestCase):
    def test_rows_and_idempotent(self):
        rows = [r for r in clubs.store_rows() if r["league_id"] == "EPL"]
        home, away = rows[0], rows[1]
        game = {"game_id": "espn:soc:game:5", "league_id": "EPL", "home_id": home["team_id"], "away_id": away["team_id"]}
        summary = {"boxscore": {"teams": [
            {"team": {"id": home["provider_ids"]["espn"]}, "statistics": [
                {"name": "wonCorners", "displayValue": "8"}, {"name": "possessionPct", "displayValue": "52.5"},
                {"name": "totalShots", "displayValue": ""}]},
            {"team": {"id": away["provider_ids"]["espn"]}, "statistics": [{"name": "wonCorners", "displayValue": "2"}]},
            {"team": {"id": "999999"}, "statistics": [{"name": "wonCorners", "displayValue": "5"}]}]}}
        out = boxscore.team_stats_rows(summary, game, "2026-10-21T10:00:00+00:00")
        self.assertEqual([r["stats"] for r in out], [{"corners": 8, "possession": 52.5}, {"corners": 2}])  # blank = unknown
        store = LocalStore()
        try:
            store.upsert("teams", clubs.store_rows())
            self.assertEqual(boxscore.store_team_stats(store, out), 2)
            again = boxscore.team_stats_rows(summary, game, "2026-10-21T11:00:00+00:00")
            self.assertEqual(boxscore.store_team_stats(store, again), 0)          # same stats later: nothing new
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
