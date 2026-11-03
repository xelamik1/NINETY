"""Autopilot (roadmap A6). Fake jobs: tests only check WHEN each job runs, and that it's safe."""
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from ninety.run import autopilot
from ninety.runlog import RunLog
from ninety.settings import Settings
from ninety.store.local import LocalStore

# 2026-10-20 is EDT (UTC-4): 13:00 UTC = 9:00 AM ET
def et(hour, minute=0, day=20):
    return datetime(2026, 10, day, hour + 4, minute, tzinfo=timezone.utc)


TIP = et(15)        # 3:00 PM ET
GAMES = [{"game_id": "g1", "status": "scheduled", "scheduled_at": TIP.isoformat()}]


class Recorder:
    def __init__(self, games=GAMES, fail=(), logs=()):
        self.games, self.fail, self.logs, self.calls = games, set(fail), set(logs), []

    def actions(self):
        def make(name):
            def job(store, run, day, now, *extra):
                self.calls.append((name, day))
                if name in self.fail:
                    raise RuntimeError("boom")
                if name in self.logs:
                    run.error(f"{name}: provider down")     # pulls log errors and return normally
                return self.games if name == "todays_games" else None
            return job
        return {name: make(name) for name in ("nba_window", "soccer_window", "lineup_poll", "reforecast",
                                              "settle", "catchup", "todays_games")}

    def jobs(self):
        return [c[0] for c in self.calls if c[0] != "todays_games"]


class AutopilotTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.root = tempfile.mkdtemp()

    def tearDown(self):
        self.store.close()

    def tick(self, now, rec, dry_run=False):
        with RunLog(self.store, "autopilot", {}) as run:
            report = autopilot.tick(self.store, run, Settings(), now=now, root=self.root, actions=rec.actions(),
                                    dry_run=dry_run)
        self.run = run
        return report

    def test_windows_run_once_each(self):
        rec = Recorder(games=[])
        self.tick(et(5), rec)
        self.assertEqual(rec.jobs(), [])                        # before 06:00 and before the first window
        self.tick(et(9, 5), rec)
        self.tick(et(9, 20), rec)
        self.assertEqual(rec.jobs().count("nba_window"), 1)
        self.assertEqual(rec.jobs().count("soccer_window"), 1)
        self.tick(et(12, 1), rec)
        self.assertEqual(rec.jobs().count("nba_window"), 2)

    def test_soccer_window_retries_on_its_own_key(self):
        # AUDIT-3 F23: a failed soccer window was never retried once the NBA window had succeeded
        rec = Recorder(games=[], fail=("soccer_window",))
        self.tick(et(9, 5), rec)
        rec.fail = set()
        self.tick(et(9, 20), rec)
        self.assertEqual((rec.jobs().count("nba_window"), rec.jobs().count("soccer_window")), (1, 2))

    def test_pull_that_logged_errors_retries_then_closes(self):
        # AUDIT-3 F22: a provider failure is logged and returns normally; the window stays open (max 3 tries)
        rec = Recorder(games=[], logs=("nba_window",))
        report = self.tick(et(9, 5), rec)
        self.assertIn(("nba_window", "partial: will retry"), report)
        for minute in (20, 35, 50, 55):
            self.tick(et(9, minute), rec)
        self.assertEqual(rec.jobs().count("nba_window"), autopilot.MAX_TRIES)
        self.assertEqual(rec.jobs().count("soccer_window"), 1)

    def test_settle_and_catchup_once_per_day_for_yesterday(self):
        rec = Recorder(games=[])
        self.tick(et(6, 30), rec)
        self.tick(et(7, 30), rec)
        self.tick(et(8, 0), rec)
        self.assertEqual(rec.jobs().count("settle"), 1)
        self.assertIn(("settle", "2026-10-19"), rec.calls)      # settles YESTERDAY
        self.assertEqual(rec.jobs().count("catchup"), 1)

    def test_game_timeline(self):
        rec = Recorder()
        for minutes_before in (120, 85, 70, 40, 18, 5):
            self.tick(TIP - timedelta(minutes=minutes_before), rec)
        jobs = rec.jobs()
        self.assertEqual(jobs.count("lineup_poll"), 5)          # every tick from T-90 to tip
        self.assertEqual(jobs.count("reforecast"), 2)           # once inside T-75, once inside T-20
        self.tick(TIP + timedelta(minutes=5), rec)
        self.assertEqual(rec.jobs().count("lineup_poll"), 5)    # nothing after tip

    def test_two_games_one_lineup_poll_per_tick(self):
        rec = Recorder(games=GAMES + [{"game_id": "g2", "status": "scheduled", "scheduled_at": TIP.isoformat()}])
        self.tick(TIP - timedelta(minutes=50), rec)
        self.assertEqual(rec.jobs().count("lineup_poll"), 1)
        self.assertEqual(rec.jobs().count("reforecast"), 2)     # one per game (each idempotent)

    def test_failure_isolated_and_retried_next_tick(self):
        rec = Recorder(games=[], fail={"nba_window"})
        report = self.tick(et(9, 5), rec)
        self.assertIn(("nba_window", "failed"), report)
        self.assertIn(("soccer_window", "ok"), report)          # the others still ran
        self.assertTrue(any("nba_window failed" in e for e in self.run.errors))
        rec.fail = set()
        self.tick(et(9, 20), rec)
        self.assertEqual(rec.jobs().count("nba_window"), 2)     # not marked done -> retried

    def test_lock_prevents_overlap_and_goes_stale(self):
        rec = Recorder(games=[])
        lock = autopilot.Path(self.root) / "autopilot" / "local.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(et(9).isoformat(), encoding="utf-8")
        self.assertEqual(self.tick(et(9, 5), rec), [("tick", "skipped: another autopilot run is still going")])
        self.tick(et(9, 45), rec)                               # 45 min later: stale lock ignored
        self.assertIn("nba_window", rec.jobs())
        self.assertFalse(lock.exists())

    def test_two_locks_at_the_same_instant_only_one_holds(self):
        path = autopilot.Path(self.root) / "autopilot" / "race.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        with autopilot.Lock(path, et(9)) as first, autopilot.Lock(path, et(9)) as second:
            self.assertEqual((first.held, second.held), (True, False))
        self.assertFalse(path.exists())

    def test_lock_never_removes_a_replacement_owners_lock(self):
        # AUDIT-3 F25: a run whose lease went stale must not delete the lock a newer run took over
        path = autopilot.Path(self.root) / "autopilot" / "own.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        old = autopilot.Lock(path, et(9))
        old.__enter__()
        newer = autopilot.Lock(path, et(10))                    # 60 min later: old lease is stale, newer takes over
        newer.__enter__()
        self.assertTrue(newer.held)
        old.__exit__(None, None, None)
        self.assertTrue(path.exists())                          # still the newer run's lock
        newer.refresh(et(10, 20))
        self.assertTrue(path.read_text(encoding="utf-8").startswith(et(10, 20).isoformat()))
        newer.__exit__(None, None, None)
        self.assertFalse(path.exists())
        path.write_text("", encoding="utf-8")                   # created, not written yet: not instantly stale
        with autopilot.Lock(path, autopilot.datetime.now(autopilot.timezone.utc)) as third:
            self.assertFalse(third.held)

    def test_dry_run_changes_nothing(self):
        rec = Recorder()
        report = self.tick(TIP - timedelta(minutes=50), rec, dry_run=True)
        self.assertIn(("reforecast", "due"), report)
        self.assertEqual(rec.jobs(), [])
        self.tick(TIP - timedelta(minutes=49), rec)
        self.assertIn("reforecast", rec.jobs())                 # still due after a dry run

    def test_started_games_ignored(self):
        rec = Recorder(games=[{"game_id": "g1", "status": "live", "scheduled_at": TIP.isoformat()}])
        self.tick(TIP - timedelta(minutes=10), rec)
        self.assertNotIn("lineup_poll", rec.jobs())


if __name__ == "__main__":
    unittest.main()
