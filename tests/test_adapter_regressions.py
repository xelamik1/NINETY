"""Offline adapter failures reproduced without private data or network traffic."""
import io
from pathlib import Path
import tempfile
import unittest

from ninety.collection import collect, slate
from ninety.details import collect_details, game_view, mlb_details
from ninety.ledger import Ledger
from ninety.markets import collect_market, market_view
from ninety.providers import fetch_json, normalize
from ninety.settings import Settings
from test_collection import baseball, basketball, mlb_payload
from test_details import mlb_feed
from test_markets import P, polymarket


class ArchiveJSONBoundary(unittest.TestCase):
    def capture(self, raw):
        class Opener:
            def open(self, *args, **kwargs):
                return io.BytesIO(raw)
        return fetch_json("https://example.invalid", opener=Opener())

    def test_exponent_overflow_in_unused_field_is_rejected(self):
        for raw in (b'{"extra": 1e309}', b'{"extra": -1e309}', b'{"x":[1e999]}'):
            response = self.capture(raw)
            self.assertEqual(response["status"], "schema_invalid")
            self.assertIsNone(response["body"])

    def test_duplicate_identity_keys_are_not_silently_overwritten(self):
        response = self.capture(b'{"market":{"ticker":"correct","ticker":"wrong"}}')
        self.assertEqual(response["error_code"], "invalid_json")
        self.assertIsNone(response["body"])

    def test_deep_json_is_sanitized_before_archiving(self):
        for depth in (65, 5000):
            response = self.capture(b'{"x":'+b'['*depth+b']'*depth+b'}')
            self.assertEqual(response["status"], "schema_invalid")
            self.assertEqual(response["error_code"], "invalid_json")

    def test_ordinary_nested_response_and_finite_exponents_stay_valid(self):
        response = self.capture(b'{"x":[{"y":1e2}],"score":0,"missing":null}')
        self.assertEqual(response["status"], "ok")
        self.assertEqual(response["body"]["x"][0]["y"], 100.0)


class ProviderDayIdentity(unittest.TestCase):
    def test_known_game_phase_season_and_doubleheader_number_must_match(self):
        expected = normalize(mlb_payload(baseball()), "MLB")["events"][0]
        for key, value in (("type", "S"), ("season", "2025"), ("gameNumber", 2)):
            body = mlb_feed()
            body["gameData"]["game"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                mlb_details(body, expected)

    def test_impossible_pitcher_start_count_rejects_player_row(self):
        expected = normalize(mlb_payload(baseball()), "MLB")["events"][0]
        body = mlb_feed()
        body["liveData"]["boxscore"]["teams"]["home"]["players"]["ID5"]["stats"]["pitching"]["gamesStarted"] = 2
        result = mlb_details(body, expected)
        self.assertEqual(result["players"], [])
        self.assertEqual(len(result["rejected"]), 1)

    def test_wrong_mlb_wrapper_day_rejected(self):
        body = mlb_payload(baseball())
        body["dates"][0]["date"] = "2026-11-06"
        with self.assertRaises(ValueError):
            normalize(body, "MLB", "2026-10-06")

    def test_wrong_mlb_official_day_is_rejected_not_included(self):
        game = baseball()
        game["officialDate"] = "2026-11-06"
        result = normalize(mlb_payload(game), "MLB", "2026-10-06")
        self.assertEqual(result["status"], "schema_invalid")
        self.assertEqual(result["events"], [])

    def test_baseball_day_not_guessed_from_original_utc_start(self):
        game = baseball()
        game["gameDate"] = "2026-10-07T02:00:00Z"
        game["officialDate"] = "2026-10-06"
        body = mlb_payload(game)
        body["dates"][0]["date"] = "2026-10-06"
        self.assertEqual(normalize(body, "MLB", "2026-10-06")["status"], "ok")

    def test_wrong_espn_calendar_day_and_distant_event_rejected(self):
        body = basketball()
        body["day"] = {"date": "2026-11-06"}
        with self.assertRaises(ValueError):
            normalize(body, "NBA", "2026-10-06")
        body = basketball()
        body["events"][0]["date"] = "2026-11-06T23:00:00Z"
        result = normalize(body, "NBA", "2026-10-06")
        self.assertEqual(result["status"], "schema_invalid")
        self.assertEqual(result["events"], [])

    def test_espn_overnight_event_not_naively_compared_with_utc_date(self):
        body = basketball()
        body["events"][0]["date"] = "2026-10-07T02:00:00Z"
        self.assertEqual(normalize(body, "NBA", "2026-10-06")["status"], "ok")

    def test_existing_two_argument_normalize_remains_compatible(self):
        self.assertEqual(normalize(mlb_payload(baseball()), "MLB")["status"], "ok")


class AdapterPersistenceRegression(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]/"runtime"
        root.mkdir(exist_ok=True)
        self.directory = tempfile.TemporaryDirectory(dir=root)
        self.store = Ledger(Path(self.directory.name)/"isolated.sqlite3")
        self.settings = Settings(network_enabled=True, slate_ttl_seconds=120)
        self.query = {"league": "MLB", "date": "2026-10-06"}

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def response(self, body):
        return lambda *args, **kwargs: {"status": "ok", "error_code": None, "body": body}

    def parent(self):
        result = collect(self.store, self.query, self.settings,
                         self.response(mlb_payload(baseball())), lambda: "2026-10-06T20:00:00Z")
        return {"collection_id": result["collection_id"], "event_id": "mlb:game:100"}

    def test_wrong_day_cannot_be_saved_as_successful_slate(self):
        body = mlb_payload(baseball())
        body["dates"][0]["date"] = "2026-11-06"
        result = collect(self.store, self.query, self.settings, self.response(body), lambda: "2026-10-06T20:00:00Z")
        self.assertEqual(result["status"], "schema_invalid")
        self.assertEqual(slate(self.store, self.query, "2026-10-06T20:00:01Z")["events"], [])
        self.assertEqual(self.store.get(result["collection_id"])["body"], body)

    def test_nonfinite_alternative_transport_is_rejected_without_save_crash(self):
        body = mlb_payload(baseball())
        body["extra"] = float("inf")
        result = collect(self.store, self.query, self.settings, self.response(body), lambda: "2026-10-06T20:00:00Z")
        self.assertEqual(result["status"], "schema_invalid")
        self.assertEqual(result["error_code"], "invalid_json")
        self.assertIsNone(self.store.get(result["collection_id"])["body"])

    def test_schedule_and_game_clock_regressions_are_explicit_records(self):
        times = iter(("2026-10-06T20:00:00Z", "2026-10-06T19:59:00Z"))
        result = collect(self.store, self.query, self.settings,
                         self.response(mlb_payload(baseball())), lambda: next(times))
        self.assertEqual(result["error_code"], "collection_clock_moved_backwards")
        query = self.parent()
        times = iter(("2026-10-06T21:00:00Z", "2026-10-06T20:59:00Z"))
        result = collect_details(self.store, query, self.settings, self.response(mlb_feed()), lambda: next(times))
        self.assertEqual(result["error_code"], "collection_clock_moved_backwards")
        self.assertEqual(game_view(self.store, query["event_id"], "2026-10-06T22:00:00Z")["status"], "schema_invalid")

    def capture_market(self, pair=None, clock=lambda: "2026-10-07T01:01:00Z"):
        responses = iter(pair or polymarket())
        return collect_market(self.store, P, self.settings,
                              lambda *a, **k: {"status": "ok", "error_code": None, "body": next(responses)}, clock)

    def test_old_source_quote_does_not_become_fresh_when_downloaded(self):
        pair = polymarket()
        pair[1]["marketData"]["transactTime"] = "2026-09-01T01:00:00Z"
        result = self.capture_market(pair)
        self.assertEqual(result["status"], "stale")
        view = market_view(self.store, P, "2026-10-07T01:01:01Z", self.settings)
        self.assertEqual(view["status"], "stale")
        self.assertEqual(view["age_seconds"], 1)
        self.assertGreater(view["source_quote_age_seconds"], 3_000_000)
        self.assertIn("stale_source_quote", view["normalized"]["blockers"])
        self.assertEqual(self.store.get(result["snapshot_id"])["responses"]["book"]["body"], pair[1])

    def test_quote_age_can_stale_before_local_observation_age(self):
        result = self.capture_market()
        view = market_view(self.store, P, "2026-10-07T01:02:01Z", self.settings)
        self.assertEqual(view["status"], "stale")
        self.assertEqual(view["age_seconds"], 61)
        self.assertIn("stale_source_quote", view["normalized"]["blockers"])
        self.assertNotIn("stale_source_quote", self.store.get(result["snapshot_id"])["normalized"]["blockers"])

    def test_future_source_rejected_against_book_time_not_later_aggregate_time(self):
        pair = polymarket()
        pair[1]["marketData"]["transactTime"] = "2026-10-07T01:02:30Z"
        times = iter(("2026-10-07T01:01:00Z", "2026-10-07T01:01:01Z", "2026-10-07T01:01:02Z",
                      "2026-10-07T01:01:03Z", "2026-10-07T01:01:04Z", "2026-10-07T01:03:00Z"))
        result = self.capture_market(pair, lambda: next(times))
        self.assertEqual(result["status"], "schema_invalid")
        self.assertIsNone(self.store.get(result["snapshot_id"])["normalized"])

    def test_future_metadata_response_cannot_be_hidden_by_aggregate_clock(self):
        times = iter(("2026-10-07T01:01:00Z", "2026-10-07T01:01:01Z", "2026-10-07T02:00:00Z",
                      "2026-10-07T01:01:02Z", "2026-10-07T01:01:03Z", "2026-10-07T01:01:04Z"))
        result = self.capture_market(clock=lambda: next(times))
        self.assertEqual(result["status"], "schema_invalid")
        self.assertEqual(result["error_code"], "collection_clock_moved_backwards")
        record = self.store.get(result["snapshot_id"])
        self.assertEqual(record["responses"]["metadata"]["observed_at"], "2026-10-07T02:00:00+00:00")
        self.assertIsNone(record["normalized"])

    def test_latest_and_last_usable_reads_are_bounded_and_ties_preserved(self):
        query = self.parent()
        # Same timestamp, different contents: rowid must still break ties.
        newer = baseball()
        newer["teams"]["home"]["score"] = 2
        result = collect(self.store, self.query, self.settings, self.response(mlb_payload(newer)),
                         lambda: "2026-10-06T20:00:00Z")
        collect(self.store, self.query, self.settings,
                lambda *a, **k: {"status": "unavailable", "error_code": "network_failure", "body": None},
                lambda: "2026-10-06T20:00:01Z")
        collect_details(self.store, query, self.settings, self.response(mlb_feed()), lambda: "2026-10-06T21:00:00Z")
        collect_details(self.store, query, self.settings,
                        lambda *a, **k: {"status": "not_found", "error_code": "http_404", "body": None},
                        lambda: "2026-10-06T21:00:01Z")
        traces = []
        self.store.db.set_trace_callback(traces.append)
        board = slate(self.store, self.query, "2026-10-06T20:00:02Z", self.settings)
        game = game_view(self.store, query["event_id"], "2026-10-06T21:00:02Z", self.settings)
        self.store.db.set_trace_callback(None)
        reads = [sql for sql in traces if sql.startswith("SELECT id,payload FROM records")]
        self.assertEqual(len(reads), 4)
        self.assertTrue(all("LIMIT 1" in sql for sql in reads))
        self.assertEqual(board["collection_id"], result["collection_id"])
        self.assertEqual(board["events"][0]["home"]["score"], 2)
        self.assertTrue(board["using_last_good"])
        self.assertTrue(game["using_last_good"])


if __name__ == "__main__":
    unittest.main()
