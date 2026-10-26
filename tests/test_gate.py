"""Market gate (C15): no picks where the live record shows the model behind the market."""
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from ninety.run import gate, value

NOW = datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc)


def items(n, model, market):
    return [{"model": model, "market": market, "p": 0.5, "y": True} for _ in range(n)]


class GateTest(unittest.TestCase):
    def compute(self, per_league):
        with mock.patch("ninety.run.scorecard.graded", side_effect=lambda store, league, days, now: per_league.get(league, {})):
            return gate.compute(None, now=NOW)

    def test_behind_needs_enough_games_and_more_than_one_se(self):
        noisy = [{"model": 1.0 + (0.4 if i % 2 else -0.4), "market": 1.0, "p": 0.5, "y": True} for i in range(40)]
        result = self.compute({
            "EPL": {"match_result": items(20, 1.1, 1.0)},          # pooled with UCL: 40 games, clearly behind
            "UCL": {"match_result": items(20, 1.1, 1.0), "btts": noisy},
            "MLS": {"total": items(10, 0.9, 0.7)},                 # behind but only 10 games: not gated yet
            "NBA": {"moneyline": items(35, 0.6, 0.7)}})            # model better: open
        m = result["markets"]
        self.assertTrue(m["SOCCER:1x2"]["behind"])
        self.assertEqual(m["SOCCER:1x2"]["n"], 40)
        self.assertFalse(m["SOCCER:total"]["behind"])
        self.assertFalse(m["SOCCER:btts"]["behind"])               # mean 0: within noise
        self.assertFalse(m["NBA:moneyline"]["behind"])
        self.assertEqual(gate.behind_set(result), {("SOCCER", "1x2"), ("SOCCER", "spread")})   # spread follows 1X2

    def test_props_markets_follow_the_props_verdict(self):
        result = self.compute({"NBA": {"props": items(35, 2.5, 2.4)}})
        behind = gate.behind_set(result)
        self.assertIn(("NBA", "player_points"), behind)
        self.assertIn(("NBA", "player_pra"), behind)
        self.assertNotIn(("NBA", "moneyline"), behind)

    def test_games_without_market_price_are_ignored(self):
        result = self.compute({"EPL": {"match_result": items(40, 1.2, None)}})
        self.assertNotIn("SOCCER:1x2", result["markets"])

    def test_file_round_trip_and_staleness(self):
        result = self.compute({"EPL": {"match_result": items(40, 1.1, 1.0)}})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "market-gate.json"
            self.assertIsNone(gate.read(path, now=NOW))            # missing: nothing applied
            gate.write(path, result)
            self.assertEqual(gate.behind_set(gate.read(path, now=NOW)), {("SOCCER", "1x2"), ("SOCCER", "spread")})
            self.assertIsNone(gate.read(path, now=NOW + timedelta(days=4)))   # stale: not trusted
            path.write_text("{broken", encoding="utf-8")
            self.assertIsNone(gate.read(path, now=NOW))
        self.assertIn("BEHIND", gate.describe(result))
        self.assertIn("not applied", gate.describe(None))


class ValueGateTest(unittest.TestCase):
    def test_behind_market_blocks_a_pick(self):
        f = {"league_id": "EPL", "market_type": "1x2", "probability": 0.40, "missing": [], "inputs": {"model_status": "champion"}}
        quotes = [{"venue": "kalshi", "ask": 0.30, "bid": 0.29}]
        self.assertEqual(value.assess(f, quotes, 0.03)["decision"], "value_candidate")
        blocked = value.assess(f, quotes, 0.03, behind={("SOCCER", "1x2")})
        self.assertEqual(blocked["decision"], "pass")
        self.assertIn("behind_market", blocked["reasons"])
        other = value.assess({**f, "market_type": "btts"}, quotes, 0.03, behind={("SOCCER", "1x2")})
        self.assertEqual(other["decision"], "value_candidate")      # only the trailing market is gated
        nba = value.assess({**f, "league_id": "NBA"}, quotes, 0.03, behind={("SOCCER", "1x2")})
        self.assertEqual(nba["decision"], "value_candidate")


if __name__ == "__main__":
    unittest.main()
