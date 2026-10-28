"""Local app (roadmap B10 part 1): views + HTTP server, against a local test brain."""
import json
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock
from ninety.run import forecast
from ninety.runlog import RunLog
from ninety.web import data, server
from tests.test_plugins import CUTOFF, UPCOMING
from ninety.eastern import to_eastern
from datetime import datetime

DAY = to_eastern(datetime.fromisoformat(UPCOMING["scheduled_at"])).date().isoformat()


class WebTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import os
        import tempfile
        from ninety.sports.nba import teams
        from ninety.store.local import LocalStore
        from tests.test_plugins import GAMES
        cls.path = os.path.join(tempfile.mkdtemp(), "brain.sqlite3")
        cls.store = LocalStore(cls.path)
        cls.store.upsert("teams", teams.store_rows())
        cls.store.insert("games", GAMES + [UPCOMING])
        with mock.patch.object(forecast.slate, "pull", lambda *a, **k: [dict(UPCOMING)]):
            with RunLog(cls.store, "run-slate", {}) as run:
                forecast.run_slate(cls.store, run, "d", now=CUTOFF, explain=False)
        # like the real local mode: each request opens its own connection
        cls.httpd = server.serve(lambda: LocalStore(cls.path), port=0, report_fn=lambda days: {"days": days})
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.store.close()

    def get(self, path):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as r:
                return r.status, r.headers, r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read().decode("utf-8")

    def test_binds_localhost_only(self):
        self.assertEqual(self.httpd.server_address[0], "127.0.0.1")

    def test_slate_view(self):
        view = data.slate(self.store, "NBA", DAY)
        self.assertEqual(len(view["games"]), 1)
        g = view["games"][0]
        self.assertAlmostEqual(sum(g["model_win"].values()), 1.0, places=4)
        self.assertEqual(g["home"]["name"], "Boston Celtics")

    def test_game_view_props_sorted(self):
        view = data.game(self.store, UPCOMING["game_id"])
        self.assertTrue(view["team_markets"])
        probs = [p["probability"] for p in view["props"]]
        self.assertEqual(probs, sorted(probs, reverse=True))
        self.assertIsNone(data.game(self.store, "espn:nba:game:nope"))

    def test_http_api_and_pages(self):
        status, headers, body = self.get(f"/api/slate?league=NBA&date={DAY}")
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(body)["games"]), 1)
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(self.get("/api/game/espn%3Anba%3Agame%3Anope")[0], 404)
        self.assertEqual(self.get("/api/slate?league=XYZ&date=2026-01-01")[0], 400)
        self.assertEqual(self.get("/api/slate?league=NBA&date=tomorrow")[0], 400)
        self.assertEqual(self.get("/nothing")[0], 404)
        status, headers, page = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("textContent", page)
        self.assertNotIn("innerHTML", page)                     # stored text is never rendered as HTML
        self.assertEqual(self.get("/game/abc")[0], 200)
        # audit 2026-10-28: a bad or huge days value was a 500 / an unbounded report
        self.assertEqual(self.get("/api/report?days=7")[0], 200)
        for bad in ("abc", "0", "100000"):
            self.assertEqual(self.get(f"/api/report?days={bad}")[0], 400)

    def test_no_secrets_in_responses(self):
        for path in (f"/api/slate?league=NBA&date={DAY}", f"/api/game/{UPCOMING['game_id']}", "/"):
            body = self.get(path)[2]
            for word in ("sb_secret_", "SUPABASE_SECRET_KEY", "apikey", "DEEPSEEK"):
                self.assertNotIn(word, body)


if __name__ == "__main__":
    unittest.main()
