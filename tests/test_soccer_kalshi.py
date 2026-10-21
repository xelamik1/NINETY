"""Kalshi soccer prices (roadmap P10.7). Recorded Sporting CP v LASK markets, no network."""
from datetime import datetime, timezone
import json
from pathlib import Path
import unittest
from ninety.runlog import RunLog
from ninety.sports.soccer import clubs, kalshi
from ninety.store.local import LocalStore

M = json.loads((Path(__file__).parent / "fixtures" / "kalshi_ucl_sporting_lask_2026-10-21.json").read_text(encoding="utf-8"))
NOW = datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)
SPO, ASK = "soc:team:2250", "soc:team:4411"
GAME = {"game_id": "espn:soc:game:1", "scheduled_at": "2026-10-21T19:00:00+00:00", "home_id": SPO, "away_id": ASK,
        "status": "scheduled"}


def market(series, suffix):
    return next(m for m in M[series] if m["ticker"].endswith("-" + suffix))


class ParseTest(unittest.TestCase):
    def test_home_first(self):
        e = kalshi.parse_event("KXUCLGAME-26OCT21SPOASK", "UCL")
        self.assertEqual(e, {"kind": "1x2", "date": "2026-10-21", "splits": [(SPO, ASK)]})

    def test_series_names(self):
        self.assertEqual(kalshi.series_for("LIGUE1"), {"GAME": "KXLIGUE1GAME", "TOTAL": "KXLIGUE1TOTAL",
                                                       "BTTS": "KXLIGUE1BTTS", "SPREAD": "KXLIGUE1SPREAD",
                                                       "CORNERS": "KXLIGUE1CORNERS"})

    def test_codes_are_per_competition(self):
        self.assertEqual(kalshi.parse_event("KXEPLGAME-26OCT21SPOASK", "EPL")["splits"], [])


class RowTest(unittest.TestCase):
    def row(self, m, games=(GAME,)):
        return kalshi.snapshot_row(m, "UCL", list(games), NOW.isoformat())

    def test_1x2_three_ways(self):
        sel = {self.row(market("KXUCLGAME", s))["selection"] for s in ("SPO", "ASK", "TIE")}
        self.assertEqual(sel, {SPO, ASK, "draw"})
        r = self.row(market("KXUCLGAME", "SPO"))
        self.assertEqual((r["match_status"], r["market_type"], r["game_id"]), ("matched", "1x2", GAME["game_id"]))
        self.assertEqual(r["rules"]["settles_on"], "90 minutes + stoppage time")

    def test_total_btts_spread(self):
        t = self.row(market("KXUCLTOTAL", "6"))
        self.assertEqual((t["market_type"], t["selection"], t["line"]), ("total", "over", 5.5))
        b = self.row(market("KXUCLBTTS", "BTTS"))
        self.assertEqual((b["market_type"], b["selection"]), ("btts", "btts_yes"))
        sp = self.row(market("KXUCLSPREAD", "ASK2"))
        self.assertEqual((sp["market_type"], sp["selection"], sp["line"]), ("spread", ASK, 1.5))

    def test_home_away_flipped_is_unmatched(self):
        flipped = dict(GAME, home_id=ASK, away_id=SPO)
        r = self.row(market("KXUCLGAME", "SPO"), games=[flipped])
        self.assertEqual((r["match_status"], r["game_id"]), ("unmatched", None))

    def test_wrong_date_unmatched(self):
        moved = dict(GAME, scheduled_at="2026-10-22T19:00:00+00:00")
        self.assertEqual(self.row(market("KXUCLGAME", "SPO"), games=[moved])["match_status"], "unmatched")


class CornersTickerTest(unittest.TestCase):
    def test_corners_market(self):
        m = {"ticker": "KXUCLCORNERS-26OCT21RMARBL-9", "event_ticker": "KXUCLCORNERS-26OCT21RMARBL",
             "floor_strike": 9, "strike_type": "greater_or_equal", "yes_ask_dollars": "0.7000", "yes_ask_size_fp": "5",
             "yes_bid_dollars": "0.6700", "yes_bid_size_fp": "5"}
        real, rbl = clubs.resolve_kalshi("UCL", "RMA"), clubs.resolve_kalshi("UCL", "RBL")
        game = {"game_id": "espn:soc:game:x", "home_id": real, "away_id": rbl, "scheduled_at": "2026-10-21T19:00:00+00:00"}
        row = kalshi.snapshot_row(m, "UCL", [game], "2026-10-21T12:00:00+00:00")
        self.assertEqual((row["market_type"], row["selection"], row["line"], row["match_status"]),
                         ("corners_total", "over", 8.5, "matched"))


class PullTest(unittest.TestCase):
    def test_pull_only_that_day_all_series(self):
        store = LocalStore()
        try:
            store.upsert("teams", clubs.store_rows())

            def fetch(url):
                series = next(s for s in kalshi.series_for("UCL").values() if f"series_ticker={s}&" in url)
                return {"status": "ok", "error_code": None, "body": {"markets": M.get(series, []), "cursor": ""}}
            with RunLog(store, "snapshot-prices", {}) as run:
                rows = kalshi.pull(store, run, "UCL", "2026-10-21", [GAME], fetch=fetch, now=NOW)
                none = kalshi.pull(store, run, "UCL", "2026-10-22", [GAME], fetch=fetch, now=NOW)
            self.assertEqual(len(rows), 3 + 4 + 1 + 4)
            self.assertEqual(run.counts["prices_matched"], 12)
            self.assertEqual(none, [])
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
