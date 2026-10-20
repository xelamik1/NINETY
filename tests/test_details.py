import hermetic_env  # noqa: F401  (drop personal NINETY_* settings before anything reads them)
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ninety.collection import collect
from ninety.details import (innings_outs, minutes_seconds, mlb_details, basketball_details,
                            collect_details, game_view, coverage, detail_endpoint)
from ninety.ledger import Ledger
from ninety.cli import dispatch
from ninety.providers import normalize
from ninety.settings import Settings
from test_collection import baseball, mlb_payload, basketball


def mlb_feed():
    game = baseball()
    player = {"person": {"id": 5, "fullName": "Fixture Pitcher"}, "stats": {
        "pitching": {"inningsPitched": "4.2", "outs": 14, "strikeOuts": 5, "gamesStarted": 1,
                     "numberOfPitches": 70, "battersFaced": 20}},
        "seasonStats": {"pitching": {"strikeOuts": 999}}}
    return {"gamePk": 100, "gameData": {"game": {"type": "R", "season": "2026", "gameNumber": 1},
            "datetime": {"dateTime": game["gameDate"]}, "status": {"abstractGameState": "Final"},
            "teams": {s: game["teams"][s]["team"] for s in ("home", "away")}},
            "liveData": {"linescore": {"teams": {"home": {"runs": 0}, "away": {"runs": 1}}},
                         "boxscore": {"teams": {"home": {"team": {"id": 1}, "players": {"ID5": player}},
                                                "away": {"team": {"id": 2}, "players": {}}}}}}


def bball_feed(league="NBA"):
    header = basketball(league)["events"][0]
    header["league"] = {"slug": league.lower()}
    return {"header": header, "boxscore": {"players": [{"team": {"id": "10"}, "statistics": [{
        "keys": ["minutes", "points", "rebounds", "threePointFieldGoalsMade-threePointFieldGoalsAttempted"],
        "athletes": [{"athlete": {"id": "1", "displayName": "Fixture Player"}, "starter": True,
                      "didNotPlay": False, "reason": "UNRELIABLE GENERIC REASON", "stats": ["20:30", "12", "0", "2-4"]}]}]}]}}


class DetailContracts(unittest.TestCase):
    def setUp(self):
        self.mlb = normalize(mlb_payload(baseball()), "MLB")["events"][0]
        self.nba = normalize(basketball(), "NBA")["events"][0]

    def test_innings_are_outs_not_decimal_innings(self):
        self.assertEqual(innings_outs("4.2"), 14)
        self.assertEqual(innings_outs("0.0"), 0)
        self.assertIsNone(innings_outs(None))
        for invalid in ("4.3", "4.5", 4.2, "-1.0"):
            with self.assertRaises(ValueError): innings_outs(invalid)

    def test_game_pitching_and_season_totals_are_separate(self):
        result = mlb_details(mlb_feed(), self.mlb)
        self.assertEqual(result["players"][0]["pitching"]["strikeouts"], 5)
        self.assertEqual(result["players"][0]["pitching"]["innings_outs"], 14)
        self.assertNotIn("999", json.dumps(result))
        self.assertIsNone(result["players"][0]["batting"]["hits"])
        self.assertEqual(result["lineup_confirmation"], "unknown")
        self.assertEqual(result["event"]["home"]["score"], 0)

    def test_innings_disagreement_rejects_row(self):
        feed = mlb_feed()
        feed["liveData"]["boxscore"]["teams"]["home"]["players"]["ID5"]["stats"]["pitching"]["outs"] = 15
        result = mlb_details(feed, self.mlb)
        self.assertEqual(len(result["rejected"]), 1)
        self.assertEqual(result["players"], [])

    def test_impossible_batting_and_pitching_counts_rejected(self):
        for stat_group, values in (("batting", {"hits": 5, "atBats": 4}), ("pitching", {"strikeOuts": 10, "battersFaced": 5})):
            feed = mlb_feed()
            feed["liveData"]["boxscore"]["teams"]["home"]["players"]["ID5"]["stats"][stat_group] = values
            self.assertEqual(len(mlb_details(feed, self.mlb)["rejected"]), 1)

    def test_wrong_event_or_side_rejected(self):
        feed = mlb_feed()
        feed["gamePk"] = 101
        with self.assertRaises(ValueError): mlb_details(feed, self.mlb)
        feed = mlb_feed()
        feed["gameData"]["teams"]["home"]["id"] = 99
        with self.assertRaises(ValueError): mlb_details(feed, self.mlb)

    def test_changed_time_preserved(self):
        feed = mlb_feed()
        feed["gameData"]["datetime"]["dateTime"] = "2026-10-07T00:00:00Z"
        event = mlb_details(feed, self.mlb)["event"]
        self.assertTrue(event["schedule_changed"])
        self.assertEqual(event["scheduled_at"], "2026-10-07T00:00:00+00:00")

    def test_basketball_minutes_zero_and_absent_fields(self):
        result = basketball_details(bball_feed(), self.nba)
        player = result["players"][0]
        self.assertEqual(player["stats"]["minutes_seconds"], 1230)
        self.assertEqual(player["stats"]["rebounds"], 0)
        self.assertIsNone(player["stats"]["assists"])
        self.assertIsNone(player["did_not_play_reason"])
        self.assertEqual(player["stats"]["threes"], {"made": 2, "attempted": 4})
        self.assertEqual(result["availability"]["status"], "unknown")

    def test_minutes_precision(self):
        self.assertEqual(minutes_seconds("20"), 1200)
        with self.assertRaises(ValueError): minutes_seconds("20:90")

    def test_wnba_uses_wnba_route_and_identity(self):
        expected = normalize(basketball("WNBA"), "WNBA")["events"][0]
        self.assertIn("/wnba/", detail_endpoint(expected)[1])
        result = basketball_details(bball_feed("WNBA"), expected)
        self.assertTrue(result["players"][0]["player_id"].startswith("espn:wnba:"))
        with self.assertRaises(ValueError): basketball_details(bball_feed("WNBA"), self.nba)

    def test_dnp_is_not_a_zero_game(self):
        feed = bball_feed()
        player = feed["boxscore"]["players"][0]["statistics"][0]["athletes"][0]
        player.update(didNotPlay=True, stats=[])
        result = basketball_details(feed, self.nba)["players"][0]
        self.assertTrue(result["did_not_play"])
        self.assertIsNone(result["stats"]["points"])
        self.assertIsNone(result["stats"]["minutes_seconds"])

    def test_dnp_cannot_have_made_threes(self):
        feed = bball_feed()
        player = feed["boxscore"]["players"][0]["statistics"][0]["athletes"][0]
        player.update(didNotPlay=True, stats=["0", "0", "0", "1-1"])
        self.assertEqual(len(basketball_details(feed, self.nba)["rejected"]), 1)

    def test_column_mismatch_rejected(self):
        feed = bball_feed()
        feed["boxscore"]["players"][0]["statistics"][0]["athletes"][0]["stats"] = ["12"]
        result = basketball_details(feed, self.nba)
        self.assertEqual(result["players"], [])
        self.assertEqual(len(result["rejected"]), 1)

    def test_incomplete_boxscore_does_not_invent_roster(self):
        feed = bball_feed()
        del feed["boxscore"]
        result = basketball_details(feed, self.nba)
        self.assertEqual(result["players"], [])

    def test_duplicate_players_and_wrong_team(self):
        feed = bball_feed()
        group = feed["boxscore"]["players"][0]["statistics"][0]
        group["athletes"].append(copy.deepcopy(group["athletes"][0]))
        self.assertEqual(len(basketball_details(feed, self.nba)["rejected"]), 1)
        feed["boxscore"]["players"][0]["team"]["id"] = "99"
        with self.assertRaises(ValueError): basketball_details(feed, self.nba)


class DetailHistory(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = Ledger(Path(self.directory.name)/"test.sqlite3")
        self.settings = Settings(network_enabled=True)
        result = collect(self.store, {"league": "MLB", "date": "2026-10-06"}, self.settings,
                         lambda *a, **k: {"status": "ok", "error_code": None, "body": mlb_payload(baseball())},
                         lambda: "2026-10-06T20:00:00Z")
        self.query = {"collection_id": result["collection_id"], "event_id": "mlb:game:100"}

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def capture(self, body=None, status="ok", instant="2026-10-06T21:00:00Z"):
        return collect_details(self.store, self.query, self.settings,
                               lambda *a, **k: {"status": status, "error_code": None, "body": body}, lambda: instant)

    def test_invalid_parent_blocks_before_network(self):
        with self.assertRaises(ValueError):
            collect_details(self.store, {**self.query, "event_id": "mlb:game:999"}, self.settings,
                            lambda *a, **k: self.fail("must not fetch"))

    def test_forecast_not_created_and_raw_season_preserved_only_in_body(self):
        result = self.capture(mlb_feed())
        record = self.store.get(result["detail_id"])
        self.assertFalse(record["pregame_feature_ready"])
        self.assertIsNone(record["published_at"])
        self.assertIn("999", json.dumps(record["body"]))
        self.assertEqual(self.store.list("forecast"), [])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM links WHERE child=?", (result["detail_id"],)).fetchone()[0], 1)

    def test_asof_revisions_and_failed_refresh(self):
        self.capture(mlb_feed())
        self.assertEqual(game_view(self.store, "mlb:game:100", "2026-10-06T20:59:59Z")["status"], "not_collected")
        fresh = game_view(self.store, "mlb:game:100", "2026-10-06T21:00:01Z")
        self.assertEqual(fresh["status"], "ok")
        self.capture(status="not_found", instant="2026-10-06T21:00:30Z")
        stale = game_view(self.store, "mlb:game:100", "2026-10-06T21:00:40Z")
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["latest_attempt_status"], "not_found")
        self.assertEqual(stale["detail"]["event"]["status"], "unknown")
        self.assertEqual(game_view(self.store, "mlb:game:100", "2026-10-06T21:00:01Z"), fresh)

    def test_bad_schema_and_disabled_are_explicit(self):
        self.assertEqual(self.capture({})["status"], "schema_invalid")
        result = collect_details(self.store, self.query, Settings(), lambda *a, **k: self.fail("network disabled"))
        self.assertEqual(result["status"], "disabled")

    def test_detail_jobs_idempotent_and_shared_worker(self):
        packet = {**self.query, "idempotency_key": "detail-test"}
        first = dispatch(self.store, "enqueue-game", packet)
        self.assertEqual(first, dispatch(self.store, "enqueue-game", packet))
        with patch.dict(os.environ, {"NINETY_NETWORK_ENABLED": "false", "NINETY_SECRET_FILE": ""}):
            result = dispatch(self.store, "worker-once", {})
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["result"]["status"], "disabled")

    def test_coverage_reports_blockers_not_readiness(self):
        self.capture(mlb_feed())
        report = coverage(self.store, {"league": "MLB", "date": "2026-10-06"}, "2026-10-06T21:00:01Z")
        self.assertEqual(report["events"][0]["player_rows"], 1)
        self.assertIn("model_not_fitted", report["events"][0]["blockers"])
        self.assertFalse(report["forecast_ready"])


if __name__ == "__main__":
    unittest.main()
