import hermetic_env  # noqa: F401  (drop personal NINETY_* settings before anything reads them)
import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from ninety.cli import dispatch
from ninety.markets import normalize_market, endpoints, collect_market, market_view
from ninety.ledger import Ledger
from ninety.settings import Settings


K = {"venue": "kalshi", "instrument": "FIXTURE-MARKET"}
P = {"venue": "polymarket_us", "instrument": "fixture-market"}


def kalshi():
    return ({"market": {"ticker": "FIXTURE-MARKET", "event_ticker": "FIXTURE-EVENT", "status": "active",
                        "title": "Both teams Winner", "yes_sub_title": "Fixture Away", "no_sub_title": "Not Fixture Away",
                        "created_time": "2020-01-01T00:00:00Z", "close_time": "2030-01-01T00:00:00Z"}},
            {"orderbook_fp": {"yes_dollars": [["0.5000", "4.00"], ["0.5200", "3.00"]], "no_dollars": [["0.4500", "6.00"]]}})


def polymarket():
    return ({"market": {"id": "20", "slug": "fixture-market", "marketSides": [{"long": True, "description": "Fixture Home"}]}},
            {"marketData": {"marketSlug": "fixture-market", "bids": [{"px": {"value": "0.52", "currency": "USD"}, "qty": "5"}],
                            "offers": [{"px": {"value": "0.56", "currency": "USD"}, "qty": "3"}],
                            "state": "MARKET_STATE_OPEN", "transactTime": "2026-10-07T01:00:00Z"}})


class MarketContracts(unittest.TestCase):
    def test_kalshi_asks_come_from_opposite_bids(self):
        result = normalize_market(K, *kalshi())
        self.assertEqual(result["levels"]["yes_asks"][0]["price_dollars"], "0.5500")
        self.assertEqual(result["levels"]["no_asks"][0]["price_dollars"], "0.4800")
        self.assertEqual(result["levels"]["yes_bids"][0]["price_dollars"], "0.5200")
        self.assertFalse(result["executable"])
        self.assertIsNone(result["matched_event_id"])
        self.assertIsNone(result["source_quote_at"])
        self.assertIsNone(result["identity"]["occurrence_at"])
        self.assertEqual(result["identity"]["yes_label"], "Fixture Away")

    def test_us_prices_and_short_complement(self):
        result = normalize_market(P, *polymarket())
        self.assertEqual(result["levels"]["short_asks"][0]["price_dollars"], "0.48")
        self.assertEqual(result["levels"]["long_asks"][0]["contracts"], "3")
        self.assertIsNone(result["fees"])
        self.assertFalse(result["recommendation_ready"])

    def test_only_us_endpoints_and_no_arbitrary_urls(self):
        self.assertTrue(all(u.startswith("https://gateway.polymarket.us/") for u in endpoints(P).values()))
        for query in ({**P, "venue": "polymarket"}, {**K, "instrument": "x/../../secret"}, {**K, "instrument": "x?token=y"}):
            with self.assertRaises(ValueError): endpoints(query)

    def test_wrong_currency_identity_and_missing_book_rejected(self):
        metadata, book = polymarket()
        book["marketData"]["bids"][0]["px"]["currency"] = "EUR"
        with self.assertRaises(ValueError): normalize_market(P, metadata, book)
        metadata, book = polymarket()
        book["marketData"]["marketSlug"] = "wrong-market"
        with self.assertRaises(ValueError): normalize_market(P, metadata, book)
        with self.assertRaises(KeyError): normalize_market(K, kalshi()[0], {})

    def test_bad_levels_rejected(self):
        for levels in ([["NaN", "1"]], [["0.5", "0"]], [["1.1", "3"]], [[True, "1"]], [["0.5", "2"], ["0.50", "3"]]):
            metadata, book = kalshi()
            book["orderbook_fp"]["yes_dollars"] = levels
            with self.assertRaises(ValueError): normalize_market(K, metadata, book)

    def test_crossed_and_empty_books_never_executable(self):
        metadata, book = kalshi()
        book["orderbook_fp"]["yes_dollars"] = [["0.9", "2"]]
        result = normalize_market(K, metadata, book)
        self.assertFalse(result["book_consistent"])
        self.assertIn("crossed_book", result["blockers"])
        book["orderbook_fp"] = {"yes_dollars": [], "no_dollars": []}
        self.assertFalse(normalize_market(K, metadata, book)["executable"])


class MarketHistory(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = Ledger(Path(self.directory.name)/"test.sqlite3")

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def capture(self, query=K, pair=None, settings=None, instant="2026-10-07T01:01:00Z"):
        responses = iter(pair or kalshi())
        return collect_market(self.store, query, settings or Settings(network_enabled=True),
                              lambda *a, **k: {"status": "ok", "error_code": None, "body": next(responses)}, lambda: instant)

    def test_persistent_read_and_asof(self):
        result = self.capture()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(market_view(self.store, K, "2026-10-07T01:00:59Z")["status"], "not_collected")
        self.assertEqual(market_view(self.store, K, "2026-10-07T01:01:01Z")["status"], "ok")
        self.assertEqual(market_view(self.store, K, "2026-10-07T01:04:01Z")["status"], "stale")
        self.assertEqual(self.store.list("decision"), [])

    def test_shared_budget_counts_both_requests(self):
        result = self.capture(settings=Settings(network_enabled=True, requests_per_provider_day=1))
        self.assertEqual(result["status"], "rate_limited")
        self.assertEqual(result["error_code"], "local_request_budget_exhausted")
        self.assertIsNone(self.store.get(result["snapshot_id"])["normalized"])

    def test_no_access_bypass_and_no_retries_on_auth_failure(self):
        calls = []
        def transport(*args, **kwargs):
            calls.append(1)
            return {"status": "unavailable", "error_code": "http_401", "body": None}
        result = collect_market(self.store, P, Settings(network_enabled=True), transport)
        self.assertEqual(result["error_code"], "http_401")
        self.assertEqual(len(calls), 1)

    def test_disabled_never_uses_keys_or_network(self):
        result = collect_market(self.store, P, Settings(), lambda *a, **k: self.fail("network disabled"))
        self.assertEqual(result["status"], "disabled")

    def test_future_source_timestamp_rejected(self):
        result = self.capture(P, polymarket(), instant="2026-10-07T00:00:00Z")
        self.assertEqual(result["status"], "schema_invalid")

    def test_jobs_shared_and_idempotent(self):
        request = {**P, "idempotency_key": "market-fixture"}
        first = dispatch(self.store, "enqueue-market", request)
        self.assertEqual(first, dispatch(self.store, "enqueue-market", request))
        with patch.dict(os.environ, {"NINETY_NETWORK_ENABLED": "false", "NINETY_SECRET_FILE": ""}):
            result = dispatch(self.store, "worker-once", {})
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["result"]["status"], "disabled")


if __name__ == "__main__":
    unittest.main()
