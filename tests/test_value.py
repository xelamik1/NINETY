"""Value view (roadmap B4 = P3.2). Hand-made forecasts and prices, no network."""
from datetime import datetime, timedelta, timezone
import unittest
from ninety.run import value
from ninety.sports.nba import teams
from ninety.store.local import LocalStore

TIP = datetime(2026, 10, 21, 23, 0, tzinfo=timezone.utc)
MADE = TIP - timedelta(hours=3)
GAME = {"game_id": "espn:nba:game:9", "home_id": "nba:team:NYK", "away_id": "nba:team:PHI"}


def fc(n, market, selection, prob, line=None, role="published", made=MADE, missing=()):
    return {"forecast_id": f"fc{n}", "game_id": GAME["game_id"], "league_id": "NBA", "horizon": "pregame_t180",
            "market_type": market, "selection": selection, "line": line, "probability": prob,
            "model_version": "elo-x", "inputs": {"role": role, "model_status": "champion"}, "inputs_hash": "h",
            "missing": list(missing), "cutoff_at": made.isoformat(), "made_at": made.isoformat(),
            "scheduled_at": TIP.isoformat()}


def price(n, venue, market, selection, yes_bid, yes_ask, line=None, observed=MADE - timedelta(minutes=5)):
    return {"id": f"p{n}", "venue": venue, "instrument": f"I{n}", "league_id": "NBA", "game_id": GAME["game_id"],
            "match_status": "matched", "market_type": market, "selection": selection, "line": line,
            "yes_bid": yes_bid, "yes_ask": yes_ask,
            "no_bid": None if yes_ask is None else round(1 - yes_ask, 4),
            "no_ask": None if yes_bid is None else round(1 - yes_bid, 4), "observed_at": observed.isoformat()}


class UnprovenTest(unittest.TestCase):
    def test_names_only_markets_without_champion(self):
        item = lambda m, st: {"forecast": {"market_type": m, "inputs": {"model_status": st}}}
        items = [item("moneyline", "champion"), item("total", "champion"), item("player_points", "challenger"),
                 item("player_pra", None), item("spread", "champion")]
        self.assertEqual(value.unproven_markets(items), ["player props"])
        self.assertEqual(value.unproven_markets(items[:2]), [])


class EarlySeasonTest(unittest.TestCase):
    def test_team_markets_blocked_props_not(self):
        quote = [{"venue": "kalshi", "ask": 0.40, "bid": 0.39, "snapshot": "s", "instrument": "i"}]
        early = ["home: early season (2 games this season; team rating mostly last season's)"]
        team = {"market_type": "moneyline", "probability": 0.50, "missing": early}
        r = value.assess(team, quote, 0.03)
        self.assertEqual(r["decision"], "pass")
        self.assertIn("early_season", r["reasons"])
        prop = {"market_type": "player_points", "probability": 0.50, "missing": early}
        self.assertEqual(value.assess(prop, quote, 0.03)["decision"], "pass")          # props too (2026-10-22)
        self.assertEqual(value.assess(dict(team, missing=[]), quote, 0.03)["decision"], "value_candidate")


class UnprovenModelTest(unittest.TestCase):
    def test_only_champions_give_picks(self):
        quote = [{"venue": "kalshi", "ask": 0.40, "bid": 0.39, "snapshot": "s", "instrument": "i"}]
        f = {"market_type": "1x2", "probability": 0.50, "missing": [], "inputs": {"model_status": "challenger"}}
        r = value.assess(f, quote, 0.03)
        self.assertEqual((r["decision"], "unproven_model" in r["reasons"]), ("pass", True))
        self.assertEqual(value.assess(dict(f, inputs={"model_status": "champion"}), quote, 0.03)["decision"],
                         "value_candidate")


class ImplausibleEdgeTest(unittest.TestCase):
    def test_huge_edges_blocked(self):
        quote = [{"venue": "kalshi", "ask": 0.24, "bid": 0.23, "snapshot": "s", "instrument": "i"}]
        f = {"market_type": "player_assists", "probability": 0.61, "missing": [], "inputs": {"model_status": "champion"}}
        r = value.assess(f, quote, 0.03)
        self.assertEqual((r["decision"], "implausible_edge" in r["reasons"]), ("pass", True))
        self.assertEqual(value.assess(dict(f, probability=0.33), quote, 0.03)["decision"], "value_candidate")


class FeeTest(unittest.TestCase):
    def test_kalshi_fee(self):
        self.assertAlmostEqual(value.kalshi_fee(0.50), 0.02)    # 0.07*0.25 = 0.0175 -> 2 cents
        self.assertAlmostEqual(value.kalshi_fee(0.90), 0.01)    # 0.0063 -> 1 cent
        self.assertAlmostEqual(value.kalshi_fee(0.50, contracts=100), 1.75 / 100)


class ValueViewTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", teams.store_rows())
        self.store.insert("model_versions", {"version_id": "elo-x", "league_id": "NBA", "kind": "elo",
                                             "params": {}, "status": "challenger"})

    def tearDown(self):
        self.store.close()

    def view(self, as_of=None, min_edge=0.03):
        return value.value_view(self.store, [GAME], as_of=as_of, min_edge=min_edge)

    def test_newest_price_found_past_one_thousand_rows(self):
        # audit 2026-10-28: a capped read returned the OLDEST 1,000 rows, so busy games showed stale prices
        old = [dict(price(i, "kalshi", "total", "over", 0.30, 0.32, line=200.5 + i),
                    observed_at=(MADE - timedelta(hours=3, seconds=i)).isoformat()) for i in range(1100)]
        for i in range(0, len(old), 400):
            self.store.insert("price_snapshots", old[i:i + 400])
        self.store.insert("price_snapshots", dict(price(5000, "kalshi", "moneyline", GAME["home_id"], 0.50, 0.52),
                                                  instrument="I0"))       # newest quote of an old instrument
        got = {(p["venue"], p["instrument"]): p for p in value.latest_prices(self.store, GAME["game_id"], MADE)}
        self.assertEqual(len(got), 1100)
        self.assertEqual(got[("kalshi", "I0")]["yes_ask"], 0.52)

    def test_started_game_is_never_a_pick(self):
        # after kickoff the latest price is in-play (it knows the score): comparing a pre-game forecast is meaningless
        self.store.insert("forecasts", [fc(1, "moneyline", GAME["home_id"], 0.62)])
        self.store.insert("price_snapshots", [price(1, "kalshi", "moneyline", GAME["home_id"], 0.30, 0.32,
                                                    observed=TIP + timedelta(minutes=30)),
                                              price(2, "kalshi", "moneyline", GAME["home_id"], 0.50, 0.52)])
        for game, now in (({**GAME, "status": "live", "scheduled_at": TIP.isoformat()}, TIP + timedelta(minutes=40)),
                          ({**GAME, "status": "scheduled", "scheduled_at": TIP.isoformat()}, TIP + timedelta(minutes=1))):
            likely, picks, passes = value.value_view(self.store, [game], as_of=now)
            self.assertEqual(picks, [])
            self.assertEqual(likely, [])
            self.assertEqual(passes[0]["reasons"], ["game_started"])
        before = {**GAME, "status": "scheduled", "scheduled_at": TIP.isoformat()}
        _, picks, passes = value.value_view(self.store, [before], as_of=TIP - timedelta(minutes=10))
        self.assertIn("stale_price", passes[0]["reasons"])       # the pre-game price is hours old (AUDIT-3 F8)
        self.store.insert("price_snapshots", dict(price(3, "kalshi", "moneyline", GAME["home_id"], 0.50, 0.52,
                                                        observed=TIP - timedelta(minutes=15)), instrument="I2"))
        _, picks, _ = value.value_view(self.store, [before], as_of=TIP - timedelta(minutes=10))
        self.assertEqual(len(picks), 1)

    def test_candidate_needs_edge_after_fee(self):
        self.store.insert("forecasts", [fc(1, "moneyline", GAME["home_id"], 0.62),
                                        fc(2, "moneyline", GAME["away_id"], 0.38)])
        self.store.insert("price_snapshots", [price(1, "kalshi", "moneyline", GAME["home_id"], 0.55, 0.57),
                                              price(2, "kalshi", "moneyline", GAME["away_id"], 0.42, 0.44)])
        likely, picks, passes = self.view()
        self.assertEqual(len(picks), 1)
        best = picks[0]["best"]
        self.assertAlmostEqual(best["edge"], 0.62 - 0.57 - 0.02)
        self.assertEqual(passes[0]["reasons"], ["edge_below_threshold"])
        self.assertEqual(likely[0]["forecast"]["selection"], GAME["home_id"])

    def test_zero_picks_is_valid(self):
        self.store.insert("forecasts", [fc(1, "moneyline", GAME["home_id"], 0.55)])
        self.store.insert("price_snapshots", price(1, "kalshi", "moneyline", GAME["home_id"], 0.54, 0.56))
        _, picks, passes = self.view()
        self.assertEqual(picks, [])
        self.assertIn("edge_below_threshold", passes[0]["reasons"])

    def test_no_price_empty_book_wide_spread(self):
        self.store.insert("forecasts", [fc(1, "moneyline", GAME["home_id"], 0.80),
                                        fc(2, "total", "over", 0.70, line=220.5),
                                        fc(3, "total", "under", 0.70, line=230.5)])
        self.store.insert("price_snapshots", [price(2, "kalshi", "total", "over", None, None, line=220.5),
                                              price(3, "kalshi", "total", "over", 0.20, 0.45, line=230.5)])
        _, picks, passes = self.view()
        reasons = {p["forecast"]["forecast_id"]: p["reasons"] for p in passes}
        self.assertEqual(reasons["fc1"], ["no_price"])
        self.assertEqual(reasons["fc2"], ["empty_book"])
        self.assertIn("wide_spread", reasons["fc3"])        # under via NO side: ask 0.80, bid 0.55
        self.assertEqual(picks, [])

    def test_under_uses_no_side_and_spread_handicap(self):
        self.store.insert("forecasts", [fc(1, "total", "under", 0.60, line=226.5),
                                        fc(2, "spread", GAME["home_id"], 0.60, line=-4.5)])
        self.store.insert("price_snapshots", [price(1, "kalshi", "total", "over", 0.50, 0.52, line=226.5),
                                              price(2, "kalshi", "spread", GAME["home_id"], 0.48, 0.50, line=4.5)])
        _, picks, _ = self.view()
        asks = {p["forecast"]["forecast_id"]: p["best"]["ask"] for p in picks}
        self.assertAlmostEqual(asks["fc1"], 0.50)            # NO ask = 1 - YES bid
        self.assertAlmostEqual(asks["fc2"], 0.50)            # "wins by more than 4.5" == -4.5

    def test_under_never_matched_to_a_whole_number_no_side(self):
        # AUDIT-3 F6: NO on "more than 10" also wins at exactly 10; our "under 10" excludes that push
        f = {"market_type": "total", "selection": "under", "line": 10.0}
        p = price(1, "kalshi", "total", "over", 0.50, 0.52, line=10.0)
        self.assertEqual(value.quote_for(f, [p], GAME), [])
        self.assertEqual(len(value.quote_for(dict(f, selection="over"), [p], GAME)), 1)
        self.assertEqual(len(value.quote_for(dict(f, line=10.5), [dict(p, line=10.5)], GAME)), 1)

    def test_polymarket_other_team_is_no_side_and_fee_flagged(self):
        self.store.insert("forecasts", [fc(1, "moneyline", GAME["away_id"], 0.50)])
        self.store.insert("price_snapshots", price(1, "polymarket_us", "moneyline", GAME["home_id"], 0.55, 0.56))
        _, picks, passes = self.view()
        self.assertEqual(picks, [])                               # unknown fee blocks (AUDIT-3 F7)
        self.assertAlmostEqual(passes[0]["best"]["ask"], 0.45)
        self.assertIn("fee_unknown", passes[0]["reasons"])

    def test_prices_after_the_moment_are_ignored(self):
        self.store.insert("forecasts", [fc(1, "moneyline", GAME["home_id"], 0.52)])
        self.store.insert("price_snapshots", price(1, "kalshi", "moneyline", GAME["home_id"], 0.40, 0.42,
                                                   observed=MADE + timedelta(minutes=30)))
        _, picks, passes = self.view()                      # default moment = made_at
        self.assertEqual(passes[0]["reasons"], ["no_price"])
        _, picks, _ = self.view(as_of=MADE + timedelta(hours=1))
        self.assertEqual(len(picks), 1)

    def test_one_candidate_per_bet_and_shadow_ignored(self):
        self.store.insert("forecasts", [fc(1, "total", "under", 0.60, line=224.5), fc(2, "total", "under", 0.62, line=226.5),
                                        fc(3, "moneyline", GAME["home_id"], 0.90, role="shadow")])
        self.store.insert("price_snapshots", [price(1, "kalshi", "total", "over", 0.50, 0.52, line=224.5),
                                              price(2, "kalshi", "total", "over", 0.50, 0.52, line=226.5)])
        _, picks, passes = self.view()
        self.assertEqual([p["forecast"]["line"] for p in picks], [226.5])
        self.assertTrue(any("same_bet_other_line" in p["reasons"] for p in passes))
        self.assertFalse(any(p["forecast"]["forecast_id"] == "fc3" for p in picks + passes))

    def test_starters_unconfirmed_blocks(self):
        # AUDIT-3 F7: was a warning on a pick; a forecast that hasn't seen the starters is never a pick now
        self.store.insert("forecasts", [fc(1, "moneyline", GAME["home_id"], 0.62, missing=["home: starters unknown"])])
        self.store.insert("price_snapshots", price(1, "kalshi", "moneyline", GAME["home_id"], 0.50, 0.52))
        _, picks, passes = self.view()
        self.assertEqual(picks, [])
        self.assertIn("starters_unconfirmed", passes[0]["reasons"])

    def test_one_sided_book_and_later_forecast_never_used(self):
        self.store.insert("forecasts", [fc(1, "moneyline", GAME["home_id"], 0.62)])
        self.store.insert("price_snapshots", price(1, "kalshi", "moneyline", GAME["home_id"], None, 0.52))
        _, picks, passes = self.view()
        self.assertEqual(picks, [])
        self.assertIn("one_sided_book", passes[0]["reasons"])     # an ask with no bid (AUDIT-3 F8)
        likely, picks, passes = self.view(as_of=MADE - timedelta(hours=1))
        self.assertEqual((likely, picks, passes), ([], [], []))  # AUDIT-3 F4: the forecast came later

    def test_web_game_page_shows_only_the_newest_batch(self):
        # AUDIT-3 F30: a line the newest batch no longer forecasts stayed on the web page beside newer lines
        from ninety.web import data
        later = MADE + timedelta(hours=1)
        self.store.insert("forecasts", [fc(1, "total", "over", 0.55, line=220.5),
                                        dict(fc(2, "total", "over", 0.52, line=222.5, made=later), inputs_hash="h2")])
        self.assertEqual([f["forecast_id"] for f in data.newest_published(self.store, GAME["game_id"])], ["fc2"])

    def test_latest_forecast_per_bet_is_used(self):
        self.store.insert("forecasts", [fc(1, "moneyline", GAME["home_id"], 0.50),
                                        fc(2, "moneyline", GAME["home_id"], 0.65, made=MADE + timedelta(hours=1))])
        likely, _, _ = self.view(as_of=MADE + timedelta(hours=2))
        self.assertEqual(likely[0]["forecast"]["forecast_id"], "fc2")


if __name__ == "__main__":
    unittest.main()


class StaleBatchTest(unittest.TestCase):
    def test_only_newest_batch_lines(self):
        store = LocalStore()
        try:
            store.upsert("teams", teams.store_rows())
            base = {"run_id": "r", "game_id": "espn:nba:game:1", "league_id": "NBA", "horizon": "pregame_early",
                    "player_id": None, "push_probability": 0.0, "distribution": {}, "missing": [], "decision": "research",
                    "pass_reasons": [], "cutoff_at": "2026-10-21T15:00:00+00:00", "scheduled_at": "2026-10-22T02:00:00+00:00"}
            def row(fid, line, p, made, h, version="totals-nba-v1-a"):
                return {**base, "forecast_id": fid, "market_type": "total", "selection": "over", "line": line,
                        "probability": p, "made_at": made, "inputs_hash": h, "model_version": version,
                        "inputs": {"role": "published", "model_status": "champion"}}
            store.insert("model_versions", [{"version_id": v, "league_id": "NBA", "kind": "totals", "params": {},
                                             "status": "champion"} for v in ("totals-nba-v1-a", "totals-nba-v1-b")])
            store.insert("forecasts", [row("f1", 233.5, 0.45, "2026-10-21T14:00:00+00:00", "old"),
                                       row("f2", 221.5, 0.50, "2026-10-21T18:00:00+00:00", "new", "totals-nba-v1-b")])
            got = value.latest_published(store, ["espn:nba:game:1"])
            self.assertEqual([r["forecast_id"] for r in got], ["f2"])          # stale 233.5 line from the old run dropped
        finally:
            store.close()
