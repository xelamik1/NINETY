"""Resumable NBA backfill (roadmap P1.4). Slate/box score parsing is tested elsewhere;
here they are replaced with stand-ins so budget, resume and retry rules are tested alone."""
import json
import tempfile
import unittest
from unittest import mock
from ninety.runlog import RunLog
from ninety.sports.nba import backfill
from ninety.store.local import LocalStore

CALENDAR = {"leagues": [{"calendar": ["2024-10-04T07:00Z", "2024-10-22T07:00Z", "2024-10-23T07:00Z",
                                      "2024-10-24T07:00Z", "2025-04-13T07:00Z", "2025-04-19T07:00Z"]}]}
REGULAR = ["2024-10-22", "2024-10-23", "2024-10-24", "2025-04-13"]


class FakeEspn:
    """Each day has 2 games. `status` / `fail_box` let a test make a day unfinished or broken."""

    def __init__(self, status=None, fail_box=(), fail_calendar=False, all_star=()):
        self.status, self.fail_box, self.fail_calendar = status or {}, set(fail_box), fail_calendar
        self.all_star = set(all_star)
        self.calls = []

    def fetch(self, url):
        self.calls.append(url)
        if self.fail_calendar:
            return {"status": "unavailable", "error_code": "network_failure", "body": None}
        return {"status": "ok", "error_code": None, "body": CALENDAR}

    def slate_pull(self, store, run, day, fetch, now=None, standings=True, load_teams=True):
        assert standings is False and load_teams is False
        fetch("scoreboard " + day)
        if day in self.all_star:
            run.count("games_unmatched", 1)      # e.g. Team Kenny @ Team Chuck
            return []
        return [{"game_id": f"g-{day}-{i}", "status": self.status.get(day, "final")} for i in range(2)]

    def box_pull(self, store, run, games, fetch, now=None, cache=None):
        failed = 0
        for g in games:
            if g["status"] == "final":
                fetch("summary " + g["game_id"])
                failed += g["game_id"] in self.fail_box
        return {"stored": sum(g["status"] == "final" for g in games) - failed, "failed": failed}


class BackfillTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.root = tempfile.mkdtemp()
        self.sleeps = []

    def tearDown(self):
        self.store.close()

    def run_season(self, espn, max_requests=300, delay=1.0):
        with mock.patch.object(backfill.slate, "pull", espn.slate_pull), \
                mock.patch.object(backfill.boxscore, "pull", espn.box_pull), \
                mock.patch.object(backfill, "DAY_RESERVE", 3):
            with RunLog(self.store, "backfill", {}) as run:
                result = backfill.run_season(self.store, run, "2024-25", root=self.root, max_requests=max_requests,
                                             delay=delay, fetch=espn.fetch, sleep=self.sleeps.append)
        return run, result

    def progress(self):
        return json.loads(backfill.progress_path(self.root, "local", "2024-25").read_text(encoding="utf-8"))

    def test_calendar_filtered_to_regular_season(self):
        _, result = self.run_season(FakeEspn())
        self.assertEqual(self.progress()["calendar"], REGULAR)
        self.assertEqual((result["days_total"], result["days_done"], result["games"]), (4, 4, 8))
        self.assertTrue(result["complete"])

    def test_budget_stops_and_resume_continues(self):
        espn = FakeEspn()
        # 1 calendar + 3 per day; reserve 3 -> budget 8 fits calendar + 2 days.
        _, first = self.run_season(espn, max_requests=8)
        self.assertEqual(first["days_done"], 2)
        self.assertFalse(first["complete"])
        second_espn = FakeEspn()
        _, second = self.run_season(second_espn, max_requests=300)
        self.assertEqual(second["days_done"], 4)
        self.assertNotIn("scoreboard 2024-10-22", second_espn.calls)       # done days are skipped
        self.assertEqual(second_espn.calls[0], "scoreboard 2024-10-24")      # calendar not refetched

    def test_unfinished_day_not_marked_done(self):
        run, result = self.run_season(FakeEspn(status={"2024-10-23": "scheduled"}))
        self.assertNotIn("2024-10-23", self.progress()["done"])
        self.assertEqual(run.counts["days_retry_later"], 1)
        self.assertFalse(result["complete"])
        _, result = self.run_season(FakeEspn())
        self.assertTrue(result["complete"])

    def test_failed_box_score_day_retried(self):
        self.run_season(FakeEspn(fail_box={"g-2024-10-24-1"}))
        self.assertNotIn("2024-10-24", self.progress()["done"])

    def test_postponed_games_do_not_block(self):
        _, result = self.run_season(FakeEspn(status={"2024-10-22": "postponed"}))
        self.assertTrue(result["complete"])
        self.assertEqual(self.progress()["done"]["2024-10-22"]["boxscores"], 0)

    def test_all_star_day_is_done_not_retried_forever(self):
        _, result = self.run_season(FakeEspn(all_star={"2024-10-23"}))
        self.assertTrue(result["complete"])
        self.assertEqual(self.progress()["done"]["2024-10-23"], {"games": 0, "boxscores": 0})

    def test_calendar_failure_reported(self):
        run, result = self.run_season(FakeEspn(fail_calendar=True))
        self.assertTrue(any("calendar unavailable" in e for e in run.errors))
        self.assertEqual(result["days_total"], 0)

    def test_polite_delay_between_requests(self):
        self.run_season(FakeEspn(), delay=1.5)
        self.assertTrue(self.sleeps and set(self.sleeps) == {1.5})
        self.assertEqual(len(self.sleeps), 1 + 3 * 4 - 1)   # every request but the first

    def test_unknown_season(self):
        with RunLog(self.store, "backfill", {}) as run, self.assertRaises(ValueError):
            backfill.run_season(self.store, run, "1999-00", root=self.root)

    def test_progress_kept_per_store_backend(self):
        self.assertNotEqual(backfill.progress_path("runtime", "local", "2024-25"),
                            backfill.progress_path("runtime", "supabase", "2024-25"))


class BudgetTest(unittest.TestCase):
    def test_refuses_past_limit(self):
        budget = backfill.Budget(lambda url: {"status": "ok"}, 2, 0, sleep=lambda s: None)
        self.assertEqual([budget("a")["status"], budget("b")["status"], budget("c")["status"]],
                         ["ok", "ok", "budget_exhausted"])
        self.assertEqual(budget.left, 0)


if __name__ == "__main__":
    unittest.main()
