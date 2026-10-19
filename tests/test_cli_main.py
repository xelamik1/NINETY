"""Command menu and run log (roadmap P0.4)."""
import contextlib
import io
import unittest
from ninety import __main__ as menu
from ninety.runlog import RunLog
from ninety.settings import Settings
from ninety.store.local import LocalStore


def run(argv, store, settings=None):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = menu.main(argv, settings=settings or Settings(), store=store)
    return code, out.getvalue()


class MenuTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()

    def tearDown(self):
        self.store.close()

    def test_help_lists_commands_and_writes_no_run(self):
        code, text = run(["help"], self.store)
        self.assertEqual(code, 0)
        self.assertIn("store-check", text)
        self.assertEqual(self.store.select("runs"), [])

    def test_store_check_logs_ok_run(self):
        code, text = run(["store-check"], self.store)
        self.assertEqual(code, 0)
        self.assertTrue(text.startswith("OK: local store reachable; 18 leagues"))
        (row,) = self.store.select("runs")
        self.assertEqual((row["command"], row["status"], row["counts"]), ("store-check", "ok", {"leagues": 18}))
        self.assertIsNotNone(row["finished_at"])

    def test_runs_lists_previous_runs(self):
        run(["store-check"], self.store)
        code, text = run(["runs", "--limit", "5"], self.store)
        self.assertEqual(code, 0)
        self.assertIn("store-check", text)
        self.assertIn("ok", text)

    def test_failing_command_is_logged_failed_with_secret_masked(self):
        secret = "sb_secret_" + "z" * 30
        @menu.command("explode", "test-only command")
        def explode(ctx, args):
            raise ValueError("leaked " + secret)
        try:
            code, text = run(["explode"], self.store, Settings(secrets={"SUPABASE_SECRET_KEY": secret}))
        finally:
            menu.COMMANDS.pop("explode")
        self.assertEqual(code, 1)
        self.assertNotIn(secret, text)
        (row,) = self.store.select("runs")
        self.assertEqual(row["status"], "failed")
        self.assertNotIn(secret, " ".join(row["errors"]))


class RunLogTest(unittest.TestCase):
    def test_partial_when_errors_but_no_exception(self):
        store = LocalStore()
        with RunLog(store, "pull", {"league": "NBA"}) as log:
            log.count("games", 2)
            log.count("games")
            log.error("one game summary missing")
            log.add_cost(0.0123)
        row = store.get("runs", {"run_id": log.run_id})
        self.assertEqual((row["status"], row["counts"], row["cost_usd"], row["args"]),
                         ("partial", {"games": 3}, 0.0123, {"league": "NBA"}))
        store.close()

    def test_error_list_is_capped(self):
        store = LocalStore()
        with RunLog(store, "pull") as log:
            for i in range(80):
                log.error("x" * 1000)
        row = store.get("runs", {"run_id": log.run_id})
        self.assertEqual(len(row["errors"]), 51)
        self.assertTrue(all(len(e) <= 300 for e in row["errors"]))
        store.close()


if __name__ == "__main__":
    unittest.main()
