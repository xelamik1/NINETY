"""Synthetic-only regression cases; never reopen a consumed real holdout."""
from datetime import date
from concurrent.futures import ThreadPoolExecutor
import threading
import tempfile
from pathlib import Path
from unittest.mock import patch
import unittest
from urllib.parse import parse_qs, urlparse

from ninety.benchmark import benchmark
from ninety.collection import collect
from ninety.history import backfill, build_dataset, reusable_historical_snapshot
from ninety.ledger import Ledger
from ninety.settings import Settings


def synthetic_schedule(day, lifecycle="Final"):
    index = (date.fromisoformat(day)-date(2025, 5, 1)).days
    games = []
    for matchup, (home, away) in enumerate(((1, 2), (3, 4)) if index % 2 else ((1, 3), (2, 4))):
        home_score, away_score = 2+(index+home) % 5, 2+(index+2*away) % 5
        if home_score == away_score:
            home_score += 1
        games.append({"gamePk": 10000+index*2+matchup, "gameNumber": 1,
                      "gameType": "R", "season": "2025", "officialDate": day,
                      "gameDate": day+"T18:00:00Z", "status": {"abstractGameState": lifecycle},
                      "teams": {"home": {"team": {"id": home, "name": "Team "+str(home)}, "score": home_score},
                                "away": {"team": {"id": away, "name": "Team "+str(away)}, "score": away_score}}})
    return {"totalGames": len(games), "dates": [{"date": day, "games": games}]}


class HistoryCacheRegressions(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Ledger(Path(self.temp.name)/"synthetic.sqlite3")
        self.calls = []

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def save(self, body, at="2026-10-08T12:00:00Z", day="2025-05-01"):
        return collect(self.store, {"league": "MLB", "date": day}, Settings(network_enabled=True),
                       lambda *a, **k: {"status": "ok", "error_code": None, "body": body}, lambda: at)

    def transport(self, url, timeout):
        day = parse_qs(urlparse(url).query)["date"][0]
        self.calls.append(day)
        return {"status": "ok", "error_code": None, "body": synthetic_schedule(day)}

    def fill(self, end="2025-05-01"):
        return backfill(self.store, {"league": "MLB", "start": "2025-05-01", "end": end},
                        Settings(network_enabled=True), self.transport, lambda: "2026-10-09T12:00:00Z")

    def test_game_day_preview_cannot_block_later_finals(self):
        preview = self.save(synthetic_schedule("2025-05-01", "Preview"), "2025-05-01T10:00:00Z")
        history = self.fill()
        self.assertEqual(history["status"], "complete")
        self.assertEqual(self.calls, ["2025-05-01"])
        self.assertFalse(history["entries"][0]["cached"])
        final = self.store.get(history["entries"][0]["collection_id"])
        self.assertEqual({event["status"] for event in final["events"]}, {"final"})
        self.assertEqual({event["status"] for event in self.store.get(preview["collection_id"])["events"]}, {"scheduled"})

    def test_later_fetch_containing_live_event_is_refreshed(self):
        self.save(synthetic_schedule("2025-05-01", "Live"))
        self.assertFalse(self.fill()["entries"][0]["cached"])
        self.assertEqual(self.calls, ["2025-05-01"])

    def test_empty_fetched_before_or_during_query_date_is_refreshed(self):
        empty = {"totalGames": 0, "dates": []}
        for at in ("2025-04-30T12:00:00Z", "2025-05-01T23:59:00Z"):
            with self.subTest(at=at):
                self.save(empty, at)
                # Inspect this exact snapshot rather than the later finalized
                # acquisition saved by the first iteration.
                record = self.store.get(self.save(empty, at)["collection_id"])
                self.assertFalse(reusable_historical_snapshot(record, "2025-05-01"))
        history = self.fill()
        self.assertFalse(history["entries"][0]["cached"])
        self.assertEqual(self.calls, ["2025-05-01"])

    def test_retrospective_empty_and_finals_are_reused(self):
        for body in ({"totalGames": 0, "dates": []}, synthetic_schedule("2025-05-01")):
            self.save(body)
            history = self.fill()
            self.assertTrue(history["entries"][0]["cached"])
        self.assertEqual(self.calls, [])

    def test_query_day_final_is_rechecked_once_then_reused(self):
        self.save(synthetic_schedule("2025-05-01"), "2025-05-01T23:59:00Z")
        self.assertFalse(self.fill()["entries"][0]["cached"])
        self.assertTrue(self.fill()["entries"][0]["cached"])
        self.assertEqual(self.calls, ["2025-05-01"])

    def test_final_with_impossible_observation_clock_is_not_reusable(self):
        record = self.store.get(self.save(synthetic_schedule("2025-05-01"))["collection_id"])
        record["events"][0]["scheduled_at"] = "2026-10-09T12:00:00Z"
        self.assertFalse(reusable_historical_snapshot(record, "2025-05-01"))
        record["observed_at"] = "2026-10-07T12:00:00Z"
        self.assertFalse(reusable_historical_snapshot(record, "2025-05-01"))

    def test_equal_observation_clock_uses_insertion_not_digest_order(self):
        original = self.save(synthetic_schedule("2025-05-01"))
        # Locate a deterministic later correction whose content hash sorts
        # before the first snapshot. Hash order must not resurrect the first.
        later = None
        for score in range(10, 100):
            body = synthetic_schedule("2025-05-01")
            body["dates"][0]["games"][0]["teams"]["home"]["score"] = score
            saved = self.save(body)
            if saved["collection_id"] < original["collection_id"]:
                later = saved
                break
        self.assertIsNotNone(later)
        history = self.fill()
        self.assertEqual(history["entries"][0]["collection_id"], later["collection_id"])
        self.assertEqual(self.calls, [])

    def request(self, name="synthetic-cache"):
        dataset = build_dataset(self.store, {"history_id": self.fill("2025-07-24")["history_id"]})
        return {"experiment_id": name, "dataset_id": dataset["dataset_id"],
                "train_end": "2025-06-05", "tune_end": "2025-06-21", "calibration_end": "2025-07-07"}

    def test_completed_report_replays_after_code_change_without_refitting(self):
        request = self.request()
        first = benchmark(self.store, request)
        record_count = self.store.db.execute("SELECT count(*) FROM records").fetchone()[0]
        with patch("ninety.benchmark.Path.read_text", side_effect=AssertionError("Current code must not be read for old replay")), \
                patch("ninety.benchmark.fit_logistic", side_effect=AssertionError("Do not refit consumed holdout")):
            cached = benchmark(self.store, request)
        self.assertTrue(cached["cached"])
        self.assertEqual(cached["report"], first["report"])
        self.assertEqual(cached["plan"], first["plan"])
        self.assertEqual(cached["frozen_code_hash"], first["frozen_code_hash"])
        self.assertEqual(cached["frozen_artifact_id"], first["frozen_artifact_id"])
        self.assertEqual(record_count, self.store.db.execute("SELECT count(*) FROM records").fetchone()[0])
        changed = {**request, "calibration_end": "2025-07-08"}
        with self.assertRaisesRegex(ValueError, "different request"):
            benchmark(self.store, changed)

    def test_incomplete_plan_under_changed_code_fails_closed(self):
        request = self.request("synthetic-incomplete")
        with patch("ninety.benchmark.fit_logistic", side_effect=RuntimeError("Simulated interrupted fit")):
            with self.assertRaisesRegex(RuntimeError, "interrupted fit"):
                benchmark(self.store, request)
        frozen = self.store.get("experiment_plan:synthetic-incomplete")
        original_read = Path.read_text
        def changed_read(path, *args, **kwargs):
            text = original_read(path, *args, **kwargs)
            return text+"\n# synthetic changed source\n" if path.name == "benchmark.py" else text
        with patch.object(Path, "read_text", changed_read):
            with self.assertRaisesRegex(ValueError, "unfinished experiment code changed"):
                benchmark(self.store, request)
        self.assertEqual(self.store.get("experiment_plan:synthetic-incomplete"), frozen)
        self.assertEqual(len(self.store.list("experiment_report")), 0)

    def test_concurrent_different_experiments_cannot_reserve_same_holdout(self):
        request = self.request("synthetic-race-a")
        other_request = {**request, "experiment_id": "synthetic-race-b"}
        start = threading.Barrier(2)
        def reserve(candidate):
            ledger = Ledger(Path(self.temp.name)/"synthetic.sqlite3")
            try:
                start.wait(timeout=10)
                try:
                    benchmark(ledger, candidate)
                except (ValueError, RuntimeError) as error:
                    return str(error)
                self.fail("Synthetic fit interruption must prevent a report")
            finally:
                ledger.close()
        with patch("ninety.benchmark.fit_logistic", side_effect=RuntimeError("Synthetic fit interrupted after reservation")):
            with ThreadPoolExecutor(max_workers=2) as workers:
                results = list(workers.map(reserve, (request, other_request)))
        self.assertEqual(sum("after reservation" in result for result in results), 1)
        self.assertEqual(sum("holdout already consumed" in result for result in results), 1)
        self.assertEqual(len(self.store.list("experiment_plan")), 1)
        self.assertEqual(len(self.store.list("experiment_report")), 0)


if __name__ == "__main__":
    unittest.main()
