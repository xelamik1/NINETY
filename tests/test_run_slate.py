"""run-slate / BEFORE slot (roadmap B3 = P3.1). Synthetic history, no network."""
from datetime import datetime, timedelta
import unittest
from unittest import mock
from ninety.run import forecast
from ninety.runlog import RunLog
from ninety.store.base import StoreError
from tests.test_plugins import CUTOFF, UPCOMING, store_with_games

TIP = datetime.fromisoformat(UPCOMING["scheduled_at"])


class RunSlateTest(unittest.TestCase):
    def setUp(self):
        self.store = store_with_games()
        self.games = [dict(UPCOMING)]

    def tearDown(self):
        self.store.close()

    def run_at(self, now):
        fake_pull = lambda store, run, day, now=None, standings=True, load_teams=True, **kw: [dict(g) for g in self.games]
        with mock.patch.object(forecast.slate, "pull", fake_pull):
            with RunLog(self.store, "run-slate", {}) as run:
                rows, refused = forecast.run_slate(self.store, run, "2026-04-10", now=now)
        return run, rows, refused

    def stored(self, **where):
        return self.store.select("forecasts", where, limit=1000)

    def test_rows_published_and_shadow(self):
        run, rows, _ = self.run_at(CUTOFF)
        published_ml = [r for r in rows if r["market_type"] == "moneyline" and r["inputs"]["role"] == "published"]
        shadow_ml = [r for r in rows if r["inputs"]["role"] == "shadow"]
        self.assertEqual(len(published_ml), 2)
        self.assertAlmostEqual(sum(r["probability"] for r in published_ml), 1.0, places=5)
        self.assertEqual(len(shadow_ml), 2)
        self.assertTrue(shadow_ml[0]["model_version"].startswith("elo-"))
        self.assertEqual(len(self.stored()), len(rows))
        for r in rows:                                       # FK targets were registered
            self.assertIsNotNone(self.store.get("model_versions", {"version_id": r["model_version"]}))

    def test_rerun_same_inputs_writes_nothing(self):
        self.run_at(CUTOFF)
        first = {r["forecast_id"]: r["made_at"] for r in self.stored()}
        run, _, _ = self.run_at(CUTOFF + timedelta(minutes=2))
        self.assertEqual(run.counts.get("forecasts_new"), 0)
        after = {r["forecast_id"]: r["made_at"] for r in self.stored()}
        self.assertEqual(first, after)                       # original made_at kept

    def test_new_information_appends_rows(self):
        self.run_at(CUTOFF - timedelta(hours=1))
        before = len(self.stored())
        self.store.insert("availability", {"id": "m1", "league_id": "NBA", "team_id": UPCOMING["home_id"],
                                           "status": "team_snapshot", "source": "espn_unofficial",
                                           "observed_at": (CUTOFF - timedelta(minutes=30)).isoformat()})
        run, _, _ = self.run_at(CUTOFF)
        # C11d: an empty injury list changes the inputs but not one number -> not stored again
        self.assertEqual(run.counts.get("forecasts_new"), 0)
        self.assertGreater(run.counts["forecasts_repeat_skipped"], 0)
        self.assertEqual(len(self.stored()), before)                                  # nothing replaced

    def test_confirmed_starters_are_always_stored(self):
        self.run_at(CUTOFF - timedelta(hours=1))
        before = len(self.stored())
        at = (CUTOFF - timedelta(minutes=30)).isoformat()
        for team in (UPCOMING["home_id"], UPCOMING["away_id"]):
            ids = [f"espn:nba:player:{team[-3:]}{i}" for i in range(5)]
            self.store.upsert("players", [{"player_id": p, "league_id": "NBA", "name": p} for p in ids])
            self.store.insert("availability", [{"id": f"st-{team}-{i}", "league_id": "NBA", "game_id": UPCOMING["game_id"],
                                                "player_id": ids[i], "team_id": team, "status": "starting",
                                                "source": "t", "observed_at": at, "detail": f"p{i}"} for i in range(5)])
        run, _, _ = self.run_at(CUTOFF)
        self.assertGreater(run.counts["forecasts_new"], 0)                            # settlement's late-info check needs these
        self.assertEqual(len(self.stored()), before + run.counts["forecasts_new"])

    def test_same_inputs_later_horizon_adds_nothing_and_context_stored_once(self):
        run1, rows1, _ = self.run_at(TIP - timedelta(hours=9))
        run2, rows2, _ = self.run_at(TIP - timedelta(minutes=50))          # new horizon, same information
        self.assertGreater(run1.counts["forecasts_new"], 0)
        self.assertEqual(run2.counts.get("forecasts_new", 0), 0)
        contexts = self.store.select("forecast_contexts", limit=10)
        self.assertEqual(len(contexts), 1)
        r = rows1[0]
        self.assertNotIn("availability", r["inputs"])
        self.assertEqual(r["inputs"]["context_id"], contexts[0]["context_id"])
        self.assertIn(UPCOMING["home_id"], r["inputs"]["starters_seen"])

    def test_box_score_inputs_are_fingerprinted(self):
        # AUDIT-3 F3b: a corrected box score is a different input even when the final score is the same
        base = {"history": [], "cutoff": "x", "availability": {}, "rest_days": {}}
        chosen = {"version_id": "v", "status": "champion"}
        one = dict(base, boxes={("g1", "t1"): {"pts": 100, "possessions": 98.0}})
        two = dict(base, boxes={("g1", "t1"): {"pts": 100, "possessions": 101.5}})
        self.assertNotEqual(forecast.compact_inputs(one, chosen, "published")["boxes_fingerprint"],
                            forecast.compact_inputs(two, chosen, "published")["boxes_fingerprint"])
        self.assertEqual(forecast.compact_inputs(dict(base, boxes={("g1", "t1"): None}), chosen, "published")
                         ["boxes_fingerprint"], forecast.boxes_fingerprint(dict(base, boxes={("g1", "t1"): None})))

    def test_horizon_buckets(self):
        self.assertEqual(forecast.horizon_for(timedelta(minutes=10)), "pregame_t15")
        self.assertEqual(forecast.horizon_for(timedelta(minutes=60)), "pregame_t60")
        self.assertEqual(forecast.horizon_for(timedelta(hours=3)), "pregame_t180")
        self.assertEqual(forecast.horizon_for(timedelta(hours=9)), "pregame_early")
        _, rows, _ = self.run_at(TIP - timedelta(minutes=50))
        self.assertEqual({r["horizon"] for r in rows}, {"pregame_t60"})          # horizon still recorded per row

    def test_started_game_refused(self):
        self.games = [dict(UPCOMING, status="live")]
        run, rows, refused = self.run_at(CUTOFF)
        self.assertEqual((rows, len(refused), run.counts["not_pregame"]), ([], 1, 1))
        run, rows, refused = self.run_at(TIP + timedelta(minutes=1))   # scheduled but past tip
        self.games = [dict(UPCOMING)]
        self.assertEqual(rows, [])

    def test_store_enforces_made_before_tip(self):
        _, rows, _ = self.run_at(CUTOFF)
        late = dict(rows[0], forecast_id="fc:late", made_at=(TIP + timedelta(minutes=1)).isoformat())
        with self.assertRaises(StoreError):
            self.store.insert("forecasts", late)

    def test_missing_recorded(self):
        _, rows, _ = self.run_at(CUTOFF)
        self.assertIn("home: starters unknown", rows[0]["missing"])

    def test_kalshi_lines_used_when_stored(self):
        base = {"venue": "kalshi", "league_id": "NBA", "game_id": UPCOMING["game_id"], "match_status": "matched",
                "observed_at": (CUTOFF - timedelta(hours=1)).isoformat()}
        self.store.insert("price_snapshots", [
            {**base, "id": "k1", "instrument": "KXNBATOTAL-X-231", "market_type": "total", "selection": "over",
             "line": 230.5},
            {**base, "id": "k2", "instrument": "KXNBASPREAD-X-BOS5", "market_type": "spread",
             "selection": UPCOMING["home_id"], "line": 4.5}])
        _, rows, _ = self.run_at(CUTOFF)
        totals = {r["line"] for r in rows if r["market_type"] == "total"}
        spreads = {(r["selection"], r["line"]) for r in rows if r["market_type"] == "spread"}
        self.assertEqual(totals, {230.5})
        self.assertEqual(spreads, {(UPCOMING["home_id"], -4.5)})     # "wins by more than 4.5" = -4.5
        over = next(r for r in rows if r["market_type"] == "total" and r["selection"] == "over")
        under = next(r for r in rows if r["market_type"] == "total" and r["selection"] == "under")
        self.assertAlmostEqual(over["probability"] + under["probability"], 1.0, places=5)

    def test_standard_lines_without_prices(self):
        _, rows, _ = self.run_at(CUTOFF)
        totals = sorted({r["line"] for r in rows if r["market_type"] == "total"})
        self.assertEqual(len(totals), 5)
        self.assertTrue(all(line % 1 == 0.5 for line in totals))     # half-point lines: no push


if __name__ == "__main__":
    unittest.main()
