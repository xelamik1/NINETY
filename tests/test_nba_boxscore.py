"""NBA box scores -> player_game_logs (roadmap P1.3). Recorded ESPN sample, no network."""
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import unittest
from ninety.runlog import RunLog
from ninety.sports.nba import boxscore, teams
from ninety.store.local import LocalStore

SUMMARY = json.loads((Path(__file__).parent / "fixtures" / "espn_nba_summary_401810785.json")
                     .read_text(encoding="utf-8"))
NOW = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)
GAME = {"game_id": "espn:nba:game:401810785", "league_id": "NBA", "season": "2025-26", "phase": "regular",
        "scheduled_at": "2026-03-09T01:00:00+00:00", "home_id": "nba:team:SAC", "away_id": "nba:team:CHI",
        "status": "final", "home_score": 126, "away_score": 110}


def athletes(body):
    for team in body["boxscore"]["players"]:
        for row in team["statistics"][0]["athletes"]:
            yield team["team"]["abbreviation"], row


def fetcher(body=SUMMARY, status="ok"):
    calls = []

    def fetch(url):
        calls.append(url)
        if status != "ok":
            return {"status": status, "error_code": "http_503", "body": None}
        return {"status": "ok", "error_code": None, "body": copy.deepcopy(body)}
    fetch.calls = calls
    return fetch


class BoxscoreTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", teams.store_rows())

    def tearDown(self):
        self.store.close()

    def pull(self, games=(GAME,), fetch=None, now=NOW):
        with RunLog(self.store, "pull-boxscores", {}) as run:
            boxscore.pull(self.store, run, list(games), fetch=fetch or fetcher(), now=now)
        return run

    def logs(self):
        return {r["player_id"]: r for r in self.store.select("player_game_logs", limit=1000)}

    def test_real_game_rows(self):
        run = self.pull()
        logs = self.logs()
        # 25 athletes in the box; ESPN sent one CHI row with no id or name -> rejected, never guessed.
        self.assertEqual(len(logs), 24)
        self.assertEqual(run.counts["logs_new"], 24)
        self.assertTrue(any("1 player rows failed validation" in e for e in run.errors))
        self.assertEqual(run.status, "partial")
        teams_seen = {r["team_id"] for r in logs.values()}
        self.assertEqual(teams_seen, {"nba:team:SAC", "nba:team:CHI"})
        self.assertEqual(sum(1 for r in logs.values() if r["starter"]), 10)

    def test_points_match_final_score(self):
        self.pull()
        totals = {}
        for r in self.logs().values():
            if not r["did_not_play"]:
                totals[r["team_id"]] = totals.get(r["team_id"], 0) + r["stats"]["pts"]
        self.assertEqual(totals["nba:team:SAC"], 126)
        # CHI's unnamed row scored 0, so the stored lines still add up to the final.
        self.assertEqual(totals["nba:team:CHI"], 110)

    def test_played_row_shape_and_minute_precision(self):
        self.pull()
        row = self.logs()["espn:nba:player:4017844"]  # Guerschon Yabusele, 22 min
        self.assertEqual((row["minutes_seconds"], row["minutes_precision"], row["did_not_play"]), (1320, "minutes", False))
        self.assertEqual(set(row["stats"]), {"pts", "reb", "ast", "tov", "stl", "blk", "oreb", "dreb", "pf",
                                             "fgm", "fga", "fg3m", "fg3a", "ftm", "fta"})
        self.assertNotIn("dnp_reason", row["stats"])

    def test_dnp_kept_with_reason_and_null_stats(self):
        self.pull()
        dnps = [r for r in self.logs().values() if r["did_not_play"]]
        self.assertEqual(len(dnps), 3)
        for r in dnps:
            self.assertIsNone(r["minutes_seconds"])
            self.assertIsNone(r["minutes_precision"])
            self.assertEqual(r["stats"]["dnp_reason"], "COACH'S DECISION")
            self.assertIsNone(r["stats"]["pts"])   # unknown, not 0

    def test_second_precision_and_missing_minutes(self):
        body = copy.deepcopy(SUMMARY)
        rows = [row for _, row in athletes(body) if row["stats"] and row["athlete"].get("id")]
        rows[0]["stats"][0] = "22:14"
        rows[1]["stats"][0] = "--"
        self.pull(fetch=fetcher(body))
        logs = self.logs()
        first, second = logs["espn:nba:player:" + rows[0]["athlete"]["id"]], logs["espn:nba:player:" + rows[1]["athlete"]["id"]]
        self.assertEqual((first["minutes_seconds"], first["minutes_precision"]), (1334, "seconds"))
        self.assertEqual((second["minutes_seconds"], second["minutes_precision"]), (None, None))
        self.assertFalse(second["did_not_play"])

    def test_players_table_and_last_team_moves_forward_only(self):
        self.pull()
        player = self.store.get("players", {"player_id": "espn:nba:player:4017844"})
        self.assertEqual((player["name"], player["last_team_id"]), ("Guerschon Yabusele", "nba:team:CHI"))
        self.store.upsert("players", {**{k: player[k] for k in ("player_id", "league_id", "name", "position", "provider_ids")},
                                      "last_team_id": "nba:team:NYK", "last_seen_at": "2026-04-01T00:00:00+00:00"})
        self.pull(now=datetime(2026, 10, 11, tzinfo=timezone.utc))   # older game, pulled later
        player = self.store.get("players", {"player_id": "espn:nba:player:4017844"})
        self.assertEqual(player["last_team_id"], "nba:team:NYK")

    def test_player_first_seen_in_injury_feed(self):
        # The injury feed creates players with no last_seen_at; a later box score must fill it in.
        self.store.upsert("players", {"player_id": "espn:nba:player:4017844", "league_id": "NBA",
                                      "name": "Guerschon Yabusele", "provider_ids": {"espn": "4017844"},
                                      "last_team_id": None, "last_seen_at": None})
        self.pull()
        player = self.store.get("players", {"player_id": "espn:nba:player:4017844"})
        self.assertEqual(player["last_team_id"], "nba:team:CHI")
        self.assertIsNotNone(player["last_seen_at"])

    def test_repull_unchanged_and_correction_appends(self):
        self.pull()
        run = self.pull(now=datetime(2026, 10, 10, 13, 0, tzinfo=timezone.utc))
        self.assertEqual((run.counts.get("logs_new"), run.counts["logs_unchanged"]), (0, 24))
        body = copy.deepcopy(SUMMARY)
        row = next(row for _, row in athletes(body) if row["athlete"].get("id") == "4017844")
        row["stats"][5] = "6"   # rebounds corrected 5 -> 6
        run = self.pull(fetch=fetcher(body), now=datetime(2026, 10, 10, 14, 0, tzinfo=timezone.utc))
        self.assertEqual(run.counts["logs_new"], 1)
        history = self.store.select("player_game_logs", {"player_id": "espn:nba:player:4017844"}, order_by="observed_at")
        self.assertEqual([r["stats"]["reb"] for r in history], [5, 6])

    def test_not_final_games_are_skipped(self):
        fetch = fetcher()
        run = self.pull(games=[{**GAME, "status": "live"}], fetch=fetch)
        self.assertEqual(fetch.calls, [])
        self.assertEqual(run.counts["games_not_final"], 1)
        self.assertEqual(self.logs(), {})

    def test_summary_still_live_is_rejected(self):
        body = copy.deepcopy(SUMMARY)
        body["header"]["competitions"][0]["status"]["type"].update({"name": "STATUS_IN_PROGRESS", "state": "in", "completed": False})
        run = self.pull(fetch=fetcher(body))
        self.assertTrue(any("summary is not final" in e for e in run.errors))
        self.assertEqual(self.logs(), {})

    def test_wrong_game_is_rejected(self):
        run = self.pull(games=[{**GAME, "home_id": "nba:team:LAL"}])
        self.assertTrue(any("summary rejected" in e for e in run.errors))
        run = self.pull(games=[{**GAME, "game_id": "espn:nba:game:401810786"}])
        self.assertTrue(any("summary rejected" in e for e in run.errors))
        self.assertEqual(self.logs(), {})

    def test_fetch_failure_reported(self):
        run = self.pull(fetch=fetcher(status="unavailable"))
        self.assertTrue(any("summary unavailable" in e for e in run.errors))
        self.assertEqual(run.counts.get("boxscores"), None)

    def test_summary_url(self):
        self.assertTrue(boxscore.summary_url(GAME).endswith("/nba/summary?event=401810785"))


if __name__ == "__main__":
    unittest.main()
