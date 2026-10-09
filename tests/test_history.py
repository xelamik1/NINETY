import copy
from datetime import date, timedelta
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import unittest

from ninety.collection import collect
from ninety.contracts import digest
from ninety.history import backfill, build_dataset
from ninety.benchmark import benchmark, fit_logistic, fit_ridge, predict, total_mass, crps, winner_metrics
from ninety.cli import dispatch
from ninety.ledger import Ledger
from ninety.settings import Settings


def source(day, special=None):
    n = (date.fromisoformat(day)-date(2025, 5, 1)).days
    games = []
    # Four recurring teams, two games/day, with both outcomes and score variation.
    for matchup, (h, a) in enumerate(((1, 2), (3, 4)) if n % 2 else ((1, 3), (2, 4))):
        game = {"gamePk": 10000+n*2+matchup, "gameNumber": 1, "gameType": "R", "season": "2025",
                "gameDate": day+"T18:00:00Z", "status": {"abstractGameState": "Final"},
                "teams": {"home": {"team": {"id": h, "name": "Team "+str(h)}, "score": 2+(n+h)%5},
                          "away": {"team": {"id": a, "name": "Team "+str(a)}, "score": 2+(n+a*2)%5}}}
        if game["teams"]["home"]["score"] == game["teams"]["away"]["score"]:
            game["teams"]["home"]["score"] += 1
        if special:
            special(game, matchup)
        games.append(game)
    return {"totalGames": 2, "dates": [{"games": games}]}


class HistoricalContracts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Ledger(Path(self.temp.name)/"research.sqlite3")
        self.calls = []

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def transport(self, url, timeout):
        day = parse_qs(urlparse(url).query)["date"][0]
        self.calls.append(day)
        return {"status": "ok", "error_code": None, "body": source(day)}

    def history(self, end="2025-07-24"):
        return backfill(self.store, {"league": "MLB", "start": "2025-05-01", "end": end},
                        Settings(network_enabled=True), self.transport, lambda: "2026-10-08T12:00:00Z")

    def dataset(self):
        return build_dataset(self.store, {"history_id": self.history()["history_id"]})

    def test_resumes_and_does_not_redownload_saved_final_dates(self):
        first = self.history("2025-08-10")
        self.assertEqual(first["requests_attempted"], 90)
        self.assertEqual(first["status"], "incomplete")
        second = self.history("2025-08-10")
        self.assertEqual(second["requests_attempted"], 12)
        self.assertEqual(second["status"], "complete")
        self.assertEqual(len(self.calls), 102)

    def test_disabled_and_throttled_batches_stop_after_one(self):
        for status in ("disabled", "rate_limited"):
            result = backfill(self.store, {"league": "MLB", "start": "2025-05-01", "end": "2025-05-05"},
                              Settings(network_enabled=status != "disabled"),
                              lambda *a, **k: {"status": status, "error_code": status, "body": None},
                              lambda: "2026-10-08T12:00:00Z")
            self.assertEqual(result["requests_attempted"], 1)
            self.assertEqual(result["status"], "incomplete")
            with self.assertRaisesRegex(ValueError, "complete date coverage"):
                build_dataset(self.store, {"history_id": result["history_id"]})

    def test_no_self_same_day_or_recent_game_features(self):
        summary = self.dataset()
        dataset = self.store.get(summary["dataset_id"])
        for row in dataset["rows"]:
            own_day = date.fromisoformat(row["scheduled_at"][:10])
            for previous in row["feature_lineage"]:
                self.assertNotEqual(row["event_id"], previous["event_id"])
                self.assertLess(date.fromisoformat(previous["scheduled_at"][:10]), own_day-timedelta(days=2))
        self.assertEqual(len(dataset["rows"])+len(dataset["rejected"]), len(dataset["universe"]))
        self.assertFalse(dataset["production_eligible"])
        self.assertEqual(dataset["cohort"], "retrospective_exploratory")

    def test_same_day_doubleheader_is_not_extra_prior_information(self):
        h = self.history()
        dataset = self.store.get(build_dataset(self.store, {"history_id": h["history_id"]})["dataset_id"])
        day = "2025-06-10"
        def doubleheader(game, matchup):
            if matchup == 1:
                game["teams"]["home"]["team"] = {"id": 1, "name": "Team 1"}
                game["teams"]["away"]["team"] = {"id": 3, "name": "Team 3"}
                game["gameNumber"] = 2
                game["gameDate"] = day+"T23:00:00Z"
        # Fresh manifest pins a changed schedule; no old dataset is overwritten.
        collect(self.store, {"league": "MLB", "date": day}, Settings(network_enabled=True),
                lambda *a, **k: {"status": "ok", "error_code": None, "body": source(day, doubleheader)}, lambda: "2026-10-09T12:00:00Z")
        updated = backfill(self.store, {"league": "MLB", "start": "2025-05-01", "end": "2025-07-24"},
                           Settings(network_enabled=True), self.transport, lambda: "2026-10-10T12:00:00Z")
        ds = self.store.get(build_dataset(self.store, {"history_id": updated["history_id"]})["dataset_id"])
        double = [r for r in ds["rows"] if r["scheduled_at"].startswith(day)]
        self.assertEqual(len(double), 2)
        self.assertEqual(double[0]["features"], double[1]["features"])
        self.assertEqual(double[0]["prior_team_counts"], double[1]["prior_team_counts"])
        self.assertEqual(self.store.get(build_dataset(self.store, {"history_id": h["history_id"]})["dataset_id"])["rows"], dataset["rows"])

    def test_known_resumed_and_neutral_games_are_not_training_rows(self):
        def altered(game, matchup):
            if matchup == 0:
                game["resumedFrom"] = "2025-04-01"
            else:
                game["neutralSite"] = True
        h = self.history()
        original = self.store.get(h["entries"][0]["collection_id"])
        # Replace first pinned snapshot with a separately saved revision.
        changed = copy.deepcopy(original)
        changed["body"] = source("2025-05-01", altered)
        from ninety.collection import save
        saved = save(self.store, changed)
        new = {k: v for k, v in h.items() if k != "history_id"}
        new["entries"][0]["collection_id"] = saved["collection_id"]
        new_id = "history:"+digest(new)
        self.store.put(new_id, "history_manifest", new)
        ds = self.store.get(build_dataset(self.store, {"history_id": new_id})["dataset_id"])
        reasons = {r["reason"] for r in ds["rejected"]}
        self.assertIn("resumed_or_rescheduled_game", reasons)
        self.assertIn("neutral_site", reasons)

    def test_later_stat_correction_does_not_rewrite_dataset(self):
        ds = self.dataset()
        frozen = self.store.get(ds["dataset_id"])
        corrected = source("2025-06-10")
        corrected["dates"][0]["games"][0]["teams"]["home"]["score"] = 20
        collect(self.store, {"league": "MLB", "date": "2025-06-10"}, Settings(network_enabled=True),
                lambda *a, **k: {"status": "ok", "error_code": None, "body": corrected}, lambda: "2026-10-09T12:00:00Z")
        self.assertEqual(self.store.get(ds["dataset_id"]), frozen)

    def test_ranges_and_minimums_reject_unbounded_or_future_requests(self):
        for change in ({"max_requests": 91}, {"end": "2026-10-08"}, {"start": "2024-01-01"}):
            with self.assertRaises(ValueError):
                backfill(self.store, {"league": "MLB", "start": "2025-05-01", "end": "2025-05-10", **change},
                         Settings(), clock=lambda: "2026-10-08T12:00:00Z")

    def test_fits_freezes_reviews_and_reuses_identical_experiment(self):
        ds = self.dataset()
        request = {"experiment_id": "fixture-benchmark", "dataset_id": ds["dataset_id"],
                   "train_end": "2025-06-05", "tune_end": "2025-06-21", "calibration_end": "2025-07-07"}
        first = benchmark(self.store, request)
        report = first["report"]
        self.assertFalse(report["production_eligible"])
        self.assertIsNone(report["roi"])
        self.assertEqual(report["recommended_bets"], [])
        self.assertEqual(len(report["review_ids"]), report["counts"]["test"])
        for review_id in report["review_ids"]:
            self.assertEqual(self.store.get(review_id)["supported_causes"], [])
        second = benchmark(self.store, request)
        self.assertTrue(second["cached"])
        self.assertEqual(first["report"], second["report"])
        with self.assertRaisesRegex(ValueError, "holdout already consumed"):
            benchmark(self.store, {**request, "experiment_id": "test-set-fishing"})
        artifact = self.store.get(report["artifact_id"])
        sets = [set(artifact[k]) for k in ("train_ids", "tune_ids", "calibration_ids")]+[set(report["prediction_ids"])]
        self.assertFalse(sets[0].intersection(sets[1]))
        self.assertFalse(sets[1].intersection(sets[2]))
        self.assertEqual(dispatch(self.store, "research-record", {"record_id": first["report_id"]}), report)

    def test_test_labels_cannot_change_fitted_parameters(self):
        ds = self.dataset()
        request = {"experiment_id": "fixture-before", "dataset_id": ds["dataset_id"],
                   "train_end": "2025-06-05", "tune_end": "2025-06-21", "calibration_end": "2025-07-07"}
        first = benchmark(self.store, request)["report"]
        artifact = self.store.get(first["artifact_id"])
        changed = copy.deepcopy(self.store.get(ds["dataset_id"]))
        for row in changed["rows"]:
            if row["scheduled_at"][:10] >= request["calibration_end"]:
                row["label"]["home_win"] = 1-row["label"]["home_win"]
                row["label"]["home_score"] += 50
        changed["row_hash"] = digest(changed["rows"])
        # Separate fixture DB deliberately simulates a blinded label perturbation,
        # not a second experiment against a consumed real holdout.
        with tempfile.TemporaryDirectory() as directory:
            other = Ledger(Path(directory)/"other.sqlite3")
            try:
                for record in self.store.db.execute("SELECT id,kind,payload FROM records WHERE kind IN ('collection','history_manifest')").fetchall():
                    import json
                    other.put(record["id"], record["kind"], json.loads(record["payload"]))
                other.put("dataset:perturbed", "research_dataset", changed)
                result = benchmark(other, {**request, "dataset_id": "dataset:perturbed"})["report"]
                after = other.get(result["artifact_id"])
                for key in ("models", "calibrator", "selection", "total_residuals", "baseline_home_rate"):
                    self.assertEqual(artifact[key], after[key])
            finally:
                other.close()


class NumericalBaselines(unittest.TestCase):
    def test_ridge_matches_analytic_solution(self):
        model = fit_ridge([[0.0], [1.0]], [0.0, 2.0], 2.0)
        self.assertAlmostEqual(model["coefficients"][0], 1)
        self.assertAlmostEqual(model["coefficients"][1], .5)
        self.assertAlmostEqual(predict(model, [0.0]), .5)

    def test_logistic_intercept_and_single_class_rejection(self):
        model = fit_logistic([[0]]*4, [0, 1, 1, 1], 1)
        self.assertAlmostEqual(predict(model, [0]), .75)
        with self.assertRaises(ValueError):
            fit_logistic([[0]]*4, [1]*4, 1)

    def test_crps_known_result_and_monotone_total_mass(self):
        self.assertAlmostEqual(crps([(0, .5), (2, .5)], 1), .5)
        mass = total_mass(8.5, [-4, -1, 0, 2, 5])
        self.assertAlmostEqual(sum(p for value, p in mass), 1)
        over = [sum(p for v, p in mass if v > line) for line in range(20)]
        self.assertEqual(over, sorted(over, reverse=True))
        for line in range(20):
            self.assertAlmostEqual(sum(p for v, p in mass if v > line)+sum(p for v, p in mass if v < line)+sum(p for v, p in mass if v == line), 1)

    def test_scaler_is_saved_for_identical_replay(self):
        model = fit_logistic([[0], [1], [2], [3]], [0, 0, 1, 1], 1)
        self.assertEqual(model["scaler"]["means"], [1.5])
        self.assertLess(predict(model, [0]), predict(model, [3]))

    def test_extreme_extrapolation_stays_finite_without_confidence_haircut(self):
        model = fit_logistic([[0], [1], [2], [3]], [0, 0, 1, 1], 1)
        for value in (-1000000, 1000000):
            p = predict(model, [value])
            self.assertGreater(p, 0)
            self.assertLess(p, 1)

    def test_reliability_includes_below_half_and_exact_one(self):
        result = winner_metrics([.1, .43, 1], [0, 1, 1])
        self.assertEqual(sum(b["n"] for b in result["reliability_bins"]), 3)


if __name__ == "__main__":
    unittest.main()
