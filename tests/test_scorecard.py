"""Scorecard (C6a): one forecast per game per market, last batch before tip, vs closing price."""
from datetime import datetime, timedelta, timezone
import math
import unittest
from ninety.run import scorecard
from ninety.sports.nba import teams
from ninety.store.local import LocalStore

TIP = datetime(2026, 10, 21, 23, 0, tzinfo=timezone.utc)


class ScorecardTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", teams.store_rows())
        self.game = {"id": "g1", "game_id": "espn:nba:game:1", "league_id": "NBA", "season": "2026-27", "phase": "regular",
                     "scheduled_at": TIP.isoformat(), "home_id": "nba:team:LAL", "away_id": "nba:team:GSW", "status": "final",
                     "home_score": 127, "away_score": 105, "source": "t", "observed_at": (TIP + timedelta(hours=3)).isoformat()}
        self.store.insert("games", [self.game])
        self.store.insert("model_versions", [{"version_id": v, "league_id": "NBA", "kind": "totals", "params": {},
                                              "status": "champion"} for v in ("totals-nba-v1-a", "totals-nba-v1-b")])
        dist = {"home_mean": 116.0, "away_mean": 105.0, "total_sd": 18.0, "margin_sd": 14.0}
        def fc(fid, sel, p, made, h, v):
            return {"forecast_id": fid, "run_id": "r", "game_id": self.game["game_id"], "league_id": "NBA",
                    "horizon": "pregame_early", "market_type": "moneyline", "selection": sel, "player_id": None, "line": None,
                    "probability": p, "push_probability": None, "distribution": dist, "model_version": v,
                    "inputs": {"role": "published"}, "inputs_hash": h, "missing": [], "decision": "research",
                    "pass_reasons": [], "cutoff_at": made, "made_at": made, "scheduled_at": TIP.isoformat()}
        early, late = (TIP - timedelta(hours=8)).isoformat(), (TIP - timedelta(minutes=20)).isoformat()
        self.store.insert("forecasts", [fc("f1", "nba:team:LAL", 0.6, early, "h1", "totals-nba-v1-a"),
                                        fc("f2", "nba:team:GSW", 0.4, early, "h1", "totals-nba-v1-a"),
                                        fc("f3", "nba:team:LAL", 0.8, late, "h2", "totals-nba-v1-b"),
                                        fc("f4", "nba:team:GSW", 0.2, late, "h2", "totals-nba-v1-b")])
        def price(pid, sel, mtype, bid, ask, line=None, at=late):
            return {"id": pid, "venue": "kalshi", "instrument": pid, "league_id": "NBA", "game_id": self.game["game_id"],
                    "match_status": "matched", "market_type": mtype, "selection": sel, "player_id": None, "line": line,
                    "yes_bid": bid, "yes_ask": ask, "no_bid": None, "no_ask": None, "observed_at": at}
        self.store.insert("price_snapshots", [price("p1", "nba:team:LAL", "moneyline", 0.66, 0.67),
                                              price("p2", "nba:team:GSW", "moneyline", 0.33, 0.34),
                                              price("p3", "over", "total", 0.49, 0.51, 225.5),
                                              price("p4", "over", "total", 0.30, 0.32, 230.5),
                                              price("p5", "nba:team:LAL", "moneyline", 0.90, 0.91, at=(TIP + timedelta(minutes=5)).isoformat())])

    def tearDown(self):
        self.store.close()

    def test_last_batch_closing_price_and_main_total(self):
        report = scorecard.scorecard(self.store, "NBA", days=7, now=TIP + timedelta(days=1))
        ml = report["moneyline"]
        self.assertEqual(ml["n"], 1)
        self.assertAlmostEqual(ml["model_log_loss"], -math.log(0.8), places=4)            # newest batch, not 0.6
        self.assertAlmostEqual(ml["vs_market"]["market"], -math.log(0.665 / (0.665 + 0.335)), places=4)   # not the in-game 0.90
        self.assertEqual(report["total"]["n"], 1)                                          # main line = 225.5 (mid 0.50)
        text = scorecard.describe("NBA", 7, report)
        self.assertIn("one forecast per game", text)


class SoccerMarketsTest(unittest.TestCase):
    def test_total_main_line_and_btts(self):
        from unittest import mock
        game = {"home_id": "soc:team:1", "away_id": "soc:team:2"}
        rows = [{"market_type": "1x2", "selection": s, "line": None, "probability": p}
                for s, p in (("soc:team:1", 0.5), ("draw", 0.25), ("soc:team:2", 0.25))]
        rows += [{"market_type": "total", "selection": "over", "line": 2.5, "probability": 0.55},
                 {"market_type": "total", "selection": "over", "line": 3.5, "probability": 0.30},
                 {"market_type": "btts", "selection": "btts_yes", "line": None, "probability": 0.6}]
        prices = [{"market_type": "total", "selection": "over", "line": 2.5, "mid": 0.52},
                  {"market_type": "total", "selection": "over", "line": 3.5, "mid": 0.28},
                  {"market_type": "btts", "selection": "btts_yes", "line": None, "mid": 0.55}]
        with mock.patch.object(scorecard, "final_batch", return_value=rows), \
                mock.patch.object(scorecard, "closing_prices", return_value=prices):
            out = scorecard.score_soccer_game(None, game, (2, 1))
        self.assertEqual(out["total"]["line"], 2.5)                    # main line = mid closest to 50%
        self.assertTrue(out["total"]["y"])                             # 3 goals > 2.5
        self.assertAlmostEqual(out["total"]["model"], -math.log(0.55), places=6)
        self.assertAlmostEqual(out["total"]["market"], -math.log(0.52), places=6)
        self.assertAlmostEqual(out["btts"]["model"], -math.log(0.6), places=6)
        self.assertAlmostEqual(out["btts"]["market"], -math.log(0.55), places=6)
        self.assertIsNone(out["match_result"]["market"])               # no 1X2 prices -> model-only


class MarketBlendTest(unittest.TestCase):
    def test_blend_uses_kalshi_mids_at_the_moment(self):
        from ninety.run import forecast
        store = LocalStore()
        try:
            store.upsert("teams", teams.store_rows())
            game = {"game_id": "espn:nba:game:2", "league_id": "NBA", "home_id": "nba:team:LAL", "away_id": "nba:team:GSW"}
            now = TIP - timedelta(hours=1)
            def snap(pid, sel, bid, ask, at):
                return {"id": pid, "venue": "kalshi", "instrument": pid, "league_id": "NBA", "game_id": game["game_id"],
                        "match_status": "matched", "market_type": "moneyline", "selection": sel, "player_id": None,
                        "line": None, "yes_bid": bid, "yes_ask": ask, "no_bid": None, "no_ask": None, "observed_at": at}
            self.assertIsNone(forecast.market_blend(store, game, now, 0.8))               # no prices: no blend
            store.insert("price_snapshots", [snap("a", "nba:team:LAL", 0.59, 0.61, (now - timedelta(minutes=5)).isoformat()),
                                             snap("b", "nba:team:GSW", 0.39, 0.41, (now - timedelta(minutes=5)).isoformat()),
                                             snap("c", "nba:team:LAL", 0.90, 0.92, (now + timedelta(minutes=5)).isoformat())])
            p, detail = forecast.market_blend(store, game, now, 0.8)
            self.assertAlmostEqual(detail["market_p_home"], 0.6, places=4)                # later price ignored
            self.assertAlmostEqual(p, 0.7, places=4)
            self.assertIsNotNone(store.get("model_versions", {"version_id": forecast.BLEND["version_id"]}))
        finally:
            store.close()
