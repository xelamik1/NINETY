import hermetic_env  # noqa: F401  (drop personal NINETY_* settings before anything reads them)
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from ninety.cli import dispatch
from ninety.collection import collect, slate, provider_status
from ninety.ledger import Ledger
from ninety.providers import normalize, endpoint, fetch_json
from ninety.settings import Settings


def baseball(game_id=100, number=1, state="Preview"):
    return {"gamePk": game_id, "gameNumber": number, "gameType": "R", "season": "2026",
            "gameDate": "2026-10-06T23:00:00Z", "status": {"abstractGameState": state},
            "teams": {"home": {"team": {"id": 1, "name": "Fixture Home"}, "score": 0,
                                "probablePitcher": {"id": 5, "fullName": "Fixture Pitcher"}},
                      "away": {"team": {"id": 2, "name": "Fixture Away"}}}}


def mlb_payload(*games):
    return {"totalGames": len(games), "dates": [{"games": list(games)}] if games else []}


def basketball(league="NBA"):
    return {"leagues": [{"slug": league.lower()}], "events": [{
        "id": "200", "date": "2026-10-06T23:00:00Z", "season": {"year": 2027, "type": 1},
        "status": {"type": {"state": "in", "name": "STATUS_IN_PROGRESS", "completed": False}, "period": 2, "displayClock": "4:05"},
        "competitions": [{"competitors": [
            {"homeAway": "away", "team": {"id": "20", "displayName": "Fixture Away"}, "score": "41"},
            {"homeAway": "home", "team": {"id": "10", "displayName": "Fixture Home"}, "score": "0"}]}]}]}


class Configuration(unittest.TestCase):
    def test_defaults_disable_network_and_paid_calls(self):
        settings = Settings.load({})
        self.assertFalse(settings.network_enabled)
        self.assertFalse(settings.public()["paid_calls_enabled"])

    def test_private_file_and_environment_override(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"private.json"
            path.write_text(json.dumps({"OPENAI_API_KEY": "fixture-private-value"}))
            path.chmod(0o600)
            settings = Settings.load({"NINETY_SECRET_FILE": str(path), "OPENAI_API_KEY": "fixture-env-value"})
            self.assertEqual(settings.secrets["OPENAI_API_KEY"], "fixture-env-value")
            self.assertNotIn("fixture-env-value", repr(settings))
            self.assertNotIn("fixture-env-value", json.dumps(provider_status(settings)))
            self.assertTrue(settings.public()["configured_keys"]["OPENAI_API_KEY"])

    def test_invalid_secret_file_errors_do_not_echo_path_or_value(self):
        with self.assertRaisesRegex(ValueError, "^private secret configuration invalid$"):
            Settings.load({"NINETY_SECRET_FILE": "private-relative-path"})

    def test_bounded_settings(self):
        for key, value in [("NINETY_NETWORK_ENABLED", "maybe"), ("NINETY_HTTP_TIMEOUT_SECONDS", "999"),
                           ("NINETY_REQUESTS_PER_PROVIDER_DAY", "0")]:
            with self.assertRaises(ValueError):
                Settings.load({key: value})

    def test_bad_environment_key_never_echoes_value(self):
        with self.assertRaisesRegex(ValueError, "^private secret configuration invalid$"):
            Settings.load({"DEEPSEEK_API_KEY": "private-value\nsecond-line"})


class ProviderContracts(unittest.TestCase):
    def test_missing_score_stays_unknown_zero_stays_zero(self):
        event = normalize(mlb_payload(baseball()), "MLB")["events"][0]
        self.assertEqual(event["home"]["score"], 0)
        self.assertIsNone(event["away"]["score"])
        self.assertFalse(event["forecast_ready"])
        self.assertEqual(event["lineup_confirmation"], "unknown")
        self.assertEqual(event["probable_pitchers"]["home"]["certainty"], "probable")

    def test_doubleheaders_remain_distinct_in_reversed_order(self):
        result = normalize(mlb_payload(baseball(101, 2), baseball(100, 1)), "MLB")
        self.assertEqual({e["event_id"]: e["game_number"] for e in result["events"]}, {"mlb:game:100": 1, "mlb:game:101": 2})

    def test_unknown_game_number_not_defaulted(self):
        game = baseball()
        del game["gameNumber"]
        event = normalize(mlb_payload(game), "MLB")["events"][0]
        self.assertIsNone(event["game_number"])
        self.assertIn("game_number", event["missing"])

    def test_wrapper_is_not_empty_success(self):
        for payload, league in [({}, "MLB"), ({"dates": []}, "MLB"), ({"events": []}, "NBA")]:
            with self.assertRaises(ValueError):
                normalize(payload, league)

    def test_valid_empty_payload(self):
        self.assertEqual(normalize(mlb_payload(), "MLB")["status"], "empty")

    def test_partial_and_duplicate_payloads_not_complete(self):
        result = normalize(mlb_payload(baseball(), baseball()), "MLB")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(result["events"]), 1)
        self.assertEqual(len(result["rejected"]), 1)

    def test_total_count_mismatch_rejected(self):
        body = mlb_payload(baseball())
        body["totalGames"] = 2
        with self.assertRaises(ValueError):
            normalize(body, "MLB")

    def test_basketball_home_away_and_league(self):
        event = normalize(basketball(), "NBA")["events"][0]
        self.assertEqual(event["home"]["score"], 0)
        self.assertEqual(event["away"]["score"], 41)
        self.assertEqual(event["status"], "live")
        self.assertEqual(event["phase"], "preseason")
        with self.assertRaises(ValueError):
            normalize(basketball("WNBA"), "NBA")

    def test_postponed_is_not_final(self):
        game = baseball(state="Final")
        game["status"]["detailedState"] = "Postponed"
        self.assertEqual(normalize(mlb_payload(game), "MLB")["events"][0]["status"], "postponed")

    def test_untrusted_url_cannot_be_query(self):
        with self.assertRaises(ValueError):
            endpoint("https://localhost", "2026-10-06")
        with self.assertRaises(ValueError):
            endpoint("MLB", "2026-10-06&secret=value")

    def test_http_errors_are_codes_not_raw_messages(self):
        class Opener:
            def __init__(self, error): self.error = error
            def open(self, *args, **kwargs): raise self.error
        for code, status in [(404, "not_found"), (429, "rate_limited"), (403, "unavailable")]:
            result = fetch_json("https://example.invalid", opener=Opener(HTTPError("private-url", code, "private-value", {}, None)))
            self.assertEqual(result["status"], status)
            self.assertNotIn("private", json.dumps(result))
        result = fetch_json("https://example.invalid", opener=Opener(URLError("private-value")))
        self.assertEqual(result["error_code"], "network_failure")

    def test_nonstandard_json_numbers_are_rejected(self):
        class Opener:
            def open(self, *args, **kwargs):
                return io.BytesIO(b'{"value": NaN}')
        result = fetch_json("https://example.invalid", opener=Opener())
        self.assertEqual(result["status"], "schema_invalid")
        self.assertIsNone(result["body"])

    def test_large_response_rejected_before_parsing(self):
        class Opener:
            def open(self, *args, **kwargs):
                return io.BytesIO(b" " * 2_000_001)
        self.assertEqual(fetch_json("https://example.invalid", opener=Opener())["error_code"], "response_too_large")


class CollectionHistory(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name)/"test.sqlite3"
        self.store = Ledger(self.path)
        self.query = {"league": "MLB", "date": "2026-10-06"}
        self.settings = Settings(network_enabled=True, slate_ttl_seconds=120)

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def capture(self, body=None, status="ok", instant="2026-10-06T20:00:00Z"):
        response = {"status": status, "error_code": None if status == "ok" else "network_failure", "body": body}
        return collect(self.store, self.query, self.settings, lambda *a, **k: response, lambda: instant)

    def test_cutoff_excludes_later_observation(self):
        self.capture(mlb_payload(baseball()))
        old = slate(self.store, self.query, "2026-10-06T19:59:59Z", self.settings)
        self.assertEqual(old["status"], "not_collected")

    def test_unknown_publication_time_is_not_fabricated(self):
        result = self.capture(mlb_payload(baseball()))
        record = self.store.get(result["collection_id"])
        self.assertIsNone(record["published_at"])
        self.assertEqual(record["availability_basis"], "first_local_observation")
        self.assertEqual(record["commercial_rights"], "unverified")

    def test_fresh_live_stale_live_and_failed_refresh(self):
        self.capture(mlb_payload(baseball(state="Live")))
        fresh = slate(self.store, self.query, "2026-10-06T20:00:30Z", self.settings)
        self.assertEqual(fresh["events"][0]["status"], "live")
        self.capture(status="unavailable", instant="2026-10-06T20:00:40Z")
        failed = slate(self.store, self.query, "2026-10-06T20:00:50Z", self.settings)
        self.assertEqual(failed["status"], "stale")
        self.assertTrue(failed["using_last_good"])
        self.assertEqual(failed["events"][0]["status"], "unknown")
        self.assertEqual(failed["events"][0]["last_known_status"], "live")
        past = slate(self.store, self.query, "2026-10-06T20:00:30Z", self.settings)
        self.assertEqual(past["status"], "ok")

    def test_age_alone_marks_stale(self):
        self.capture(mlb_payload(baseball()))
        self.assertEqual(slate(self.store, self.query, "2026-10-06T20:03:00Z", self.settings)["status"], "stale")

    def test_empty_refresh_replaces_old_slate(self):
        self.capture(mlb_payload(baseball()))
        self.capture(mlb_payload(), instant="2026-10-06T20:01:00Z")
        result = slate(self.store, self.query, "2026-10-06T20:01:01Z", self.settings)
        self.assertEqual(result["status"], "empty")
        self.assertEqual(result["events"], [])

    def test_correction_preserves_original_and_result_is_not_a_forecast(self):
        self.capture(mlb_payload(baseball(state="Final")))
        corrected = baseball(state="Final")
        corrected["teams"]["home"]["score"] = 2
        self.capture(mlb_payload(corrected), instant="2026-10-06T20:01:00Z")
        self.assertEqual(slate(self.store, self.query, "2026-10-06T20:00:01Z", self.settings)["events"][0]["home"]["score"], 0)
        self.assertEqual(slate(self.store, self.query, "2026-10-06T20:01:01Z", self.settings)["events"][0]["home"]["score"], 2)
        self.assertEqual(self.store.list("forecast"), [])

    def test_failed_first_attempt_not_reported_as_zero_games(self):
        self.capture(status="not_found")
        result = slate(self.store, self.query, "2026-10-06T20:00:01Z", self.settings)
        self.assertEqual(result["status"], "not_found")

    def test_schema_error_archived_for_diagnostics(self):
        result = self.capture({"dates": []})
        self.assertEqual(result["status"], "schema_invalid")
        self.assertEqual(self.store.get(result["collection_id"])["body"], {"dates": []})

    def test_quota_survives_restart_and_blocks_network(self):
        settings = Settings(network_enabled=True, requests_per_provider_day=1)
        calls = []
        def transport(*a, **k):
            calls.append(1)
            return {"status": "ok", "error_code": None, "body": mlb_payload()}
        collect(self.store, self.query, settings, transport, lambda: "2026-10-06T20:00:00Z")
        self.store.close()
        self.store = Ledger(self.path)
        result = collect(self.store, self.query, settings, transport, lambda: "2026-10-06T20:00:01Z")
        self.assertEqual(result["error_code"], "local_request_budget_exhausted")
        self.assertEqual(len(calls), 1)

    def test_network_disabled_does_not_call_transport(self):
        def forbidden(*a, **k): raise AssertionError("network must be disabled")
        result = collect(self.store, self.query, Settings(), forbidden)
        self.assertEqual(result["status"], "disabled")

    def test_collection_queue_is_idempotent_and_worker_is_shared(self):
        payload = {"idempotency_key": "fixture-collection", **self.query}
        first = dispatch(self.store, "enqueue-collection", payload)
        self.assertEqual(first, dispatch(self.store, "enqueue-collection", payload))
        with patch.dict(os.environ, {"NINETY_NETWORK_ENABLED": "false", "NINETY_SECRET_FILE": ""}):
            result = dispatch(self.store, "worker-once", {})
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["result"]["status"], "disabled")
        self.assertEqual(dispatch(self.store, "worker-once", {}), {"status": "idle"})

    def test_malformed_job_packet_fails_without_sticking_worker(self):
        self.store.enqueue("bad-packet", [])
        result = dispatch(self.store, "worker-once", {})
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_code"], "invalid_fixture_contract")


if __name__ == "__main__":
    unittest.main()
