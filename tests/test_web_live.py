"""Live mode + search (roadmap B10 part 2)."""
import unittest
from ninety.web import live
from tests.test_plugins import UPCOMING, store_with_games

SUMMARY = {"header": {"competitions": [{"status": {"type": {"state": "in", "shortDetail": "Q3 4:12"},
                                                   "displayClock": "4:12", "period": 3},
                                        "competitors": [{"homeAway": "home", "score": "71"},
                                                        {"homeAway": "away", "score": "66"}]}]},
           "boxscore": {"players": [{"team": {"id": "2"}, "statistics": [{
               "keys": ["minutes", "points", "rebounds", "assists"],
               "athletes": [{"athlete": {"displayName": "Jayson Tatum"}, "stats": ["28", "22", "7", "4"]},
                            {"athlete": {"displayName": "Bench Guy"}, "stats": ["--", "--", "--", "--"]}]}]}]}}


class LiveSearchTest(unittest.TestCase):
    def setUp(self):
        self.store = store_with_games()
        self.store.upsert("players", {"player_id": "espn:nba:player:1", "league_id": "NBA", "name": "Nikola Jokić",
                                      "last_team_id": "nba:team:DEN"})

    def tearDown(self):
        self.store.close()

    def test_live_reads_espn_and_writes_nothing(self):
        self.store.insert("games", dict(UPCOMING, id="obs-live", game_id="espn:nba:game:401999999"))
        before = {t: len(self.store.select(t, limit=1000)) for t in ("games", "forecasts", "availability")}
        view = live.live(self.store, "espn:nba:game:401999999", fetch=lambda url: {"status": "ok", "error_code": None, "body": SUMMARY})
        self.assertEqual((view["state"], view["score"], view["period"]), ("in", ["71", "66"], 3))
        self.assertEqual([p["name"] for p in view["players"]], ["Jayson Tatum"])      # DNP-style rows hidden
        after = {t: len(self.store.select(t, limit=1000)) for t in ("games", "forecasts", "availability")}
        self.assertEqual(before, after)

    def test_live_failures(self):
        self.assertIsNone(live.live(self.store, "espn:nba:game:nope"))
        down = live.live(self.store, UPCOMING["game_id"], fetch=lambda url: {"status": "unavailable", "error_code": "x", "body": None})
        self.assertFalse(down["available"])
        self.assertIsNone(live.summary_url("NBA", "espn:nba:game:abc"))

    def test_search(self):
        r = live.search(self.store, "celt")
        self.assertTrue(any(x["kind"] == "team" and x["name"] == "Boston Celtics" for x in r["results"]))
        self.assertTrue(any(x["kind"] == "player" for x in live.search(self.store, "jokic")["results"]))   # accent-insensitive
        self.assertEqual(live.search(self.store, "x")["results"], [])
        self.assertTrue(any(x["kind"] == "team" for x in live.search(self.store, "BOS")["results"]))      # abbreviation


if __name__ == "__main__":
    unittest.main()
