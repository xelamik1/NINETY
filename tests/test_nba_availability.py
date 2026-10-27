"""NBA availability snapshots (roadmap P1.5). Recorded ESPN samples, no network."""
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import unittest
from ninety.runlog import RunLog
from ninety.sports.nba import availability, teams
from ninety.store.local import LocalStore

FIXTURES = Path(__file__).parent / "fixtures"
INJURIES = json.loads((FIXTURES / "espn_nba_injuries_2026-10-10.json").read_text(encoding="utf-8"))
SUMMARY = json.loads((FIXTURES / "espn_nba_summary_401810785.json").read_text(encoding="utf-8"))
T1 = datetime(2026, 10, 10, 14, 0, tzinfo=timezone.utc)
T2 = datetime(2026, 10, 10, 17, 0, tzinfo=timezone.utc)
GAME = {"game_id": "espn:nba:game:401810785", "league_id": "NBA", "phase": "regular", "status": "scheduled",
        "scheduled_at": "2026-03-09T01:00:00+00:00", "home_id": "nba:team:SAC", "away_id": "nba:team:CHI"}


def respond(body, status="ok"):
    return lambda url: ({"status": "ok", "error_code": None, "body": copy.deepcopy(body)} if status == "ok"
                        else {"status": status, "error_code": "http_503", "body": None})


def pregame(summary, with_players=True):
    body = copy.deepcopy(summary)
    body["header"]["competitions"][0]["status"] = {"type": {"name": "STATUS_SCHEDULED", "state": "pre", "completed": False}}
    for team in body["header"]["competitions"][0]["competitors"]:
        team.pop("score", None)
    if with_players:
        for team in body["boxscore"]["players"]:   # before tip: starters known, no stats yet
            group = team["statistics"][0]
            group["athletes"] = [{**a, "stats": [], "didNotPlay": None} for a in group["athletes"]
                                 if a["athlete"].get("id")]
    else:
        body["boxscore"] = {"teams": []}
    return body


class InjuryTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", teams.store_rows())

    def tearDown(self):
        self.store.close()

    def pull(self, body=INJURIES, now=T1, status="ok"):
        with RunLog(self.store, "pull-availability", {}) as run:
            listed = availability.pull_injuries(self.store, run, fetch=respond(body, status), now=now)
        return run, listed

    def by_player(self, name_part):
        for row in self.store.select("availability", limit=1000):
            if row["player_id"]:
                player = self.store.get("players", {"player_id": row["player_id"]})
                if name_part in player["name"]:
                    return row
        return None

    def test_rows_and_status_mapping(self):
        run, listed = self.pull()
        self.assertEqual(len(listed), 9)
        self.assertEqual(run.counts["teams_checked"], 2)
        statuses = sorted(r["status"] for r in listed)
        self.assertEqual(statuses.count("day_to_day"), 5)   # not translated to "questionable"
        self.assertEqual(statuses.count("out"), 4)
        dort = self.by_player("Dort")
        self.assertEqual((dort["team_id"], dort["source"], dort["raw"]["espn_status"]),
                         ("nba:team:ATL", "espn_unofficial", "Day-To-Day"))
        self.assertEqual(dort["player_id"], "espn:nba:player:4397020")
        self.assertIsNotNone(dort["source_published_at"])

    def test_two_pulls_two_snapshots(self):
        # C11d: an identical second pull stores only the markers (pointing back), same answer when read
        from ninety.sports.nba.availability import snapshot_rows
        self.pull(now=T1)
        first = len(self.store.select("availability", limit=1000))
        self.pull(now=T2)
        rows = self.store.select("availability", limit=1000)
        second = [r for r in rows if r["observed_at"][:16] == "2026-10-10T17:00"]
        self.assertTrue(all(r["status"] == "team_snapshot" or r["team_id"] is None for r in second))
        self.assertLess(len(rows), 2 * first)
        for team in ("nba:team:ATL", "nba:team:LAC"):
            checked_1, _, rows_1 = snapshot_rows(self.store, team, T1)
            checked_2, content_2, rows_2 = snapshot_rows(self.store, team, T2)
            self.assertEqual(checked_2[:16], "2026-10-10T17:00")              # we know we checked again
            self.assertEqual(content_2, checked_1)                           # ...and nothing had changed
            self.assertEqual(sorted(r["id"] for r in rows_2), sorted(r["id"] for r in rows_1))

    def test_changed_list_is_stored_in_full(self):
        from ninety.sports.nba.availability import snapshot_rows
        self.pull(now=T1)
        body = json.loads(json.dumps(INJURIES))
        body["injuries"][0]["injuries"] = body["injuries"][0]["injuries"][:-1]       # one player dropped off
        self.pull(now=T2, body=body)
        team = teams.resolve("espn_id", str(body["injuries"][0]["id"]))
        checked, content, rows = snapshot_rows(self.store, team, T2)
        self.assertEqual(checked, content)                                   # a real new list
        self.assertEqual(len(rows), len(body["injuries"][0]["injuries"]))

    def test_team_snapshot_marks_checked_teams_only(self):
        self.pull()
        markers = [r for r in self.store.select("availability", limit=1000) if r["status"] == "team_snapshot"]
        self.assertEqual({m["team_id"] for m in markers}, {"nba:team:ATL", "nba:team:LAC"})
        self.assertEqual({m["detail"] for m in markers}, {"4 players listed", "5 players listed"})

    def test_unlisted_players_are_not_marked_healthy(self):
        self.pull()
        statuses = {r["status"] for r in self.store.select("availability", limit=1000)}
        self.assertFalse(statuses & {"available", "active", "healthy"})

    def test_team_conflict_leaves_team_empty(self):
        run, _ = self.pull()
        ingram = self.by_player("Ingram")
        self.assertIsNone(ingram["team_id"])
        self.assertTrue(ingram["raw"]["team_conflict"])
        self.assertEqual(ingram["raw"]["listed_under"], "nba:team:LAC")
        self.assertTrue(any("Ingram" in e and "TOR" in e for e in run.errors))

    def test_team_conflict_resolved_by_stored_roster(self):
        first, _ = self.pull()
        pid = self.by_player("Ingram")["player_id"]
        row = self.store.get("players", {"player_id": pid})
        self.store.upsert("players", [{**{k: v for k, v in row.items() if k not in ("created_at", "updated_at")},
                                       "last_team_id": "nba:team:LAC"}])           # roster says LAC
        run, _ = self.pull(now=T1 + timedelta(minutes=30))
        rows = [r for r in self.store.select("availability", {"player_id": pid}, order_by="observed_at", limit=10)]
        self.assertEqual(rows[-1]["team_id"], "nba:team:LAC")
        self.assertTrue(rows[-1]["raw"]["team_from_roster"])
        self.assertFalse(any("Ingram" in e for e in run.errors))

    def test_unknown_status_and_missing_player_id(self):
        body = copy.deepcopy(INJURIES)
        entries = body["injuries"][0]["injuries"]
        entries[0]["status"] = "Personal"
        entries[1]["athlete"]["links"] = []
        run, listed = self.pull(body)
        self.assertEqual(len(listed), 8)
        self.assertIn("unknown", {r["status"] for r in listed})
        self.assertTrue(any("without player id" in e for e in run.errors))

    def test_injury_feed_does_not_move_existing_player(self):
        self.store.upsert("players", {"player_id": "espn:nba:player:4397020", "league_id": "NBA", "name": "Luguentz Dort",
                                      "provider_ids": {"espn": "4397020"}, "last_team_id": "nba:team:OKC",
                                      "last_seen_at": "2026-04-12T00:00:00+00:00"})
        self.pull()
        self.assertEqual(self.store.get("players", {"player_id": "espn:nba:player:4397020"})["last_team_id"], "nba:team:OKC")

    def test_bad_feed_and_failure(self):
        run, listed = self.pull(body={"injuries": []})
        self.assertEqual(listed, [])
        self.assertTrue(any("injuries rejected" in e for e in run.errors))
        run, listed = self.pull(status="unavailable")
        self.assertTrue(any("injuries unavailable" in e for e in run.errors))
        self.assertEqual(self.store.select("availability"), [])

    def test_player_id_from_links(self):
        athlete = {"links": [{"href": "https://www.espn.com/nba/player/_/id/4397020/luguentz-dort"},
                             {"href": "https://www.espn.com/nba/player/stats/_/id/4397020/luguentz-dort"}]}
        self.assertEqual(availability.espn_player_id(athlete), "4397020")
        athlete["links"].append({"href": "https://www.espn.com/nba/player/_/id/999/someone-else"})
        self.assertIsNone(availability.espn_player_id(athlete))   # conflicting ids -> no guess
        self.assertIsNone(availability.espn_player_id({"links": []}))


class LineupTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", teams.store_rows())

    def tearDown(self):
        self.store.close()

    def pull(self, body, games=(GAME,)):
        with RunLog(self.store, "pull-availability", {}) as run:
            availability.pull_lineups(self.store, run, list(games), fetch=respond(body), now=T1)
        return run

    def test_starters_stored_when_published(self):
        run = self.pull(pregame(SUMMARY))
        rows = self.store.select("availability", limit=100)
        self.assertEqual(len(rows), 10)
        self.assertEqual({r["status"] for r in rows}, {"starting"})
        self.assertEqual({r["game_id"] for r in rows}, {GAME["game_id"]})
        self.assertEqual(sum(r["team_id"] == "nba:team:SAC" for r in rows), 5)
        self.assertEqual(run.counts["lineups"], 1)

    def test_not_published_writes_nothing(self):
        run = self.pull(pregame(SUMMARY, with_players=False))
        self.assertEqual(self.store.select("availability"), [])
        self.assertEqual(run.counts["lineups_not_published"], 1)

    def test_wrong_game_lineup_rejected(self):
        run = self.pull(pregame(SUMMARY), games=[{**GAME, "home_id": "nba:team:LAL"}])
        self.assertEqual(self.store.select("availability"), [])
        self.assertTrue(any("lineup rejected" in e for e in run.errors))

    def test_only_scheduled_games_checked(self):
        run = self.pull(pregame(SUMMARY), games=[{**GAME, "status": "final"}])
        self.assertEqual(self.store.select("availability"), [])
        self.assertEqual(run.counts, {})


if __name__ == "__main__":
    unittest.main()
