"""market-history (H1): Kalshi history fetch (fake API, no network) + replay-vs-market judging."""
from datetime import datetime, timezone
import math
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlparse
from ninety.models.outputs import ScoreDistribution
from ninety.run import market_history
from ninety.sports.nba import kalshi_history

TIP = datetime(2026, 1, 10, 0, 30, tzinfo=timezone.utc)          # 9 Jan 19:30 US Eastern
TIP_TS = int(TIP.timestamp())
GAME = {"game_id": "espn:nba:game:1", "scheduled_at": TIP.isoformat(), "home_id": "nba:team:LAL", "away_id": "nba:team:BOS"}


def candle(end, bid, ask):
    return {"end_period_ts": end, "yes_bid": {"close": f"{bid:.4f}"}, "yes_ask": {"close": f"{ask:.4f}"}}


class FakeKalshi:
    def __init__(self):
        self.calls = []
        self.series = {
            "KXNBAGAME": [{"ticker": "KXNBAGAME-26JAN09BOSLAL-LAL", "event_ticker": "KXNBAGAME-26JAN09BOSLAL"},
                          {"ticker": "KXNBAGAME-26JAN09BOSLAL-BOS", "event_ticker": "KXNBAGAME-26JAN09BOSLAL"},
                          {"ticker": "KXNBAGAME-26JAN09MIANYK-NYK", "event_ticker": "KXNBAGAME-26JAN09MIANYK"}],   # no such game
            "KXNBATOTAL": [{"ticker": f"KXNBATOTAL-26JAN09BOSLAL-{n}", "event_ticker": "KXNBATOTAL-26JAN09BOSLAL",
                            "floor_strike": n - 0.5, "volume_fp": str(v)} for n, v in ((220, 50), (225, 900), (230, 400), (235, 5))]}

    def __call__(self, url):
        parts = urlparse(url)
        q = {k: v[0] for k, v in parse_qs(parts.query).items()}
        self.calls.append(parts.path)
        if parts.path.endswith("/historical/markets"):
            ms = self.series[q["series_ticker"]]
            if "cursor" not in q:                                   # two pages
                return {"status": "ok", "body": {"markets": ms[:1], "cursor": "next"}}
            return {"status": "ok", "body": {"markets": ms[1:], "cursor": ""}}
        ticker = parts.path.split("/")[-2]
        end = int(q["end_ts"])
        if ticker.endswith("-LAL"):
            prices = {TIP_TS - 8 * 3600: (0.55, 0.57), TIP_TS - 3600: (0.60, 0.62), TIP_TS: (0.64, 0.66), TIP_TS + 3600: (0.95, 0.97)}
        else:
            line = int(ticker.rsplit("-", 1)[1])
            prices = {TIP_TS: {225: (0.49, 0.51), 230: (0.30, 0.32), 220: (0.70, 0.72), 235: (0.10, 0.12)}[line]}
        sticks = [candle(t, b, a) for t, (b, a) in sorted(prices.items()) if t <= end]
        return {"status": "ok", "body": {"candlesticks": sticks}}


class KalshiHistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "h.json.gz"

    def tearDown(self):
        self.tmp.cleanup()

    def test_fetch_home_market_main_lines_and_resume(self):
        fake = FakeKalshi()
        get = kalshi_history.Fetcher(fetch=fake, pace=0, sleep=lambda s: None)
        got = kalshi_history.update([GAME], self.path, get=get, log=lambda *_: None)
        self.assertEqual(got["games_new"], 1)
        row = kalshi_history.load(self.path)["games"][GAME["game_id"]]
        self.assertEqual(row["moneyline"]["ticker"], "KXNBAGAME-26JAN09BOSLAL-LAL")             # YES = home wins
        self.assertEqual((row["moneyline"]["close"]["bid"], row["moneyline"]["close"]["at"]), (0.64, TIP_TS))   # not the in-game candle
        self.assertEqual(row["moneyline"]["morning"]["bid"], 0.55)                              # 8 h before tip
        self.assertEqual([t["line"] for t in row["total"]], [219.5, 224.5, 229.5, 234.5])       # top volume, all <= MAIN_LINES
        again = kalshi_history.update([GAME], self.path, get=get, log=lambda *_: None)
        self.assertEqual(again["games_new"], 0)                                                 # resumable: nothing refetched
        self.assertEqual(again["total_games"], 1)

    def test_rate_limit_retry_then_give_up(self):
        calls = []
        def limited(url):
            calls.append(url)
            return {"status": "rate_limited", "error_code": "http_429", "body": None}
        get = kalshi_history.Fetcher(fetch=limited, pace=0, sleep=lambda s: None)
        self.assertIsNone(get("/markets", series_ticker="KXNBAGAME"))
        self.assertEqual(len(calls), 5)


class JudgeTest(unittest.TestCase):
    def test_pairs_moneyline_and_main_total_line(self):
        dist = ScoreDistribution(home_mean=115.0, away_mean=110.0, total_sd=18.0, margin_sd=13.0)
        preds = {"g1": {"at": "2026-01-10T00:30:00+00:00", "season": "2025-26", "dist": dist, "total": 230, "margin": 6},
                 "g2": {"at": "2026-01-11T00:30:00+00:00", "season": "2025-26", "dist": dist, "total": 224, "margin": -3}}
        history = {"games": {
            "g1": {"moneyline": {"close": {"bid": 0.60, "ask": 0.62}, "morning": {"bid": 0.40, "ask": 0.60}},     # morning book too wide
                   "total": [{"line": 224.5, "close": {"bid": 0.49, "ask": 0.51}}, {"line": 229.5, "close": {"bid": 0.30, "ask": 0.32}}]},
            "g2": {"moneyline": {"close": {"bid": 0.55, "ask": 0.57}}, "total": [{"line": 224.0, "close": {"bid": 0.5, "ask": 0.5}}]},  # push
            "g3": {"moneyline": {"close": {"bid": 0.5, "ask": 0.5}}}}}                                             # not replayed
        out = market_history.pairs(history, preds)
        self.assertEqual(len(out["moneyline (close)"]), 2)
        self.assertNotIn("moneyline (morning)", out)
        self.assertEqual(len(out["total (close)"]), 1)                                        # g2 pushed on 224
        _, model, market = out["total (close)"][0]
        self.assertAlmostEqual(market, -math.log(0.50), places=6)                              # main line 224.5, total 230 = over
        report = market_history.judge(history, preds)
        self.assertEqual(report["moneyline (close)"]["all"]["n"], 2)
        self.assertIn("market-history for v1", market_history.describe("v1", report))
        self.assertIn("--fetch", market_history.describe("v1", {}))

    def test_unknown_version_is_refused(self):
        from ninety.store.local import LocalStore
        store = LocalStore()
        try:
            with self.assertRaises(ValueError):
                market_history.version_row(store, "totals-nope")
            with self.assertRaises(ValueError):
                market_history.version_row(store)                                              # no champion yet
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
