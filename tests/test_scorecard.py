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


class PropsScorecardTest(ScorecardTest):
    """C17: props graded vs the stored closing main line; DNP skipped; one game = one item."""
    def test_props_one_item_per_game(self):
        late = (TIP - timedelta(minutes=20)).isoformat()
        self.store.upsert("players", [{"player_id": f"espn:nba:player:{i}", "league_id": "NBA", "name": f"P{i}"} for i in (1, 2)])
        self.store.insert("model_versions", {"version_id": "props-x", "league_id": "NBA", "kind": "props_baseline",
                                             "params": {}, "status": "champion"})
        def prop(fid, player, made):
            probs = [0.0] * 40
            probs[20], probs[30] = 0.5, 0.5                      # P(pts > 24.5) = 0.5
            return {"forecast_id": fid, "run_id": "r", "game_id": self.game["game_id"], "league_id": "NBA",
                    "horizon": "pregame_t15", "market_type": "player_points", "selection": "over", "player_id": player,
                    "line": 24.5, "probability": 0.5, "push_probability": 0.0,
                    "distribution": {"start": 0, "probs": probs}, "model_version": "props-x",
                    "inputs": {"role": "published"}, "inputs_hash": fid, "missing": [], "decision": "research",
                    "pass_reasons": [], "cutoff_at": made, "made_at": made, "scheduled_at": TIP.isoformat()}
        self.store.insert("forecasts", [prop("pp1", "espn:nba:player:1", late), prop("pp2", "espn:nba:player:2", late)])
        def close(pid, player, bid, ask):
            return {"id": pid, "venue": "kalshi", "instrument": pid, "league_id": "NBA", "game_id": self.game["game_id"],
                    "match_status": "matched", "market_type": "player_points", "selection": "over", "player_id": player,
                    "line": 24.5, "yes_bid": bid, "yes_ask": ask, "no_bid": None, "no_ask": None,
                    "observed_at": (TIP - timedelta(minutes=10)).isoformat()}
        far = dict(close("c3", "espn:nba:player:1", 0.09, 0.11), line=34.5)   # player 1's second line (F9): not counted
        self.store.insert("price_snapshots", [close("c1", "espn:nba:player:1", 0.59, 0.61),
                                              close("c2", "espn:nba:player:2", 0.39, 0.41), far])
        def log(i, player, pts, dnp=False):
            return {"id": f"l{i}", "game_id": self.game["game_id"], "player_id": player, "team_id": "nba:team:LAL",
                    "starter": True, "did_not_play": dnp, "minutes_seconds": None if dnp else 2000,
                    "minutes_precision": "seconds", "stats": {"pts": pts}, "source": "t",
                    "observed_at": (TIP + timedelta(hours=3)).isoformat()}
        self.store.insert("player_game_logs", [log(1, "espn:nba:player:1", 30), log(2, "espn:nba:player:2", None, dnp=True)])
        report = scorecard.scorecard(self.store, "NBA", days=7, now=TIP + timedelta(days=1))
        props_ = report["props"]
        self.assertEqual(props_["n"], 1)                                       # one game, not one per prop
        self.assertAlmostEqual(props_["model_log_loss"], -math.log(0.5), places=4)
        self.assertAlmostEqual(props_["vs_market"]["market"], -math.log(0.60), places=4)   # DNP player skipped
        self.assertEqual(sum(c["n"] for c in props_["calibration"]), 1)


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
            p20, detail20 = forecast.market_blend(store, game, now, 0.8, forecast.BLEND20)  # C25: 20% model, 80% market
            self.assertAlmostEqual(p20, 0.64, places=4)
            self.assertEqual(detail20["weight_model"], 0.2)
            self.assertEqual(store.get("model_versions", {"version_id": forecast.BLEND20["version_id"]})["params"],
                             {"weight_model": 0.2})
        finally:
            store.close()

    def test_moved_price_is_a_new_blend_forecast_and_zero_books_are_refused(self):
        from ninety.run import forecast
        game = {"game_id": "espn:nba:game:2", "league_id": "NBA", "home_id": "nba:team:LAL", "away_id": "nba:team:GSW",
                "scheduled_at": TIP.isoformat()}
        packet = {"availability": {}, "history": [], "cutoff": TIP.isoformat(), "rest_days": {}, "missing": []}
        def row(market_p):
            detail = {"model_p_home": 0.7, "market_p_home": market_p, "weight_model": 0.5}
            return forecast._row(game, packet, forecast.BLEND, "shadow_blend", "h1", "moneyline", game["home_id"], None,
                                 0.5 * 0.7 + 0.5 * market_p, None, detail, TIP, "run:x")
        self.assertNotEqual(row(0.60)["forecast_id"], row(0.64)["forecast_id"])        # AUDIT-3 F3
        self.assertEqual(row(0.60)["forecast_id"], row(0.60)["forecast_id"])
        store = LocalStore()
        try:
            snap = lambda pid, sel: {"id": pid, "venue": "kalshi", "instrument": pid, "league_id": "NBA", "game_id": game["game_id"],
                                     "match_status": "matched", "market_type": "moneyline", "selection": sel, "player_id": None,
                                     "line": None, "yes_bid": 0.0, "yes_ask": 0.0, "no_bid": None, "no_ask": None,
                                     "observed_at": (TIP - timedelta(hours=2)).isoformat()}
            store.insert("price_snapshots", [snap("a", game["home_id"]), snap("b", game["away_id"])])
            self.assertIsNone(forecast.market_blend(store, game, TIP - timedelta(hours=1), 0.8))   # F11: no crash
        finally:
            store.close()

    def test_weight_sweep_from_stored_mix(self):
        items = [{"mix": (0.8, 0.6), "y": True}, {"mix": (0.3, 0.5), "y": False}, {"mix": (None, 0.5), "y": True}]
        sweep = dict(scorecard.blend_sweep(items, weights=(0.0, 1.0)))
        self.assertAlmostEqual(sweep[0.0], (-math.log(0.6) - math.log(0.5)) / 2, places=4)    # market only
        self.assertAlmostEqual(sweep[1.0], (-math.log(0.8) - math.log(0.7)) / 2, places=4)    # model only
        self.assertEqual(scorecard.blend_sweep([{"p": 0.5, "y": True}]), [])


class ClosingLineValueTest(ScorecardTest):
    """C25: did Kalshi's price move toward the model's FIRST pre-tip forecast?"""
    def test_first_forecast_vs_price_then_and_close(self):
        def snap(sid, inst, sel, bid, ask, at, mtype="moneyline", line=None):
            return {"id": sid, "venue": "kalshi", "instrument": inst, "league_id": "NBA", "game_id": self.game["game_id"],
                    "match_status": "matched", "market_type": mtype, "selection": sel, "player_id": None, "line": line,
                    "yes_bid": bid, "yes_ask": ask, "no_bid": None, "no_ask": None, "observed_at": at.isoformat()}
        # LAL price before the first forecast (TIP-8h, model 0.6): mid 0.51; then it closes at 0.665 (p1, TIP-20m)
        self.store.insert("price_snapshots", [snap("e1", "p1", "nba:team:LAL", 0.50, 0.52, TIP - timedelta(hours=9)),
                                              snap("e2", "p2", "nba:team:GSW", 0.48, 0.50, TIP - timedelta(hours=9))])
        report = scorecard.closing_line_value(self.store, "NBA", days=7, now=TIP + timedelta(days=1))
        ml = report["moneyline"]
        self.assertEqual((ml["games"], ml["lines"]), (1, 1))                             # home side only, not GSW too
        self.assertAlmostEqual(ml["clv"], 0.665 - 0.51, places=4)                        # moved TOWARD 0.6; in-game 0.90 ignored
        self.assertEqual(ml["act"]["lines"], 1)                                          # 9 pts apart: would act
        self.assertNotIn("total", report)                                                 # no total forecast stored
        # model BELOW the price and the price rises: negative
        self.store.insert("forecasts", [{**self.store.get("forecasts", {"forecast_id": "f1"}), "forecast_id": "f0",
                                         "probability": 0.3, "inputs_hash": "h0",
                                         "made_at": (TIP - timedelta(hours=8, minutes=30)).isoformat()}])
        self.assertAlmostEqual(scorecard.clv_game(self.store, self.game)["moneyline"]["clv"], -(0.665 - 0.51), places=4)
        text = scorecard.describe_clv("NBA", 7, report)
        self.assertIn("closing-line check", text)
        self.assertIn("+15.50 pts", text)

    def test_no_price_before_the_forecast_is_skipped(self):
        report = scorecard.closing_line_value(self.store, "NBA", days=7, now=TIP + timedelta(days=1))
        self.assertEqual(report, {})                                                       # only closing prices exist
        self.assertIn("no finished games", scorecard.describe_clv("NBA", 7, report))
