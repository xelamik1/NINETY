import copy
import math
from pathlib import Path
import sqlite3
import tempfile
import unittest

from ninety.contracts import ContractError, Event, Fact, Workload, match_event, quote_for_side
from ninety.distributions import Scores, strikeout_pmf, count_probability, at_least_one
from ninety.examples import fixture, final_result
from ninety.ledger import Ledger
from ninety.policy import data_issues, price
from ninety.service import prepare, publish, publish_board, settle, run_one
from ninety.evaluation import binary_scores, chronological_groups


class Contracts(unittest.TestCase):
    def test_doubleheader_reversed_order(self):
        one, two = Event.parse(fixture(game_number=1)["event"]), Event.parse(fixture(game_number=2)["event"])
        self.assertEqual(match_event(one, [two, one], "fixture"), one)
        self.assertEqual(match_event(two, [one, two], "fixture"), two)

    def test_ambiguous_occurrence_rejected(self):
        event = Event.parse(fixture()["event"])
        with self.assertRaises(ContractError):
            match_event(event, [event, event])

    def test_wrong_game_number_rejected(self):
        with self.assertRaises(ContractError):
            match_event(Event.parse(fixture()["event"]), [Event.parse(fixture(game_number=2)["event"])])

    def test_side_mapping_no_not_title(self):
        side, quote = quote_for_side({"YES": "fixture:away", "NO": "fixture:home"}, "fixture:home", {"YES": .7, "NO": .3})
        self.assertEqual((side, quote), ("NO", .3))

    def test_ambiguous_binary_side_blocked(self):
        with self.assertRaises(ContractError):
            quote_for_side({"YES": "home", "NO": "home"}, "home", {"YES": .5})

    def test_naive_timestamp_rejected(self):
        packet = fixture()
        packet["event"]["scheduled_at"] = "2099-07-01T18:00:00"
        with self.assertRaises(ContractError):
            prepare(packet)

    def test_empty_stats_wrapper(self):
        for value in ({}, [], {"statistics": {}}, {"statistics": []}):
            fact = fixture()["facts"][0]
            fact["value"] = value
            with self.assertRaises(ContractError):
                Fact.parse(fact)

    def test_observed_zero_is_not_missing(self):
        fact = fixture()["facts"][0]
        fact["value"], fact["unit"] = 0, "rebounds"
        self.assertEqual(Fact.parse(fact).value, 0)

    def test_failed_bullpen_does_not_become_rested(self):
        packet = fixture()
        packet["facts"][0].update(field="bullpen_workload", status="unavailable", value=None, observations=0)
        packet["required_fields"] = ["bullpen_workload"]
        self.assertIn("unavailable", [i["reason"] for i in prepare(packet)[3]["data_issues"]])

    def test_missing_stat_with_default_rejected(self):
        fact = fixture()["facts"][0]
        fact.update(status="unavailable", value=0, observations=0)
        with self.assertRaises(ContractError):
            Fact.parse(fact)

    def test_unknown_injured_star_blocks_all_markets(self):
        packet = fixture("WNBA")
        unknown = copy.deepcopy(packet["facts"][0])
        unknown.update(evidence_id="unknown-star", entity_id="unmapped:star", field="injury_identity",
                       value=None, status="unresolved", observations=0)
        packet["facts"].append(unknown)
        decisions = prepare(packet)[4]
        self.assertTrue(all("unresolved" in d["decision"]["reasons"] for d in decisions))

    def test_stale_feature_propagates(self):
        packet = fixture()
        packet["facts"][0]["max_age_seconds"] = 10
        self.assertIn("stale", prepare(packet)[4][0]["decision"]["reasons"])

    def test_future_fact_excluded(self):
        packet = fixture()
        packet["facts"][0].update(published_at="2099-07-01T17:00:01Z", observed_at="2099-07-01T17:00:02Z")
        self.assertIn("after_cutoff", prepare(packet)[4][0]["decision"]["reasons"])

    def test_provider_failure_not_empty_success(self):
        for status in ("empty", "rate_limited", "schema_invalid", "stale", "unavailable"):
            fact = fixture()["facts"][0]
            fact.update(status=status, value=None, observations=0)
            parsed = Fact.parse(fact)
            self.assertEqual(parsed.issue("2099-07-01T17:00:00Z"), status)

    def test_after_kickoff_never_pregame(self):
        packet = fixture()
        packet["completed_at"] = "2099-07-01T18:01:00Z"
        self.assertEqual(prepare(packet)[3]["temporal_class"], "completed_after_scheduled_start")

    def test_unsupported_player_model_not_substituted(self):
        packet = fixture()
        packet["markets"][2]["family"] = "hits"
        with self.assertRaises(ValueError):
            prepare(packet)


class Distributions(unittest.TestCase):
    def test_integer_total_push_mass(self):
        distribution = Scores.parse("MLB", fixture()["scores"])
        p = distribution.total(7)
        self.assertAlmostEqual(p.win+p.loss+p.push, 1)
        self.assertAlmostEqual(p.push, .8)

    def test_alternate_lines_monotone(self):
        distribution = Scores.parse("MLB", fixture()["scores"])
        ps = [distribution.total(line).win for line in range(1, 13)]
        self.assertEqual(ps, sorted(ps, reverse=True))

    def test_no_renormalized_truncated_mass(self):
        with self.assertRaises(ContractError):
            Scores.parse("MLB", [{"home": 1, "away": 0, "probability": .95}])

    def test_nan_rejected(self):
        packet = fixture()
        packet["scores"][0]["probability"] = float("nan")
        with self.assertRaises(ContractError):
            prepare(packet)

    def test_opener_shared_across_markets(self):
        forecast = prepare(fixture())[3]
        self.assertTrue(all(o["workload_ref"] == "fixture:one-inning-opener" for o in forecast["opinions"]))
        workload = Workload.parse(fixture()["workload"])
        self.assertTrue(all(s[2] == 3 for s in workload.scenarios))
        self.assertEqual(len(strikeout_pmf(workload, .25)), 7)

    def test_workload_mixture_integrated(self):
        workload = Workload.parse(fixture()["workload"])
        pmf = strikeout_pmf(workload, .25)
        self.assertAlmostEqual(sum(pmf), 1)
        self.assertAlmostEqual(sum(i*p for i, p in enumerate(pmf)), 4.5*.25)

    def test_unbounded_workload_rejected(self):
        workload = fixture()["workload"]
        workload["scenarios"][0]["batters_faced"] = 1000000
        workload["scenarios"][0]["pitches"] = 1000000
        with self.assertRaises(ContractError):
            Workload.parse(workload)

    def test_random_pa_not_mean_pa(self):
        p = at_least_one([(0, .5), (4, .5)], .3)
        self.assertAlmostEqual(p, .5*(1-.7**4))
        self.assertNotAlmostEqual(p, 1-.7**2)

    def test_missing_k_price_research_only(self):
        decision = prepare(fixture())[4][2]
        self.assertIsNone(decision["valuation"])
        self.assertIn("no_exact_quote", decision["decision"]["reasons"])

    def test_push_ev_unconditional(self):
        packet = fixture()
        market = packet["markets"][1]
        from ninety.contracts import digest
        quote = {**packet["quotes"][packet["markets"][0]["market_id"]], "contract_hash": digest(market), "decimal": 2}
        p = Scores.parse("MLB", packet["scores"]).total(7)
        self.assertAlmostEqual(price(p, quote, digest(market), packet["completed_at"])["net_ev_per_unit"], .19)

    def test_stake_depth_and_stale_quote(self):
        packet = fixture()
        quote = packet["quotes"][packet["markets"][0]["market_id"]]
        quote.update(stake=100, max_age_seconds=1)
        reasons = prepare(packet)[4][0]["decision"]["reasons"]
        self.assertIn("insufficient_depth_at_requested_size", reasons)
        self.assertIn("quote_stale_or_future", reasons)

    def test_global_polymarket_not_nj_execution(self):
        packet = fixture()
        packet["quotes"][packet["markets"][0]["market_id"]]["venue"] = "polymarket_global"
        self.assertIn("venue_access_unverified", prepare(packet)[4][0]["decision"]["reasons"])


class Persistence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)/"test.db"
        self.store = Ledger(self.path)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_end_to_end_all_leagues(self):
        for league in ("MLB", "NBA", "WNBA"):
            packet = fixture(league)
            receipt = publish(self.store, packet)
            result = settle(self.store, receipt["receipt_id"], final_result(packet))
            self.assertEqual(result["rows"][0]["sporting_outcome"], "win")
            self.assertIsNone(result["rows"][0]["actual_wager_pnl"])
            self.assertFalse(self.store.get(receipt["decision_ids"][0])["decision"]["real_money_ready"])

    def test_restart_reads_saved_receipt(self):
        receipt = publish(self.store, fixture())
        self.store.close()
        self.store = Ledger(self.path)
        self.assertEqual(self.store.get(receipt["receipt_id"])["forecast_id"], receipt["forecast_id"])

    def test_same_publication_is_idempotent(self):
        self.assertEqual(publish(self.store, fixture()), publish(self.store, fixture()))
        self.assertEqual(len(self.store.list("forecast")), 1)

    def test_sql_mutation_and_delete_blocked(self):
        publish(self.store, fixture())
        for sql in ("DELETE FROM records", "UPDATE records SET payload='{}'"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.db.execute(sql)

    def test_price_only_changes_decision(self):
        packet = fixture()
        original = publish(self.store, packet)
        quote = packet["quotes"][packet["markets"][0]["market_id"]]
        quote.update(decimal=1.8, quote_id="new-price")
        revised = publish(self.store, packet)
        self.assertEqual(original["forecast_id"], revised["forecast_id"])
        self.assertNotEqual(original["decision_ids"], revised["decision_ids"])

    def test_new_fact_preserves_old_forecast(self):
        packet = fixture()
        original = publish(self.store, packet)
        packet["facts"][0]["value"] = False
        revised = publish(self.store, packet)
        self.assertNotEqual(original["forecast_id"], revised["forecast_id"])
        self.assertEqual(len(self.store.list("forecast")), 2)

    def test_prompt_change_not_numerical_artifact(self):
        self.assertNotIn("prompt_id", prepare(fixture())[3]["artifact"])

    def test_board_and_game_same_canonical_forecast(self):
        receipt = publish(self.store, fixture())
        board = publish_board(self.store, [fixture(), fixture(game_number=2)])
        self.assertIn(receipt["receipt_id"], board["receipt_ids"])
        self.assertEqual(board["qualified_bets"], [])

    def test_correct_and_wrong_reviews_cached(self):
        packet = fixture()
        receipt = publish(self.store, packet)
        first = settle(self.store, receipt["receipt_id"], final_result(packet))
        self.assertEqual(first, settle(self.store, receipt["receipt_id"], final_result(packet)))
        corrected = settle(self.store, receipt["receipt_id"], final_result(packet, "away", "official-fixture-2"))
        self.assertNotEqual(first["review_id"], corrected["review_id"])
        self.assertEqual(len(self.store.list("review")), 2)
        self.assertEqual(corrected["rows"][0]["sporting_outcome"], "loss")

    def test_wrong_result_game_blocked(self):
        packet = fixture()
        receipt = publish(self.store, packet)
        result = final_result(packet)
        result["event_id"] = "wrong-game"
        with self.assertRaises(ContractError):
            settle(self.store, receipt["receipt_id"], result)

    def test_same_official_revision_cannot_change_result(self):
        packet = fixture()
        receipt = publish(self.store, packet)
        settle(self.store, receipt["receipt_id"], final_result(packet))
        with self.assertRaises(ContractError):
            settle(self.store, receipt["receipt_id"], final_result(packet, "away"))

    def test_missing_player_result_not_zero(self):
        packet = fixture()
        receipt = publish(self.store, packet)
        result = final_result(packet)
        result["player_counts"] = {}
        self.assertEqual(settle(self.store, receipt["receipt_id"], result)["rows"][2]["sporting_outcome"], "unresolved")

    def test_bad_quote_publication_is_atomic(self):
        packet = fixture()
        packet["quotes"][packet["markets"][0]["market_id"]]["contract_hash"] = "wrong-contract"
        with self.assertRaises(ContractError):
            publish(self.store, packet)
        self.assertEqual(self.store.list("receipt"), [])

    def test_jobs_idempotent(self):
        a = self.store.enqueue("same-request", fixture())
        self.assertEqual(a, self.store.enqueue("same-request", fixture()))
        with self.assertRaises(ContractError):
            self.store.enqueue("same-request", fixture(game_number=2))

    def test_two_workers_one_lease(self):
        self.store.enqueue("x", fixture())
        first = self.store.claim(now=10)
        other = Ledger(self.path)
        try:
            self.assertIsNone(other.claim(now=11))
            resumed = other.claim(now=200)
            self.assertEqual(first["id"], resumed["id"])
            self.assertNotEqual(first["token"], resumed["token"])
            with self.assertRaises(ContractError):
                with self.store.active_lease(first["id"], first["token"], now=201):
                    pass
        finally:
            other.close()

    def test_durable_worker_publishes_once(self):
        job = self.store.enqueue("x", fixture())
        self.assertEqual(run_one(self.store)["status"], "complete")
        self.assertEqual(run_one(self.store)["status"], "idle")
        self.assertEqual(self.store.job(job)["attempts"], 1)
        self.assertEqual(len(self.store.list("forecast")), 1)

    def test_failed_job_is_not_indefinitely_running(self):
        self.store.enqueue("bad", {})
        self.assertEqual(run_one(self.store)["status"], "failed")


class Evaluation(unittest.TestCase):
    def test_brier_convention_and_log_loss(self):
        report = binary_scores([.8, .8], [1, 0])
        self.assertAlmostEqual(report["binary_brier"], .34)
        self.assertAlmostEqual(report["log_loss"], (-math.log(.8)-math.log(.2))/2)

    def test_game_group_cannot_cross_split(self):
        rows = [{"event_id": "one", "scheduled_at": "2020-01-01T00:00:00Z", "market": "ml"},
                {"event_id": "one", "scheduled_at": "2020-01-01T00:00:00Z", "market": "total"},
                {"event_id": "two", "scheduled_at": "2020-03-01T00:00:00Z", "market": "ml"}]
        splits = chronological_groups(rows, "2020-02-01T00:00:00Z", "2020-03-01T00:00:00Z")
        self.assertEqual(len(splits["train"]), 2)
        self.assertEqual(len(splits["test"]), 1)

    def test_schedule_conflict_quarantined(self):
        rows = [{"event_id": "one", "scheduled_at": "2020-01-01T00:00:00Z"},
                {"event_id": "one", "scheduled_at": "2020-03-01T00:00:00Z"}]
        splits = chronological_groups(rows, "2020-02-01T00:00:00Z", "2020-03-01T00:00:00Z")
        self.assertEqual(len(splits["quarantine"]), 2)


if __name__ == "__main__":
    unittest.main()
