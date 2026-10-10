"""NBA slate + standings (roadmap P1.2). Recorded ESPN samples, no network."""
import contextlib
import copy
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import unittest
from ninety import __main__ as menu
from ninety.eastern import to_eastern, today_eastern
from ninety.runlog import RunLog
from ninety.settings import Settings
from ninety.sports.nba import slate
from ninety.store.local import LocalStore

FIXTURES = Path(__file__).parent / "fixtures"
DAY = "2026-10-10"
NOW = datetime(2026, 10, 10, 16, 0, tzinfo=timezone.utc)


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


SCOREBOARD = load("espn_nba_scoreboard_2026-10-10.json")
STANDINGS_2026 = load("espn_nba_standings_2026_regular.json")


def standings_for(year):
    body = copy.deepcopy(STANDINGS_2026)
    body["season"]["year"] = year
    return body


def fake_fetch(scoreboard=SCOREBOARD, standings=None, fail=()):
    standings = standings if standings is not None else standings_for(2027)
    calls = []

    def fetch(url):
        calls.append(url)
        kind = "standings" if "/standings?" in url else "scoreboard"
        if kind in fail:
            return {"status": "unavailable", "error_code": "network_failure", "body": None}
        return {"status": "ok", "error_code": None, "body": copy.deepcopy(scoreboard if kind == "scoreboard" else standings)}
    fetch.calls = calls
    return fetch


class SlatePullTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()

    def tearDown(self):
        self.store.close()

    def pull(self, fetch=None, now=NOW, day=DAY):
        with RunLog(self.store, "pull-slate", {}) as run:
            games = slate.pull(self.store, run, day, fetch=fetch or fake_fetch(), now=now)
        return run, games

    def test_games_and_records_written(self):
        run, games = self.pull()
        # 6 events: 3 real, postponed, overseas opponent (skipped), final.
        self.assertEqual(len(games), 5)
        self.assertEqual(run.counts["games_new"], 5)
        self.assertEqual(run.counts["games_unmatched"], 1)
        self.assertEqual(run.counts["records_new"], 30)
        self.assertEqual(len(self.store.select("team_records")), 30)
        self.assertTrue(any("Real Madrid" in e for e in run.errors))
        first = self.store.latest("games", {"game_id": "espn:nba:game:401902645"})
        self.assertEqual((first["away_id"], first["home_id"]), ("nba:team:LAC", "nba:team:TOR"))
        self.assertEqual((first["season"], first["phase"], first["status"]), ("2026-27", "preseason", "scheduled"))

    def test_scheduled_game_has_no_fake_zero_score(self):
        self.pull()
        game = self.store.latest("games", {"game_id": "espn:nba:game:401902645"})
        self.assertIsNone(game["home_score"])
        self.assertIsNone(game["away_score"])
        self.assertIsNone(game["period"])

    def test_final_keeps_scores_and_postponed_is_postponed(self):
        self.pull()
        final = self.store.latest("games", {"game_id": "espn:nba:game:900000003"})
        self.assertEqual((final["status"], final["home_score"], final["away_score"]), ("final", 112, 108))
        postponed = self.store.latest("games", {"game_id": "espn:nba:game:900000001"})
        self.assertEqual(postponed["status"], "postponed")
        self.assertIsNone(postponed["home_score"])

    def test_unchanged_repull_writes_nothing_new(self):
        self.pull()
        run, _ = self.pull(now=datetime(2026, 10, 10, 17, 0, tzinfo=timezone.utc))
        self.assertEqual(run.counts.get("games_new"), 0)
        self.assertEqual(run.counts["games_unchanged"], 5)
        self.assertEqual(run.counts.get("records_new"), 0)
        self.assertEqual(len(self.store.select("games")), 5)

    def test_changed_game_appends_new_observation(self):
        self.pull()
        later = copy.deepcopy(SCOREBOARD)
        comp = later["events"][0]["competitions"][0]
        comp["status"]["type"].update({"name": "STATUS_IN_PROGRESS", "state": "in", "completed": False})
        comp["status"].update({"period": 2, "displayClock": "4:12"})
        for team, score in zip(comp["competitors"], ("50", "47")):
            team["score"] = score
        self.pull(fetch=fake_fetch(scoreboard=later), now=datetime(2026, 10, 10, 23, 30, tzinfo=timezone.utc))
        rows = self.store.select("games", {"game_id": "espn:nba:game:401902645"}, order_by="observed_at")
        self.assertEqual([r["status"] for r in rows], ["scheduled", "live"])
        self.assertEqual((rows[1]["home_score"], rows[1]["period"], rows[1]["clock"]), (50, 2, "4:12"))

    def test_standings_rank_from_seed_and_zero_seed_is_null(self):
        self.pull()
        det = self.store.latest("team_records", {"team_id": "nba:team:DET"})
        self.assertEqual((det["wins"], det["losses"], det["conference_rank"]), (60, 22, 1))
        self.assertEqual(det["extra"]["conference"], "East")
        self.assertEqual((det["home_wins"], det["home_losses"]), (31, 9))
        preseason = standings_for(2027)
        for conference in preseason["children"]:
            for entry in conference["standings"]["entries"]:
                for stat in entry["stats"]:
                    if stat["type"] == "playoffseed":
                        stat["value"], stat["displayValue"] = 0.0, "0"
        rows, _ = slate.record_rows(preseason, 2027, NOW.isoformat())
        self.assertTrue(all(r["conference_rank"] is None for r in rows))

    def test_wrong_season_standings_rejected(self):
        run, _ = self.pull(fetch=fake_fetch(standings=standings_for(2026)))
        self.assertTrue(any("wrong season" in e for e in run.errors))
        self.assertEqual(self.store.select("team_records"), [])
        self.assertEqual(run.status, "partial")

    def test_fetch_failure_is_reported_not_silent(self):
        run, games = self.pull(fetch=fake_fetch(fail=("scoreboard",)))
        self.assertEqual(games, [])
        self.assertTrue(any("scoreboard unavailable" in e for e in run.errors))
        self.assertEqual(run.counts["records_new"], 30)

    def test_standings_url_is_regular_season(self):
        fetch = fake_fetch()
        self.pull(fetch=fetch)
        self.assertTrue(fetch.calls[1].endswith("standings?season=2027&seasontype=2"))

    def test_describe_shows_eastern_time_and_records(self):
        _, games = self.pull()
        text = slate.describe(self.store, DAY, games)
        self.assertIn("6:30 PM EDT", text)
        self.assertIn("LAC (", text)
        self.assertIn("final  108-112", text)


class SeasonTest(unittest.TestCase):
    def test_espn_year_and_label(self):
        self.assertEqual(slate.espn_season_year("2026-10-20"), 2027)
        self.assertEqual(slate.espn_season_year("2027-04-01"), 2027)
        self.assertEqual(slate.season_label(2027), "2026-27")
        self.assertEqual(slate.season_label(2000), "1999-00")


class EasternTest(unittest.TestCase):
    def test_daylight_and_standard_time(self):
        summer = to_eastern(datetime(2026, 10, 10, 22, 30, tzinfo=timezone.utc))
        self.assertEqual((summer.hour, summer.tzname()), (18, "EDT"))
        winter = to_eastern(datetime(2026, 12, 1, 0, 30, tzinfo=timezone.utc))
        self.assertEqual((winter.day, winter.hour, winter.tzname()), (30, 19, "EST"))

    def test_switch_instants_2026(self):
        # DST 2026: starts Sun 8 March 07:00 UTC, ends Sun 1 November 06:00 UTC.
        self.assertEqual(to_eastern(datetime(2026, 3, 8, 6, 59, tzinfo=timezone.utc)).tzname(), "EST")
        self.assertEqual(to_eastern(datetime(2026, 3, 8, 7, 0, tzinfo=timezone.utc)).tzname(), "EDT")
        self.assertEqual(to_eastern(datetime(2026, 11, 1, 5, 59, tzinfo=timezone.utc)).tzname(), "EDT")
        self.assertEqual(to_eastern(datetime(2026, 11, 1, 6, 0, tzinfo=timezone.utc)).tzname(), "EST")

    def test_today_eastern_late_night_utc(self):
        self.assertEqual(today_eastern(datetime(2026, 10, 11, 2, 0, tzinfo=timezone.utc)), "2026-10-10")

    def test_naive_rejected(self):
        with self.assertRaises(ValueError):
            to_eastern(datetime(2026, 1, 1))


class PullSlateCommandTest(unittest.TestCase):
    def test_bad_date_fails_cleanly(self):
        store = LocalStore()
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = menu.main(["pull-slate", "--date", "10/10/2026"], settings=Settings(), store=store)
            self.assertEqual(code, 1)
            self.assertIn("YYYY-MM-DD", out.getvalue())
            (row,) = store.select("runs")
            self.assertEqual(row["status"], "failed")
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
