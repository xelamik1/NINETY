"""Soccer backfill (roadmap P10.4). Slate parsing is tested elsewhere; here it's a stand-in."""
import json
import tempfile
import unittest
from unittest import mock
from ninety.runlog import RunLog
from ninety.sports.soccer import backfill
from ninety.store.local import LocalStore

DAY_CAL = {"leagues": [{"calendar": ["2024-08-16T07:00Z", "2024-08-17T07:00Z", "2024-08-24T07:00Z"]}]}
STAGE_CAL = {"leagues": [{"calendar": [{"label": "UCL", "entries": [
    {"label": "League Phase", "startDate": "2025-09-16T07:00Z", "endDate": "2025-09-18T07:59Z"},
    {"label": "Final", "startDate": "2026-05-30T07:00Z", "endDate": "2026-05-30T23:00Z"}]}]}]}


class CalendarTest(unittest.TestCase):
    def test_both_shapes(self):
        self.assertEqual(backfill.calendar_days(DAY_CAL), ["2024-08-16", "2024-08-17", "2024-08-24"])
        self.assertEqual(backfill.calendar_days(STAGE_CAL), ["2025-09-16", "2025-09-17", "2025-09-18", "2026-05-30"])
        with self.assertRaises(ValueError):
            backfill.calendar_days({"leagues": [{}]})


class RunSeasonTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.root = tempfile.mkdtemp()

    def tearDown(self):
        self.store.close()

    def run_backfill(self, days, max_requests=100, now=None):
        """days: {date: 'final' | 'scheduled' | 'empty' | 'fail'}"""
        calls = []

        def fetch(url):
            calls.append(url)
            return {"status": "ok", "error_code": None, "body": DAY_CAL}

        def fake_pull(store, run, competition, day, fetch=None, now=None, standings=True, outcome=None):
            fetch("scoreboard " + day)
            kind = days.get(day, "final")
            outcome["scoreboard_ok"] = kind != "fail"
            if kind == "partial":                                    # one event unreadable, none accepted (F24)
                outcome["skipped"] = 1
                return []
            if kind in ("empty", "fail"):
                return []
            return [{"game_id": f"g-{day}", "status": kind}]
        with mock.patch.object(backfill.slate, "pull", fake_pull):
            with RunLog(self.store, "backfill", {}) as run:
                result = backfill.run_season(self.store, run, "EPL", "2024-25", root=self.root,
                                             max_requests=max_requests, delay=0, fetch=fetch, sleep=lambda s: None,
                                             now=now)
        self.run_errors = run.errors
        return run, result, calls

    def progress(self):
        path = backfill.progress_path(self.root, "local", "x").with_name("EPL-2024-25.json")
        return json.loads(path.read_text(encoding="utf-8"))

    def test_season_in_progress_skips_today_and_later(self):
        from datetime import datetime, timezone
        _, result, calls = self.run_backfill({}, now=datetime(2024, 8, 17, 12, tzinfo=timezone.utc))
        self.assertEqual([c for c in calls if c.startswith("scoreboard")], ["scoreboard 2024-08-16"])
        self.assertEqual(result["days_done"], 1)
        self.assertFalse(result["complete"])
        self.assertIn("2026-27", backfill.SEASONS["EPL"])

    def test_complete_and_resume(self):
        _, result, _ = self.run_backfill({}, max_requests=3)              # calendar + 2 days... reserve 2 stops early
        self.assertFalse(result["complete"])
        _, result, calls = self.run_backfill({})
        self.assertTrue(result["complete"])
        self.assertEqual(result["games"], 3)
        self.assertNotIn("scoreboard 2024-08-16", calls)          # done days skipped on resume

    def test_partially_parsed_day_is_retried_until_old(self):
        from datetime import datetime, timezone
        self.run_backfill({"2024-08-16": "partial"}, now=datetime(2024, 8, 20, tzinfo=timezone.utc))
        self.assertNotIn("2024-08-16", self.progress()["done"])         # AUDIT-3 F24: not closed as complete
        self.run_backfill({"2024-08-16": "partial"}, now=datetime(2024, 9, 30, tzinfo=timezone.utc))
        self.assertEqual(self.progress()["done"]["2024-08-16"]["skipped_events"], 1)
        self.assertTrue(any("unreadable or unmatched" in e for e in self.run_errors))

    def test_empty_day_done_failed_and_unfinished_retried(self):
        run, result, _ = self.run_backfill({"2024-08-16": "empty", "2024-08-17": "fail", "2024-08-24": "scheduled"})
        done = self.progress()["done"]
        self.assertIn("2024-08-16", done)
        self.assertNotIn("2024-08-17", done)
        self.assertNotIn("2024-08-24", done)
        self.assertEqual(run.counts["days_retry_later"], 2)

    def test_old_stuck_game_closes_day_but_recent_one_retries(self):
        _, _, _ = self.run_backfill({"2024-08-16": "delayed"})                 # 2024 day: long ago
        done = self.progress()["done"]["2024-08-16"]
        self.assertEqual(done["unresolved_games"], ["g-2024-08-16"])
        self.assertTrue(any("left unresolved" in e for e in self.run_errors))

    def test_unknown_season(self):
        with RunLog(self.store, "backfill", {}) as run, self.assertRaises(ValueError):
            backfill.run_season(self.store, run, "EPL", "1999-00", root=self.root)
        with RunLog(self.store, "backfill", {}) as run, self.assertRaises(ValueError):
            backfill.run_season(self.store, run, "MLS", "2024-25", root=self.root)


if __name__ == "__main__":
    unittest.main()


class HistoryOnlyLeaguesTest(unittest.TestCase):
    def test_data_only_leagues_wired(self):
        from ninety.features.soccer import COMPETITIONS
        from ninety.sports.soccer import clubs, slate
        for comp in clubs.DATA_ONLY:
            self.assertIn(comp, clubs.ESPN_CODES)
            self.assertIn(comp, backfill.SEASONS)
            self.assertIn(comp, COMPETITIONS)                 # used for ratings
            self.assertNotIn(comp, clubs.KALSHI)              # never priced or forecast
        self.assertEqual(slate.season_label("ELITESERIEN", 2026), "2026")
        self.assertEqual(slate.season_label("SERIEA", 2025), "2025-26")
        self.assertEqual(sorted(backfill.SEASONS["ELITESERIEN"]), ["2025", "2026"])
