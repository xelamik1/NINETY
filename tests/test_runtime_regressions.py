"""Runtime boundary and stale-worker regressions; synthetic data only."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ninety.contracts import ContractError
from ninety.examples import fixture, final_result
from ninety.ledger import Ledger, LeaseLost
from ninety.service import prepare, publish, run_one, settle


class RuntimeRegressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)/"runtime.sqlite3"
        self.store = Ledger(self.path)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_bad_quote_container_fails_job_without_worker_crash(self):
        for index, quotes in enumerate(([fixture()["markets"][0]["market_id"]], None, 1)):
            packet = fixture()
            packet["quotes"] = quotes
            job_id = self.store.enqueue("bad-quotes-"+str(index), packet)
            result = run_one(self.store)
            self.assertEqual(result["id"], job_id)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["error_code"], "invalid_fixture_contract")
        self.assertEqual(self.store.list("forecast"), [])

    def test_nested_packet_containers_are_contract_rejections(self):
        for key, value in (("facts", {}), ("markets", {}), ("required_fields", [{}])):
            packet = fixture()
            packet[key] = value
            with self.subTest(key=key), self.assertRaises(ContractError):
                prepare(packet)
        for quote in ([], 1, None, {}):
            packet = fixture()
            packet["quotes"][packet["markets"][0]["market_id"]] = quote
            with self.subTest(quote=quote), self.assertRaises(ContractError):
                prepare(packet)

    def test_expired_worker_returns_lease_lost_and_remains_reclaimable(self):
        job_id = self.store.enqueue("expires", fixture())
        with patch("ninety.ledger.time.time", side_effect=[10, 131]):
            result = run_one(self.store)
        self.assertEqual(result["status"], "lease_lost")
        self.assertEqual(result["job_id"], job_id)
        self.assertEqual(result["job"]["status"], "running")
        self.assertEqual(self.store.list("forecast"), [])
        reclaimed = self.store.claim(now=132)
        self.assertEqual(reclaimed["id"], job_id)
        self.assertEqual(self.store.job(job_id)["attempts"], 2)

    def test_lease_expiry_while_handling_invalid_packet_does_not_crash(self):
        job_id = self.store.enqueue("bad-expires", {})
        with patch("ninety.ledger.time.time", side_effect=[10, 11, 131]):
            result = run_one(self.store)
        self.assertEqual(result["status"], "lease_lost")
        self.assertEqual(self.store.job(job_id)["status"], "running")
        self.assertEqual(self.store.list("forecast"), [])

    def test_reclaimed_worker_never_changes_new_owner(self):
        job_id = self.store.enqueue("collection", {"kind": "collect", "league": "MLB", "date": "2026-01-01"})
        other = Ledger(self.path)
        claimed = []

        def reclaim(*unused):
            claimed.append(other.claim(now=200))
            return {}

        try:
            with patch("ninety.ledger.time.time", return_value=10), patch("ninety.collection.acquire", side_effect=reclaim):
                result = run_one(self.store)
            self.assertEqual(result["status"], "lease_lost")
            self.assertEqual(self.store.job(job_id)["status"], "running")
            self.assertEqual(self.store.job(job_id)["attempts"], 2)
            with other.active_lease(job_id, claimed[0]["token"], now=201):
                other.finish(job_id, claimed[0]["token"], {"owner": "second"})
            self.assertEqual(self.store.job(job_id)["result"], {"owner": "second"})
        finally:
            other.close()

    def test_lease_loss_has_distinct_exception(self):
        job_id = self.store.enqueue("distinct", fixture())
        first = self.store.claim(now=10)
        with self.assertRaises(LeaseLost):
            with self.store.active_lease(job_id, first["token"], now=131):
                pass
        with self.assertRaises(LeaseLost):
            self.store.finish(job_id, "not-the-owner", {})

    def test_malformed_player_counts_are_rejected_before_persistence(self):
        packet = fixture()
        receipt = publish(self.store, packet)
        for counts in (1, [], None, {"pitcher_ks": []}, {"pitcher_ks": -1}, {"pitcher_ks": True}):
            result = final_result(packet)
            result["player_counts"] = {packet["markets"][2]["player_id"]: counts}
            with self.subTest(counts=counts), self.assertRaises(ContractError):
                settle(self.store, receipt["receipt_id"], result)
        self.assertEqual(self.store.list("result"), [])
        self.assertEqual(self.store.list("review"), [])

    def test_explicit_unknown_player_count_stays_unresolved(self):
        packet = fixture()
        receipt = publish(self.store, packet)
        result = final_result(packet)
        result["player_counts"] = {packet["markets"][2]["player_id"]: {"pitcher_ks": None}}
        settled = settle(self.store, receipt["receipt_id"], result)
        self.assertEqual(settled["rows"][2]["sporting_outcome"], "unresolved")

    def test_invalid_ledger_ids_reject_before_sqlite_binding(self):
        for value in ({}, [], None, 1, "", " ", "x"*161):
            for call in (self.store.job, self.store.get, self.store.list,
                         lambda key: self.store.enqueue(key, {}),
                         lambda key: self.store.put(key, "test", {})):
                with self.subTest(value=value, call=call), self.assertRaises(ContractError):
                    call(value)

    def test_nonfinite_or_boolean_lease_inputs_are_rejected(self):
        for value in (float("nan"), float("inf"), True, "120"):
            with self.subTest(value=value), self.assertRaises(ContractError):
                self.store.claim(lease_seconds=value)
            with self.subTest(now=value), self.assertRaises(ContractError):
                self.store.claim(now=value)

    def test_bad_parent_ids_are_rejected_before_record_insert(self):
        for parents in ({}, [None], [""]):
            with self.assertRaises(ContractError):
                self.store.put("bad-parent", "test", {}, parents)
        self.assertEqual(self.store.list("test"), [])

    def test_evidence_indexes_install_on_reopening_existing_database(self):
        indexes = ("collection_observed_lookup", "game_observed_lookup", "market_observed_lookup")
        receipt = publish(self.store, fixture())
        for index in indexes:
            self.store.db.execute("DROP INDEX "+index)
        self.store.close()
        self.store = Ledger(self.path)
        found = {row["name"] for row in self.store.db.execute("PRAGMA index_list(records)")}
        self.assertTrue(set(indexes) <= found)
        self.assertEqual(self.store.get(receipt["receipt_id"])["forecast_id"], receipt["forecast_id"])

    def test_collection_lookup_index_keeps_observation_and_rowid_order(self):
        for record_id, observed_at in (("first", "2026-01-01T01:00:00Z"),
                                       ("second", "2026-01-01T01:00:00Z"),
                                       ("newest", "2026-01-01T02:00:00Z")):
            self.store.put(record_id, "collection", {"query": {"league": "MLB", "date": "2026-01-01"},
                                                    "observed_at": observed_at})
        sql = ("SELECT id FROM records WHERE kind='collection' "
               "AND json_extract(payload,'$.query.league')=? "
               "AND json_extract(payload,'$.query.date')=? "
               "AND json_extract(payload,'$.observed_at')<=? "
               "ORDER BY json_extract(payload,'$.observed_at') DESC,rowid DESC LIMIT 1")
        params = ("MLB", "2026-01-01", "2026-01-01T01:00:00Z")
        plan = " ".join(row["detail"] for row in self.store.db.execute("EXPLAIN QUERY PLAN "+sql, params))
        self.assertIn("collection_observed_lookup", plan)
        self.assertNotIn("TEMP B-TREE", plan)
        self.assertEqual(self.store.db.execute(sql, params).fetchone()["id"], "second")


if __name__ == "__main__":
    unittest.main()
