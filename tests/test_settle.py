"""settle / AFTER slot (roadmap B5 = P4.1 + P4.2). Forecast with run-slate, then settle."""
from datetime import timedelta
import unittest
from unittest import mock
from ninety.run import forecast, settle
from ninety.runlog import RunLog
from tests.test_plugins import CUTOFF, UPCOMING, store_with_games
from datetime import datetime

TIP = datetime.fromisoformat(UPCOMING["scheduled_at"])


class SettleTest(unittest.TestCase):
    def setUp(self):
        self.store = store_with_games()
        self.game = dict(UPCOMING)
        with mock.patch.object(forecast.slate, "pull", lambda *a, **k: [dict(self.game)]):
            with RunLog(self.store, "run-slate", {}) as run:
                self.rows, _ = forecast.run_slate(self.store, run, "d", now=CUTOFF)

    def tearDown(self):
        self.store.close()

    def finish(self, home, away, status="final", period=4, now=None):
        observed = (now or TIP + timedelta(hours=3))
        self.game = dict(UPCOMING, id=f"obs-{home}-{away}-{status}", status=status,
                         home_score=home if status == "final" else None, away_score=away if status == "final" else None,
                         period=period, observed_at=observed.isoformat())
        with mock.patch.object(settle.slate, "pull", lambda *a, **k: [dict(self.game)]), \
                mock.patch.object(settle.boxscore, "pull", lambda *a, **k: {"stored": 0, "failed": 0}):
            with RunLog(self.store, "settle", {}) as run:
                games, reviews = settle.settle(self.store, run, "d", now=observed)
        return run, {r["forecast_id"]: r for r in reviews}

    def find(self, market, selection, line=None, role="published"):
        return next(r for r in self.rows if r["market_type"] == market and r["selection"] == selection
                    and r["line"] == line and r["inputs"]["role"] == role)

    def test_moneyline_graded_and_scored(self):
        _, reviews = self.finish(110, 100)
        home = reviews[self.find("moneyline", UPCOMING["home_id"])["forecast_id"]]
        away = reviews[self.find("moneyline", UPCOMING["away_id"])["forecast_id"]]
        self.assertEqual((home["outcome"], away["outcome"]), ("win", "loss"))
        p = self.find("moneyline", UPCOMING["home_id"])["probability"]
        self.assertAlmostEqual(home["log_loss"], -__import__("math").log(p), places=5)
        self.assertAlmostEqual(home["brier"], (p - 1) ** 2, places=5)
        shadow = reviews[self.find("moneyline", UPCOMING["home_id"], role="shadow")["forecast_id"]]
        self.assertEqual(shadow["metrics"]["role"], "shadow")      # challengers graded too

    def test_totals_include_overtime_and_push(self):
        line = sorted({r["line"] for r in self.rows if r["market_type"] == "total"})[2]
        _, reviews = self.finish(120, 115, period=5)              # an OT game: total = 235
        over = reviews[self.find("total", "over", line)["forecast_id"]]
        self.assertEqual(over["outcome"], "win" if 235 > line else "loss")
        whole = {"forecast_id": "x", "market_type": "total", "selection": "over", "line": 235.0,
                 "probability": 0.4, "push_probability": 0.03}
        result = {"status": "final", "home_score": 120, "away_score": 115}
        self.assertEqual(settle.grade(whole, result, UPCOMING), ("push", 0.03))

    def test_spread_grading(self):
        f = {"market_type": "spread", "selection": UPCOMING["home_id"], "line": -4.5, "probability": 0.5,
             "push_probability": 0.0}
        self.assertEqual(settle.grade(f, {"status": "final", "home_score": 105, "away_score": 100}, UPCOMING)[0], "win")
        self.assertEqual(settle.grade(f, {"status": "final", "home_score": 103, "away_score": 100}, UPCOMING)[0], "loss")
        f["line"] = -5.0
        self.assertEqual(settle.grade(f, {"status": "final", "home_score": 105, "away_score": 100}, UPCOMING)[0], "push")
        away = {**f, "selection": UPCOMING["away_id"], "line": 4.5}
        self.assertEqual(settle.grade(away, {"status": "final", "home_score": 104, "away_score": 100}, UPCOMING)[0], "win")

    def test_unfinished_game_writes_nothing(self):
        run, reviews = self.finish(None, None, status="scheduled")
        self.assertEqual(reviews, {})
        self.assertEqual(run.counts["games_unresolved"], 1)
        self.assertEqual(self.store.select("results"), [])

    def test_postponed_is_void_settlement_not_scored(self):
        _, reviews = self.finish(None, None, status="postponed")
        r = next(iter(reviews.values()))
        self.assertEqual((r["outcome"], r["log_loss"], r["error_class"]), ("void", None, "settlement"))

    def test_idempotent_and_correction_adds_revision(self):
        self.finish(110, 100)
        run, _ = self.finish(110, 100, now=TIP + timedelta(hours=5))
        self.assertEqual(run.counts["reviews_new"], 0)
        n_reviews = len(self.store.select("reviews", limit=1000))
        run, reviews = self.finish(110, 112, now=TIP + timedelta(days=1))      # official correction
        self.assertEqual(len(self.store.select("results")), 2)
        self.assertEqual(len(self.store.select("reviews", limit=1000)), 2 * n_reviews)   # old grades kept
        self.assertEqual({r["error_class"] for r in reviews.values()}, {"settlement"})

    def test_error_class_rules(self):
        base = {"missing": [], "inputs": {"availability": {}}, "market_type": "total"}
        r = {"status": "final"}
        self.assertEqual(settle.classify(base, r, "void", None, None, {}, False), "settlement")
        self.assertEqual(settle.classify({**base, "missing": ["home: starters unknown"]}, r, "loss", 0.4, 0.5, {}, False),
                         "data")
        seen = {"inputs": {"availability": {"t": {"starters": ["a", "b"]}}}, "missing": []}
        self.assertEqual(settle.classify(seen, r, "loss", 0.4, 0.5, {"t": ["a", "c"]}, False), "late_info")
        self.assertEqual(settle.classify(base, r, "loss", 0.4, 2.5, {}, False), "rate_model")
        self.assertEqual(settle.classify(base, r, "win", 0.6, -2.4, {}, False), "rate_model")    # wins too
        self.assertEqual(settle.classify(base, r, "loss", 0.4, 0.8, {}, False), "variance")
        self.assertEqual(settle.classify(base, r, "loss", 0.05, None, {}, False), "rate_model")

    def test_forecast_rows_never_touched(self):
        before = {r["forecast_id"]: r for r in self.store.select("forecasts", limit=1000)}
        self.finish(99, 101)
        after = {r["forecast_id"]: r for r in self.store.select("forecasts", limit=1000)}
        self.assertEqual(before, after)

    def test_summary_by_role(self):
        _, reviews = self.finish(110, 100)
        s = settle.summary(list(reviews.values()))
        self.assertIn("published", s)
        self.assertIn("shadow", s)
        self.assertGreater(s["published"]["n"], 0)


    def test_five_lines_are_not_a_full_box(self):
        # AUDIT-3 F13: a partial feed with 5 teammates used to void the missing player's prop
        line = lambda pid: {"player_id": pid, "team_id": "H", "did_not_play": False, "minutes_seconds": 600, "stats": {}}
        f = {"market_type": "player_points", "player_id": "p9", "inputs": {"team_id": "H"}}
        self.assertEqual(settle.prop_value({f"p{i}": line(f"p{i}") for i in range(5)}, f), "unresolved")

    def test_changed_grade_is_appended_never_rewritten(self):
        # AUDIT-3 F5: a stat correction across the line (20 -> 21 vs 20.5) kept the same review id = old grade
        old = {"review_id": "review:a", "forecast_id": "fc1", "outcome": "loss", "probability_of_outcome": 0.4, "metrics": {}}
        same = dict(old)
        changed = dict(old, outcome="win", probability_of_outcome=0.6)
        self.assertEqual(settle.new_reviews([same], {"review:a": old}), [])
        fresh = settle.new_reviews([changed], {"review:a": old})
        self.assertEqual(len(fresh), 1)
        self.assertNotEqual(fresh[0]["review_id"], "review:a")
        self.assertEqual(fresh[0]["metrics"]["corrects"], "review:a")
        current = settle.current_reviews([dict(old, created_at="2026-11-01T10:00:00+00:00"),
                                          dict(fresh[0], created_at="2026-11-02T10:00:00+00:00")])
        self.assertEqual([r["outcome"] for r in current], ["win"])


if __name__ == "__main__":
    unittest.main()


class ConcurrentResultTest(unittest.TestCase):
    def test_result_stored_by_another_run_is_fine(self):
        from ninety.run import settle
        from ninety.runlog import RunLog
        from ninety.sports.nba import teams
        from ninety.store.local import LocalStore
        store = LocalStore()
        try:
            store.upsert("teams", teams.store_rows())
            game = {"game_id": "espn:nba:game:1", "league_id": "NBA", "status": "final", "home_score": 100,
                    "away_score": 90, "source": "test", "period": 4}
            first = settle.result_row(game, "2026-10-21T10:00:00+00:00")
            second = settle.result_row(game, "2026-10-21T10:00:05+00:00")     # same result, other run's clock
            with RunLog(store, "settle", {}) as run:
                settle._insert_result(store, run, first)
                settle._insert_result(store, run, second)
            self.assertEqual(run.counts["results_stored_by_other_run"], 1)
            self.assertEqual(len(store.select("results")), 1)
        finally:
            store.close()


class ModelClassBehindDataTest(unittest.TestCase):
    def test_data_review_also_records_model_class(self):
        from ninety.run import settle
        game = {"game_id": "g", "home_id": "nba:team:NYK", "away_id": "nba:team:PHI"}
        result = {"id": "result:g:x", "status": "final", "home_score": 100, "away_score": 106}
        f = {"forecast_id": "fc:1", "market_type": "moneyline", "selection": "nba:team:NYK", "line": None,
             "probability": 0.627, "push_probability": None, "horizon": "pregame_t15",
             "missing": ["home: starters unknown"], "inputs": {"role": "published", "availability": {}},
             "distribution": {"home_mean": 116.0, "away_mean": 112.0, "total_sd": 18.5, "margin_sd": 14.3}}
        row = settle.review_row(f, result, game, {}, False)
        self.assertEqual(row["error_class"], "data")
        self.assertEqual(row["metrics"]["class_if_inputs_complete"], "variance")     # z = (-6 - 4) / 14.3 = -0.7


class BlendRowGradingTest(unittest.TestCase):
    def test_blend_shadow_row_grades_without_distribution(self):
        from ninety.run import settle
        game = {"game_id": "g", "home_id": "nba:team:PHI", "away_id": "nba:team:CLE"}
        result = {"id": "result:g:x", "status": "final", "home_score": 110, "away_score": 100}
        f = {"forecast_id": "fc:b", "market_type": "moneyline", "selection": "nba:team:PHI", "line": None, "probability": 0.55,
             "push_probability": None, "horizon": "pregame_early", "missing": [], "inputs": {"role": "shadow_blend"},
             "distribution": {"model_p_home": 0.51, "market_p_home": 0.585, "weight_model": 0.5}}
        row = settle.review_row(f, result, game, {}, False)
        self.assertEqual((row["outcome"], row["metrics"]["z"]), ("win", None))


class GradingEdgesTest(unittest.TestCase):
    """Audit 2026-10-28: corners landing on a whole-number line; players missing from a complete box score."""
    GAME = {"home_id": "H", "away_id": "A"}

    def test_corners_on_the_line_is_a_push(self):
        f = {"market_type": "corners_total", "selection": "over", "line": 10.0, "probability": 0.5,
             "push_probability": 0.1}
        result = {"status": "final", "home_score": 1, "away_score": 0, "details": {"corners_total": 10}}
        self.assertEqual(settle.grade(f, result, self.GAME), ("push", 0.1))
        self.assertEqual(settle.grade(dict(f, line=9.5), result, self.GAME), ("win", 0.5))

    def test_player_missing_from_full_box_score_is_void(self):
        line = lambda pid, team: {"player_id": pid, "team_id": team, "did_not_play": False,
                                  "minutes_seconds": 1200, "stats": {"pts": 10}}
        f = {"market_type": "player_points", "player_id": "p99", "inputs": {"team_id": "H"}}
        partial = {f"p{i}": line(f"p{i}", "H") for i in range(3)}
        full = {f"p{i}": line(f"p{i}", "H") for i in range(settle.FULL_BOX)}
        self.assertEqual(settle.prop_value(partial, f), "unresolved")     # box score not in yet: wait
        self.assertEqual(settle.prop_value(full, f), "dnp")               # inactive: the prop voids
        self.assertEqual(settle.prop_value({**full, "p99": line("p99", "H")}, f), 10)
        self.assertEqual(settle.prop_value(full, {**f, "inputs": {}}), "unresolved")   # team unknown: never guess
