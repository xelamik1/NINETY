"""Kalshi NBA snapshots (roadmap P1.6). Recorded market samples, no network."""
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import unittest
from ninety.runlog import RunLog
from ninety.sports.nba import kalshi, teams
from ninety.store.local import LocalStore

MARKETS = json.loads((Path(__file__).parent / "fixtures" / "kalshi_nba_markets_2026-10-10.json").read_text(encoding="utf-8"))
NOW = datetime(2026, 10, 10, 15, 0, tzinfo=timezone.utc)
GAMES = [
    {"game_id": "espn:nba:game:401898720", "scheduled_at": "2026-10-11T02:30:00+00:00",   # 10:30 PM ET on the 10th
     "away_id": "nba:team:SAS", "home_id": "nba:team:PHX", "status": "scheduled"},
    {"game_id": "espn:nba:game:401902645", "scheduled_at": "2026-10-10T22:30:00+00:00",
     "away_id": "nba:team:LAC", "home_id": "nba:team:TOR", "status": "scheduled"},
]


def market(series, ticker_part):
    return copy.deepcopy(next(m for m in MARKETS[series] if ticker_part in m["ticker"]))


def fetcher(pages=None, status="ok"):
    """Serves the recorded markets per series; `pages` splits KXNBAGAME into two cursor pages."""
    calls = []

    def fetch(url):
        calls.append(url)
        if status != "ok":
            return {"status": status, "error_code": "http_429", "body": None}
        series = next(s for s in kalshi.SERIES if f"series_ticker={s}&" in url)
        items = MARKETS[series]
        if pages and series == "KXNBAGAME":
            first = "cursor=" not in url
            return {"status": "ok", "error_code": None,
                    "body": {"markets": items[:3] if first else items[3:], "cursor": "abc" if first else ""}}
        return {"status": "ok", "error_code": None, "body": {"markets": copy.deepcopy(items), "cursor": ""}}
    fetch.calls = calls
    return fetch


class TickerTest(unittest.TestCase):
    def test_parse_event(self):
        event = kalshi.parse_event("KXNBAGAME-26OCT16DENLAL")
        self.assertEqual(event, {"series": "KXNBAGAME", "date": "2026-10-16",
                                 "splits": [("nba:team:DEN", "nba:team:LAL")]})

    def test_bad_tickers(self):
        for bad in ("", None, "KXNBAGAME-26XYZ16DENLAL", "KXNBAGAME-26FEB30DENLAL", "KXNBAGAME-DENLAL", "nonsense"):
            self.assertIsNone(kalshi.parse_event(bad), bad)
        self.assertEqual(kalshi.parse_event("KXNBAGAME-26OCT16DENXYZ")["splits"], [])
        self.assertEqual(kalshi.parse_event("KXNBAGAME-26OCT16LALLAL")["splits"], [])


class SnapshotRowTest(unittest.TestCase):
    def row(self, m, games=GAMES):
        return kalshi.snapshot_row(m, games, NOW.isoformat())

    def test_moneyline(self):
        r = self.row(market("KXNBAGAME", "SASPHX-PHX"))
        self.assertEqual((r["match_status"], r["game_id"], r["market_type"], r["selection"], r["line"]),
                         ("matched", "espn:nba:game:401898720", "moneyline", "nba:team:PHX", None))
        self.assertAlmostEqual(r["no_bid"] + r["yes_ask"], 1.0)
        self.assertAlmostEqual(r["no_ask"] + r["yes_bid"], 1.0)

    def test_late_game_matches_on_eastern_date(self):
        # SAS @ PHX tips 02:30 UTC on the 11th = 10:30 PM ET on the 10th; Kalshi dates it the 10th.
        self.assertEqual(self.row(market("KXNBAGAME", "SASPHX-SAS"))["match_status"], "matched")

    def test_total(self):
        r = self.row(market("KXNBATOTAL", "SASPHX-243"))
        self.assertEqual((r["market_type"], r["selection"], r["line"]), ("total", "over", 242.5))
        self.assertEqual(r["rules"]["yes_means"], "total points > line")

    def test_team_total(self):
        r = self.row(market("KXNBATEAMTOTAL", "SASPHX-PHX117"))
        self.assertEqual((r["market_type"], r["selection"], r["line"]), ("team_total", "nba:team:PHX|over", 116.5))
        self.assertEqual((r["match_status"], r["rules"]["yes_means"]), ("matched", "team points > line"))
        r = self.row(market("KXNBATEAMTOTAL", "SASPHX-SAS112"))
        self.assertEqual(r["selection"], "nba:team:SAS|over")

    def test_spread(self):
        r = self.row(market("KXNBASPREAD", "SASPHX-SAS9"))
        self.assertEqual((r["market_type"], r["selection"], r["line"]), ("spread", "nba:team:SAS", 8.5))
        r = self.row(market("KXNBASPREAD", "LACTOR-TOR9"))
        self.assertEqual((r["selection"], r["game_id"]), ("nba:team:TOR", "espn:nba:game:401902645"))

    def test_no_stored_game_is_unmatched_not_forced(self):
        r = self.row(market("KXNBAGAME", "OKCSAS-OKC"))
        self.assertEqual((r["match_status"], r["game_id"], r["selection"]), ("unmatched", None, None))
        self.assertIn("no stored game", r["raw"]["match_reason"])

    def test_home_away_must_agree(self):
        flipped = [{**GAMES[0], "away_id": "nba:team:PHX", "home_id": "nba:team:SAS"}]
        self.assertEqual(self.row(market("KXNBAGAME", "SASPHX-PHX"), flipped)["match_status"], "unmatched")

    def test_wrong_date_is_unmatched(self):
        moved = [{**GAMES[0], "scheduled_at": "2026-10-12T02:30:00+00:00"}]
        self.assertEqual(self.row(market("KXNBAGAME", "SASPHX-PHX"), moved)["match_status"], "unmatched")

    def test_two_fitting_games_is_ambiguous(self):
        twice = [GAMES[0], {**GAMES[0], "game_id": "espn:nba:game:999"}]
        self.assertEqual(self.row(market("KXNBAGAME", "SASPHX-PHX"), twice)["match_status"], "ambiguous")

    def test_yes_side_not_in_game(self):
        m = market("KXNBAGAME", "SASPHX-PHX")
        m["ticker"] = "KXNBAGAME-26OCT10SASPHX-LAL"
        r = self.row(m)
        self.assertEqual((r["match_status"], r["selection"], r["game_id"]), ("unmatched", None, None))
        m["ticker"] = "KXNBAGAME-26OCT10SASPHX-PHO"    # Polymarket's spelling is not a Kalshi code
        self.assertEqual(self.row(m)["match_status"], "unmatched")

    def test_unknown_team_code(self):
        m = market("KXNBAGAME", "SASPHX-PHX")
        m["event_ticker"], m["ticker"] = "KXNBAGAME-26OCT10SASXXX", "KXNBAGAME-26OCT10SASXXX-SAS"
        r = self.row(m)
        self.assertEqual((r["match_status"], r["raw"]["match_reason"]), ("unmatched", "unknown team code"))

    def test_empty_book_side_is_null_not_zero(self):
        m = market("KXNBAGAME", "SASPHX-PHX")
        m["yes_bid_dollars"], m["yes_bid_size_fp"] = "0.0000", "0.00"
        r = self.row(m)
        self.assertIsNone(r["yes_bid"])
        self.assertIsNone(r["no_ask"])
        self.assertIsNotNone(r["yes_ask"])

    def test_fees_unknown(self):
        self.assertIsNone(self.row(market("KXNBAGAME", "SASPHX-PHX"))["fees"])


class PullTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", teams.store_rows())

    def tearDown(self):
        self.store.close()

    def pull(self, fetch, day="2026-10-10", now=NOW):
        with RunLog(self.store, "snapshot-prices", {}) as run:
            rows = kalshi.pull(self.store, run, day, GAMES, fetch=fetch, now=now)
        return run, rows

    def test_only_requested_date_and_all_series(self):
        run, rows = self.pull(fetcher())
        self.assertEqual(len(rows), 4 + 5 + 5 + 2)     # 26OCT20 markets skipped; + 2 team totals
        self.assertEqual(run.counts["prices_matched"], 16)
        self.assertEqual(len(self.store.select("price_snapshots", limit=100)), 16)

    def test_cursor_paging(self):
        fetch = fetcher(pages=True)
        _, rows = self.pull(fetch)
        self.assertEqual(sum(r["market_type"] == "moneyline" for r in rows), 4)
        self.assertTrue(any("cursor=abc" in u for u in fetch.calls))

    def test_second_snapshot_stores_only_changed_prices(self):
        self.pull(fetcher())
        run, rows = self.pull(fetcher(), now=datetime(2026, 10, 10, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(len(rows), 16)                                   # all seen ...
        self.assertEqual(len(self.store.select("price_snapshots", limit=100)), 16)   # ... none changed, none stored
        self.assertEqual(run.counts["prices_unchanged"], 16)
        moved = fetcher()
        original = MARKETS["KXNBATOTAL"][0]["yes_ask_dollars"]
        MARKETS["KXNBATOTAL"][0]["yes_ask_dollars"] = "0.9100"
        try:
            self.pull(moved, now=datetime(2026, 10, 10, 19, 0, tzinfo=timezone.utc))
        finally:
            MARKETS["KXNBATOTAL"][0]["yes_ask_dollars"] = original
        self.assertEqual(len(self.store.select("price_snapshots", limit=100)), 17)   # only the moved one

    def test_venue_failure_reported(self):
        run, rows = self.pull(fetcher(status="rate_limited"))
        self.assertEqual(rows, [])
        self.assertEqual(sum("rate_limited" in e for e in run.errors), len(kalshi.SERIES))


if __name__ == "__main__":
    unittest.main()
