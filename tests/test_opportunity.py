"""Pure synthetic opportunity tests; no historical games or provider calls."""
import copy
from dataclasses import FrozenInstanceError, replace
from fractions import Fraction
import math
import unittest

from ninety.contracts import ContractError, Workload
from ninety.distributions import count_probability, strikeout_pmf
from ninety.opportunity import (BetaRatePrior, aggregate_k_posterior,
                                beta_binomial_pmf, compare_k_distributions)


def prior_packet():
    return {"artifact_id": "synthetic:prior", "a0": 2, "b0": 6,
            "training_ids": ["synthetic:training-2", "synthetic:training-1"],
            "date_window": {"start": "2025-01-01", "end": "2025-03-01"},
            "source_hash": "a"*64}


def workload(rows=None, role="starter"):
    rows = rows or [(1, 20, 15, 80)]
    return Workload.parse({"workload_id": "synthetic:workload", "player_id": "synthetic:pitcher",
                           "role": role, "scenarios": [{"probability": p, "batters_faced": n,
                                                        "outs": outs, "pitches": pitches}
                                                       for p, n, outs, pitches in rows]})


def row(identifier, k, bf):
    return {"observation_id": identifier, "strikeouts": k, "batters_faced": bf}


class ExplicitPriorTests(unittest.TestCase):
    def test_closed_required_provenance_and_positive_shapes(self):
        valid = prior_packet()
        self.assertEqual(BetaRatePrior.parse(valid).a0, 2)
        for field in valid:
            packet = copy.deepcopy(valid)
            del packet[field]
            with self.assertRaises(ContractError):
                BetaRatePrior.parse(packet)
        for field, value in (("a0", 0), ("b0", -1), ("a0", True), ("b0", None),
                             ("a0", float("nan")), ("b0", float("inf")),
                             ("a0", 1_000_000)):
            packet = {**valid, field: value}
            with self.assertRaises(ContractError):
                BetaRatePrior.parse(packet)
        with self.assertRaises(ContractError):
            BetaRatePrior.parse({**valid, "automatic_fit": True})

    def test_training_id_and_hash_validation(self):
        valid = prior_packet()
        for ids in ([], "some source", ["x", "x"], [None], [" "]):
            with self.assertRaises(ContractError):
                BetaRatePrior.parse({**valid, "training_ids": ids})
        for value in (None, "not a hash", "A"*64, "a"*63, "g"*64):
            with self.assertRaises(ContractError):
                BetaRatePrior.parse({**valid, "source_hash": value})

    def test_date_window_validation(self):
        for window in ({"start": "2025-04-01", "end": "2025-01-01"},
                       {"start": "2025-02-30", "end": "2025-03-01"},
                       {"start": "20250101", "end": "2025-03-01"},
                       {"start": None, "end": "2025-03-01"},
                       {"start": "2025-01-01", "end": "2025-03-01", "cutoff": "x"}):
            with self.assertRaises(ContractError):
                BetaRatePrior.parse({**prior_packet(), "date_window": window})

    def test_prior_is_immutable_and_input_mutation_is_detached(self):
        packet = prior_packet()
        parsed = BetaRatePrior.parse(packet)
        packet["training_ids"].append("late-source")
        packet["date_window"]["end"] = "2099-01-01"
        self.assertEqual(parsed.training_ids, ("synthetic:training-1", "synthetic:training-2"))
        self.assertEqual(parsed.date_window[1], "2025-03-01")
        with self.assertRaises(FrozenInstanceError):
            parsed.a0 = 10
        payload = parsed.payload()
        payload["training_ids"].append("also-late")
        self.assertEqual(len(parsed.training_ids), 2)


class CountAggregationTests(unittest.TestCase):
    def setUp(self):
        self.prior = BetaRatePrior.parse(prior_packet())

    def test_count_weighted_posterior_not_mean_outing_rate(self):
        result = aggregate_k_posterior(self.prior, [row("a", 1, 2), row("b", 3, 20)])
        self.assertEqual((result.strikeouts, result.batters_faced), (4, 22))
        self.assertEqual((result.a, result.b), (6, 24))
        self.assertAlmostEqual(result.payload()["posterior_mean"], .2)
        self.assertNotAlmostEqual(result.payload()["posterior_mean"], (.5+.15)/2)

    def test_zero_k_adds_failures_missing_and_zero_bf_excluded(self):
        result = aggregate_k_posterior(self.prior, [row("a", 0, 10), row("b", None, 12),
                                                  row("c", 3, None), row("d", 0, 0)])
        self.assertEqual((result.a, result.b), (2, 16))
        self.assertEqual(result.contributing_ids, ("a",))
        self.assertEqual(dict(result.excluded), {"b": "missing_paired_rate_counts",
                                                "c": "missing_paired_rate_counts",
                                                "d": "zero_rate_exposure"})

    def test_prior_only_does_not_claim_player_evidence(self):
        result = aggregate_k_posterior(self.prior, [])
        self.assertEqual((result.a, result.b), (2, 6))
        self.assertFalse(result.payload()["rate_exposure_available"])
        self.assertFalse(result.payload()["forecast_ready"])

    def test_invalid_counts_duplicate_rows_and_implicit_prior_rejected(self):
        for counts in ((1, 0), (2, 1), (-1, 10), (1, -10), (1.0, 10),
                       (True, 10), (0, False), (None, 3.0), (None, 10**100), (10**100, None)):
            with self.assertRaises(ContractError):
                aggregate_k_posterior(self.prior, [row("a", *counts)])
        with self.assertRaises(ContractError):
            aggregate_k_posterior(self.prior, [row("a", 1, 10), row("a", 1, 10)])
        with self.assertRaises(ContractError):
            aggregate_k_posterior(None, [])
        with self.assertRaises(ContractError):
            aggregate_k_posterior(self.prior, [dict(row("a", 0, 10), guessed_rate=.2)])

    def test_aggregation_order_and_provenance_are_stable(self):
        rows = [row("b", 1, 10), row("a", 2, 10), row("c", None, None)]
        one = aggregate_k_posterior(self.prior, rows)
        two = aggregate_k_posterior(self.prior, list(reversed(rows)))
        self.assertEqual(one, two)
        rows[0]["strikeouts"] = 10
        self.assertEqual(one.strikeouts, 3)
        with self.assertRaises(FrozenInstanceError):
            one.strikeouts = 50


class BetaBinomialTests(unittest.TestCase):
    def test_uniform_beta_analytic_and_zero_trials(self):
        result = beta_binomial_pmf(workload([(1, 2, 2, 6)]), 1, 1)
        self.assertEqual(len(result), 3)
        for value in result:
            self.assertAlmostEqual(value, 1/3)
        self.assertEqual(beta_binomial_pmf(workload([(1, 0, 0, 0)]), 2, 6), [1.0])

    def test_integer_shape_exact_fraction_oracle(self):
        for n in (1, 2, 5, 20):
            for a, b in ((1, 1), (2, 6), (10, 3)):
                result = beta_binomial_pmf(workload([(1, n, n, n)]), a, b)
                denominator = Fraction(math.factorial(a-1)*math.factorial(b-1),
                                       math.factorial(a+b-1))
                for k, value in enumerate(result):
                    numerator = Fraction(math.factorial(k+a-1)*math.factorial(n-k+b-1),
                                         math.factorial(n+a+b-1))
                    exact = math.comb(n, k)*numerator/denominator
                    self.assertAlmostEqual(value, float(exact), places=12)

    def test_full_mass_moments_and_fixed_n_analytic_variance(self):
        n, a, b = 25, 3.5, 8.2
        result = beta_binomial_pmf(workload([(1, n, 18, 100)]), a, b)
        self.assertEqual(len(result), n+1)
        self.assertTrue(all(math.isfinite(value) and value >= 0 for value in result))
        self.assertAlmostEqual(math.fsum(result), 1, places=12)
        mean = math.fsum(k*p for k, p in enumerate(result))
        variance = math.fsum((k-mean)**2*p for k, p in enumerate(result))
        self.assertAlmostEqual(mean, n*a/(a+b), places=11)
        self.assertAlmostEqual(variance, n*a*b*(a+b+n)/((a+b)**2*(a+b+1)), places=10)

    def test_random_workload_integrated_not_mean_substitution(self):
        mixed = workload([(.5, 2, 1, 8), (.5, 6, 3, 25)])
        result = beta_binomial_pmf(mixed, 2, 6)
        first = beta_binomial_pmf(workload([(1, 2, 1, 8)]), 2, 6)
        second = beta_binomial_pmf(workload([(1, 6, 3, 25)]), 2, 6)
        for k, value in enumerate(result):
            self.assertAlmostEqual(value, .5*(first[k] if k < len(first) else 0)+.5*second[k])
        self.assertAlmostEqual(math.fsum(k*p for k, p in enumerate(result)), 4*.25)
        mean_workload = beta_binomial_pmf(workload([(1, 4, 2, 15)]), 2, 6)
        self.assertNotAlmostEqual(result[0], mean_workload[0])

    def test_integer_push_and_alternate_line_monotonicity(self):
        result = beta_binomial_pmf(workload(), 2, 6)
        tails = [count_probability(result, line, "over").win for line in range(23)]
        self.assertEqual(tails, sorted(tails, reverse=True))
        for line in (0, 3, 5.5, 20, 25):
            over = count_probability(result, line, "over")
            under = count_probability(result, line, "under")
            self.assertAlmostEqual(over.win+over.loss+over.push, 1)
            self.assertEqual(over.push, under.push)
            self.assertEqual(over.win, under.loss)
        self.assertGreater(count_probability(result, 3, "over").push, 0)
        self.assertEqual(count_probability(result, 3.5, "over").push, 0)

    def test_large_concentration_converges_to_fixed_rate(self):
        source = workload()
        mixed = beta_binomial_pmf(source, 200_000, 600_000)
        fixed = strikeout_pmf(source, .25)
        self.assertLess(max(abs(a-b) for a, b in zip(mixed, fixed)), 3e-6)

    def test_small_shapes_extreme_rates_and_max_supported_bf(self):
        for a, b in ((1e-6, 1e-6), (.1, 50), (50, .1), (200_000, 600_000)):
            mass = beta_binomial_pmf(workload([(1, 100, 45, 300)]), a, b)
            self.assertEqual(len(mass), 101)
            self.assertAlmostEqual(math.fsum(mass), 1, places=10)
            self.assertTrue(all(math.isfinite(p) and p >= 0 for p in mass))

    def test_invalid_shapes_unknown_role_and_direct_invalid_workload(self):
        for a, b in ((0, 1), (1, 0), (-1, 2), (True, 1), (None, 1),
                     (float("nan"), 1), (float("inf"), 1), (1e7, 1)):
            with self.assertRaises(ContractError):
                beta_binomial_pmf(workload(), a, b)
        with self.assertRaises(ContractError):
            beta_binomial_pmf(workload(role="unknown"), 2, 6)
        with self.assertRaises(ContractError):
            beta_binomial_pmf(Workload("x", "y", "starter", ((.5, 5, 3, 10),)), 2, 6)

    def test_valid_inherited_runner_and_no_pitch_walk_workloads(self):
        inherited = workload([(1, 1, 3, 1)], role="bulk")
        no_pitch_walk = workload([(1, 1, 0, 0)], role="opener")
        self.assertAlmostEqual(sum(beta_binomial_pmf(inherited, 2, 6)), 1)
        self.assertAlmostEqual(sum(beta_binomial_pmf(no_pitch_walk, 2, 6)), 1)
        for bad in ([(1, -1, 0, 0)], [(1, 1, -1, 0)], [(1, 1, 0, -1)],
                    [(.5, 1, 0, 0)], [(1, 101, 0, 0)], [(1, 1, 46, 0)],
                    [(1, 1, 0, 301)]):
            with self.assertRaises(ContractError):
                workload(bad)

    def test_comparison_shares_immutable_provenance_research_only(self):
        posterior = aggregate_k_posterior(BetaRatePrior.parse(prior_packet()), [row("a", 3, 20)])
        result = compare_k_distributions(workload(), posterior)
        self.assertEqual(result["workload_ref"], "synthetic:workload")
        self.assertEqual(result["prior_artifact_id"], "synthetic:prior")
        self.assertEqual(len(result["provenance_hash"]), 64)
        self.assertFalse(result["forecast_ready"])
        self.assertFalse(result["production_eligible"])
        result["provenance"]["prior"]["training_ids"].append("mutation")
        self.assertEqual(len(posterior.prior.training_ids), 2)
        with self.assertRaises(ContractError):
            compare_k_distributions(workload(), replace(posterior, a=100))
        with self.assertRaises(ContractError):
            compare_k_distributions(None, posterior)

    def test_forged_posterior_and_mutable_or_ambiguous_lineage_rejected(self):
        posterior = aggregate_k_posterior(BetaRatePrior.parse(prior_packet()), [row("a", 3, 20)])
        for change in ({"a": 100}, {"b": 100}, {"strikeouts": True},
                       {"strikeouts": 21}, {"batters_faced": -1},
                       {"contributing_ids": ()}, {"contributing_ids": ["a"]},
                       {"contributing_ids": ("a", "a")},
                       {"contributing_ids": (None,)},
                       {"excluded": (("a", "zero_rate_exposure"),)},
                       {"excluded": (("b", "unsupported"),)},
                       {"excluded": (("b", "zero_rate_exposure"), ("b", "zero_rate_exposure"))},
                       {"prior": replace(posterior.prior, date_window=["2025-01-01", "2025-03-01"])},
                       {"prior": replace(posterior.prior, training_ids=["a"])}):
            with self.assertRaises(ContractError):
                compare_k_distributions(workload(), replace(posterior, **change))
        for source in (Workload("x", "y", "starter", ((1, 2),)),
                       Workload("x", "y", "starter", [(1, 2, 1, 5)]),
                       Workload("x", "y", "invalid", ((1, 2, 1, 5),))):
            with self.assertRaises(ContractError):
                compare_k_distributions(source, posterior)


if __name__ == "__main__":
    unittest.main()
