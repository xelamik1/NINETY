"""Starters 100% (roadmap A3). A simulated game day on recorded ESPN samples, no network."""
import contextlib
import copy
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import unittest
from ninety import __main__ as menu
from ninety.runlog import RunLog
from ninety.settings import Settings
from ninety.sports.nba import availability, lineups, teams
from ninety.store.local import LocalStore

FIXTURES = Path(__file__).parent / "fixtures"
SUMMARY = json.loads((FIXTURES / "espn_nba_summary_401810785.json").read_text(encoding="utf-8"))
INJURIES = json.loads((FIXTURES / "espn_nba_injuries_2026-10-10.json").read_text(encoding="utf-8"))
DAY = "2026-03-08"
TIP = datetime(2026, 3, 9, 1, 0, tzinfo=timezone.utc)      # CHI @ SAC, 8 PM ET on the 8th
GAME_ID = "espn:nba:game:401810785"


def pregame(with_players=True, drop=None, swap=None):
    """The recorded summary as it looks before tip: scheduled, starters flagged, no stats."""
    body = copy.deepcopy(SUMMARY)
    comp = body["header"]["competitions"][0]
    comp["status"] = {"type": {"name": "STATUS_SCHEDULED", "state": "pre", "completed": False}}
    for team in comp["competitors"]:
        team.pop("score", None)
    if not with_players:
        body["boxscore"] = {"teams": []}
        return body
    for team in body["boxscore"]["players"]:
        group = team["statistics"][0]
        rows = [{**a, "stats": [], "didNotPlay": None} for a in group["athletes"] if a["athlete"].get("id")]
        if drop and team["team"]["abbreviation"] == drop:     # one starter missing from the list
            first = next(r for r in rows if r["starter"])
            first["starter"] = False
        if swap and team["team"]["abbreviation"] == swap:      # late scratch: a bench player starts instead
            starter = next(r for r in rows if r["starter"])
            bench = next(r for r in rows if not r["starter"])
            starter["starter"], bench["starter"] = False, True
        group["athletes"] = rows
    return body


def scoreboard(state="pre"):
    comp = copy.deepcopy(SUMMARY["header"]["competitions"][0])
    comp["status"] = ({"type": {"name": "STATUS_SCHEDULED", "state": "pre", "completed": False}} if state == "pre"
                      else {"type": {"name": "STATUS_IN_PROGRESS", "state": "in", "completed": False},
                            "period": 1, "displayClock": "11:00"})
    for team in comp["competitors"]:
        team["score"] = "0"
    event = {"id": SUMMARY["header"]["id"], "date": comp["date"], "season": SUMMARY["header"]["season"],
             "status": comp["status"], "competitions": [comp]}
    return {"leagues": [{"slug": "nba"}], "events": [event]}


class FakeEspn:
    def __init__(self):
        self.summary = pregame(with_players=False)
        self.board = scoreboard()
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        body = (INJURIES if "/injuries" in url else self.board if "/scoreboard" in url
                else self.summary if "/summary" in url else None)
        if body is None:
            return {"status": "not_found", "error_code": "http_404", "body": None}
        return {"status": "ok", "error_code": None, "body": copy.deepcopy(body)}

    def summary_calls(self):
        return sum("/summary" in u for u in self.calls)


class LineupDayTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", teams.store_rows())
        self.espn = FakeEspn()
        self.state = {}

    def tearDown(self):
        self.store.close()

    def poll(self, minutes_before_tip):
        with RunLog(self.store, "watch-lineups", {}) as run:
            report = lineups.poll(self.store, run, DAY, self.state, fetch=self.espn,
                                  now=TIP - timedelta(minutes=minutes_before_tip))
        self.run = run
        return report[GAME_ID]

    def starters(self, team, status=lineups.CONFIRMED):
        return lineups.latest_starters(self.store, GAME_ID, f"nba:team:{team}", status)[0]

    def test_evidence_kept_near_tip_only_when_missing(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            def poll(minutes):
                with RunLog(self.store, "watch-lineups", {}) as run:
                    lineups.poll(self.store, run, DAY, self.state, fetch=self.espn, evidence_dir=folder,
                                 now=TIP - timedelta(minutes=minutes))
            poll(60)                                   # missing, but too early: nothing kept
            self.assertEqual(list(Path(folder).iterdir()), [])
            poll(25)                                   # missing near tip: raw summary kept
            self.assertEqual(len(list(Path(folder).glob("*.json"))), 1)
            self.espn.summary = pregame()
            poll(15)                                   # confirmed: nothing more kept
            self.assertEqual(len(list(Path(folder).glob("*.json"))), 1)

    def test_too_early_does_not_fetch_summary(self):
        self.poll(120)
        self.assertEqual(self.espn.summary_calls(), 0)

    def test_not_published_then_confirmed(self):
        entry = self.poll(60)
        self.assertEqual(entry["teams"]["nba:team:SAC"]["last"], "none")
        self.assertEqual(self.starters("SAC"), set())
        self.espn.summary = pregame()
        entry = self.poll(40)
        self.assertEqual(len(self.starters("SAC")), 5)
        self.assertEqual(len(self.starters("CHI")), 5)
        self.assertEqual(entry["teams"]["nba:team:SAC"]["confirmed_at"], TIP - timedelta(minutes=40))
        self.assertEqual(self.run.counts["starter_snapshots"], 2)

    def test_same_starters_not_stored_twice_but_late_scratch_is(self):
        self.espn.summary = pregame()
        self.poll(40)
        first = self.starters("CHI")
        self.poll(30)
        self.assertEqual(self.run.counts.get("starter_snapshots"), None)
        self.espn.summary = pregame(swap="CHI")
        self.poll(20)
        self.assertEqual(self.run.counts["starter_changes"], 1)
        self.assertNotEqual(self.starters("CHI"), first)
        self.assertEqual(len(self.starters("CHI")), 5)
        history = self.store.select("availability", {"game_id": GAME_ID, "team_id": "nba:team:CHI",
                                                     "status": "starting"}, limit=50)
        self.assertEqual(len(history), 10)        # both snapshots kept; nothing overwritten

    def test_four_starters_is_not_confirmed(self):
        self.espn.summary = pregame(drop="SAC")
        entry = self.poll(40)
        self.assertEqual(entry["teams"]["nba:team:SAC"]["last"], "partial")
        self.assertEqual(self.starters("SAC"), set())
        self.assertEqual(len(self.starters("CHI")), 5)
        self.assertTrue(any("lists 4 starters" in e for e in self.run.errors))

    def seed_previous_game(self, out_player=None):
        prev = {"id": "obs-prev", "game_id": "espn:nba:game:1", "league_id": "NBA", "season": "2025-26",
                "phase": "regular", "scheduled_at": (TIP - timedelta(days=2)).isoformat(),
                "home_id": "nba:team:SAC", "away_id": "nba:team:LAL", "status": "final", "home_score": 100,
                "away_score": 99, "source": "test", "observed_at": (TIP - timedelta(days=2)).isoformat()}
        self.store.insert("games", prev)
        ids = [f"espn:nba:player:90{i}" for i in range(7)]
        for pid in ids:
            self.store.upsert("players", {"player_id": pid, "league_id": "NBA", "name": pid})
        self.store.insert("player_game_logs", [
            {"id": f"pgl{i}", "game_id": "espn:nba:game:1", "player_id": pid, "team_id": "nba:team:SAC",
             "starter": i < 5, "did_not_play": False, "minutes_seconds": 1800, "minutes_precision": "minutes",
             "stats": {}, "source": "test", "observed_at": prev["observed_at"]} for i, pid in enumerate(ids)])
        if out_player is not None:
            snap = (TIP - timedelta(hours=3)).isoformat()
            self.store.insert("availability", [
                {"id": "m1", "league_id": "NBA", "team_id": "nba:team:SAC", "status": "team_snapshot",
                 "source": "espn_unofficial", "observed_at": snap},
                {"id": "o1", "league_id": "NBA", "team_id": "nba:team:SAC", "player_id": ids[out_player],
                 "status": "out", "source": "espn_unofficial", "observed_at": snap}])
        return ids

    def test_projection_drops_player_now_on_another_team(self):
        ids = self.seed_previous_game()
        seen = (TIP - timedelta(hours=10)).isoformat()                 # roster pulled this morning
        self.store.upsert("players", {"player_id": ids[1], "league_id": "NBA", "name": ids[1],
                                      "last_team_id": "nba:team:CHI", "last_seen_at": seen})
        self.poll(5)
        self.assertEqual(self.starters("SAC", lineups.PROJECTED), {ids[0], ids[2], ids[3], ids[4]})
        row = self.store.select("availability", {"status": lineups.PROJECTED, "team_id": "nba:team:SAC"}, limit=1)[0]
        self.assertEqual(row["raw"]["removed_moved_team"], [ids[1]])

    def test_projection_at_cutoff_removes_out_players_and_never_fills_in(self):
        ids = self.seed_previous_game(out_player=2)
        self.poll(30)                                  # not published, before cutoff: no projection yet
        self.assertEqual(self.starters("SAC", lineups.PROJECTED), set())
        entry = self.poll(5)                           # inside the 10-minute cutoff
        projected = self.starters("SAC", lineups.PROJECTED)
        self.assertEqual(projected, {ids[0], ids[1], ids[3], ids[4]})
        rows = self.store.select("availability", {"status": lineups.PROJECTED, "team_id": "nba:team:SAC"}, limit=10)
        self.assertEqual(rows[0]["source"], "ninety_projection")
        self.assertEqual((rows[0]["raw"]["complete"], rows[0]["raw"]["removed_out_or_doubtful"]), (False, [ids[2]]))
        self.assertTrue(any("4 of 5" in e for e in self.run.errors))
        self.assertIn("projected_at", entry["teams"]["nba:team:SAC"])
        self.assertTrue(any("no previous game for CHI" in e for e in self.run.errors))
        self.assertEqual(self.starters("SAC"), set())  # projections never count as confirmed

    def test_confirmed_team_is_not_projected(self):
        self.seed_previous_game()
        self.espn.summary = pregame()
        self.poll(5)
        self.assertEqual(self.starters("SAC", lineups.PROJECTED), set())

    def test_started_game_is_left_alone(self):
        self.espn.board = scoreboard(state="in")
        entry = self.poll(-5)
        self.assertTrue(entry["done"])
        self.assertEqual(self.espn.summary_calls(), 0)

    def test_injuries_refreshed_every_30_minutes(self):
        for minutes in (85, 80, 70, 50):
            self.poll(minutes)
        injury_calls = sum("/injuries" in u for u in self.espn.calls)
        self.assertEqual(injury_calls, 2)              # at T-85 and T-50 (35 min later)


class WaitAndReportTest(unittest.TestCase):
    def entry(self, tip, done=False):
        return {"game": {"game_id": "g", "scheduled_at": tip.isoformat(), "home_id": "nba:team:SAC",
                         "away_id": "nba:team:CHI"}, "teams": {}, "done": done}

    def test_next_wait(self):
        self.assertEqual(lineups.next_wait({"g": self.entry(TIP)}, TIP - timedelta(minutes=60)), 300)
        self.assertEqual(lineups.next_wait({"g": self.entry(TIP)}, TIP - timedelta(minutes=20)), 120)
        far = lineups.next_wait({"g": self.entry(TIP)}, TIP - timedelta(hours=5))
        self.assertEqual(far, 1800)                   # long sleeps capped at 30 min
        self.assertIsNone(lineups.next_wait({"g": self.entry(TIP, done=True)}, TIP))

    def test_coverage_text(self):
        e = self.entry(TIP)
        e["teams"] = {"nba:team:SAC": {"confirmed_at": TIP - timedelta(minutes=35)},
                      "nba:team:CHI": {"projected_at": TIP - timedelta(minutes=8)}}
        text = lineups.coverage({"g": e})
        self.assertIn("SAC confirmed 35 min before tip", text)
        self.assertIn("CHI PROJECTED (not confirmed)", text)


class CommandLoopTest(unittest.TestCase):
    def test_loop_runs_until_tip_then_reports(self):
        store = LocalStore()
        espn = FakeEspn()
        espn.summary = pregame()
        times = [TIP - timedelta(minutes=45)]
        clock = lambda: times[-1]
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            times.append(times[-1] + timedelta(seconds=seconds))
            if times[-1] >= TIP:
                espn.board = scoreboard(state="in")

        class Args:
            date, once, cutoff_minutes, league = DAY, False, 10, "NBA"
        try:
            store.upsert("teams", teams.store_rows())
            with RunLog(store, "watch-lineups", {}) as run:
                ctx = menu.Context(Settings(), store, run)
                with contextlib.redirect_stdout(io.StringIO()):
                    text = menu.watch_lineups(ctx, Args, sleep=sleep, clock=clock, fetch=espn)
            self.assertIn("SAC confirmed 45 min before tip", text)
            self.assertTrue(sleeps and max(sleeps) <= 300)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()


class CoreLineupTest(unittest.TestCase):
    def test_core_roster_starters_parsed(self):
        from ninety.sports.nba import teams as t
        game = {"game_id": "espn:nba:game:5", "home_id": "nba:team:LAC", "away_id": "nba:team:SAC", "status": "scheduled"}
        def fetch(url):
            if url.endswith("/competitions/5"):
                return {"status": "ok", "error_code": None, "body": {"lineupAvailable": True, "competitors": [
                    {"id": t.code_for("nba:team:LAC", "espn_id"), "roster": {"$ref": "http://sports.core.api.espn.com/r/lac"}},
                    {"id": t.code_for("nba:team:SAC", "espn_id"), "roster": {"$ref": "http://evil.example.com/r"}}]}}
            if url == "https://sports.core.api.espn.com/r/lac":
                return {"status": "ok", "error_code": None, "body": {"entries": [
                    {"playerId": str(100 + i), "displayName": f"P{i}", "starter": i < 5} for i in range(12)]}}
            return {"status": "not_found", "error_code": "http_404", "body": None}
        players, rows, info = lineups.core_lineup(game, fetch, "2026-10-22T02:00:00+00:00")
        self.assertEqual(len(rows), 5)
        self.assertEqual({r["team_id"] for r in rows}, {"nba:team:LAC"})
        self.assertEqual(rows[0]["source"], "espn_core_lineup")
        self.assertEqual(info["rosters"]["nba:team:SAC"], "unexpected roster host")       # never follows other hosts
        self.assertTrue(info["lineupAvailable"])
