"""Polymarket US NBA snapshots (roadmap P1.8). Recorded market + book, no network."""
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import unittest
from ninety.runlog import RunLog
from ninety.sports.nba import polymarket, teams
from ninety.store.local import LocalStore

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "polymarket_us_nba_lac_tor_2026-10-10.json")
                      .read_text(encoding="utf-8"))
NOW = datetime(2026, 10, 10, 15, 0, tzinfo=timezone.utc)
GAME = {"game_id": "espn:nba:game:401902645", "scheduled_at": "2026-10-10T22:30:00+00:00",
        "away_id": "nba:team:LAC", "home_id": "nba:team:TOR", "status": "scheduled"}


def fetcher(market=None, book=None, missing=False):
    calls = []
    market = market or RECORDED["market"]
    book = book or RECORDED["book"]

    def fetch(url):
        calls.append(url)
        if missing:
            return {"status": "not_found", "error_code": "http_404", "body": None}
        body = {"market": copy.deepcopy(market)} if "/market/slug/" in url else copy.deepcopy(book)
        return {"status": "ok", "error_code": None, "body": body}
    fetch.calls = calls
    return fetch


class SlugTest(unittest.TestCase):
    def test_slug_uses_polymarket_codes_and_eastern_date(self):
        self.assertEqual(polymarket.slug_for(GAME), "aec-nba-lac-tor-2026-10-10")
        late = {**GAME, "away_id": "nba:team:SAS", "home_id": "nba:team:PHX", "scheduled_at": "2026-10-11T02:30:00+00:00"}
        self.assertEqual(polymarket.slug_for(late), "aec-nba-sa-pho-2026-10-10")   # Spurs = "sa" on Polymarket


class RowTest(unittest.TestCase):
    def row(self, market=None, book=None, game=GAME):
        return polymarket.snapshot_row(market or copy.deepcopy(RECORDED["market"]),
                                       book or copy.deepcopy(RECORDED["book"]), game, NOW.isoformat())

    def test_matched_row(self):
        r = self.row()
        self.assertEqual((r["match_status"], r["game_id"], r["selection"], r["market_type"]),
                         ("matched", GAME["game_id"], "nba:team:LAC", "moneyline"))
        self.assertEqual((r["yes_bid"], r["yes_ask"]), (0.38, 0.39))
        self.assertAlmostEqual(r["no_bid"], 0.61)
        self.assertEqual(len(r["depth"]["bids"]), 5)
        self.assertEqual(r["depth"]["bids"][0]["price"], 0.38)
        self.assertIsNone(r["fees"])

    def test_wrong_teams_unmatched(self):
        r = self.row(game={**GAME, "home_id": "nba:team:NYK"})
        self.assertEqual((r["match_status"], r["game_id"], r["selection"]), ("unmatched", None, None))

    def test_flipped_home_away_unmatched(self):
        r = self.row(game={**GAME, "away_id": "nba:team:TOR", "home_id": "nba:team:LAC"})
        self.assertEqual(r["match_status"], "unmatched")
        self.assertIn("home/away", r["raw"]["match_reason"])

    def test_start_time_far_off_unmatched(self):
        r = self.row(game={**GAME, "scheduled_at": "2026-10-11T03:00:00+00:00"})
        self.assertEqual(r["match_status"], "unmatched")

    def test_unknown_team_code_unmatched(self):
        market = copy.deepcopy(RECORDED["market"])
        market["marketSides"][0]["team"]["abbreviation"] = "LAC"    # Kalshi/ESPN spelling, not Polymarket's
        self.assertEqual(self.row(market=market)["match_status"], "unmatched")

    def test_empty_book_side_is_null(self):
        book = copy.deepcopy(RECORDED["book"])
        book["marketData"]["bids"] = []
        r = self.row(book=book)
        self.assertIsNone(r["yes_bid"])
        self.assertIsNone(r["no_ask"])
        self.assertEqual(r["yes_ask"], 0.39)


class PullTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", teams.store_rows())

    def tearDown(self):
        self.store.close()

    def pull(self, fetch, games=(GAME,)):
        with RunLog(self.store, "snapshot-prices", {}) as run:
            rows = polymarket.pull(self.store, run, list(games), fetch=fetch, now=NOW)
        return run, rows

    def test_stores_snapshot(self):
        fetch = fetcher()
        run, rows = self.pull(fetch)
        self.assertEqual(run.counts, {"polymarket_matched": 1})
        self.assertEqual(len(self.store.select("price_snapshots")), 1)
        self.assertTrue(fetch.calls[1].endswith("/markets/aec-nba-lac-tor-2026-10-10/book"))

    def test_not_listed_is_counted_not_stored(self):
        run, rows = self.pull(fetcher(missing=True))
        self.assertEqual(run.counts, {"polymarket_not_listed": 1})
        self.assertEqual(run.errors, [])
        self.assertEqual(self.store.select("price_snapshots"), [])

    def test_final_games_skipped(self):
        fetch = fetcher()
        self.pull(fetch, games=[{**GAME, "status": "final"}])
        self.assertEqual(fetch.calls, [])


if __name__ == "__main__":
    unittest.main()
