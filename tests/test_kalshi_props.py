"""Live Kalshi prop pricing (P1.7c): matching, pmf probabilities, value items. Fake Kalshi, no network."""
import unittest
from ninety.run import value
from ninety.runlog import RunLog
from ninety.sports.nba import kalshi_props, teams
from ninety.store.local import LocalStore

GAME = {"game_id": "espn:nba:game:9", "away_id": "nba:team:SAC", "home_id": "nba:team:LAC",
        "scheduled_at": "2026-10-22T02:30:00+00:00", "status": "scheduled"}


def market(ticker, title, strike, ask="0.4000", bid="0.3800"):
    return {"ticker": ticker, "event_ticker": ticker.rsplit("-", 2)[0], "title": title, "floor_strike": strike,
            "strike_type": "greater", "yes_ask_dollars": ask, "yes_ask_size_fp": "10", "yes_bid_dollars": bid,
            "yes_bid_size_fp": "10"}


MARKETS = {"KXNBAPTS": [market("KXNBAPTS-26OCT21SACLAC-SACPACHIUWA9-15", "Precious Achiuwa: 15+ points", 14.5),
                        market("KXNBAPTS-26OCT21SACLAC-LACJSMITH1-20", "John Smith: 20+ points", 19.5),
                        market("KXNBAPTS-26OCT22SACLAC-SACPACHIUWA9-15", "Precious Achiuwa: 15+ points", 14.5)]}


def fetch(url):
    series = next((s for s in kalshi_props.SERIES if f"series_ticker={s}&" in url), None)
    return {"status": "ok", "error_code": None, "body": {"markets": MARKETS.get(series, []), "cursor": ""}}


class KalshiPropsTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", teams.store_rows())
        self.store.upsert("players", [
            {"player_id": "espn:nba:player:1", "league_id": "NBA", "name": "Précious Achiuwa", "last_team_id": "nba:team:SAC"},
            {"player_id": "espn:nba:player:2", "league_id": "NBA", "name": "John Smith", "last_team_id": "nba:team:LAC"},
            {"player_id": "espn:nba:player:3", "league_id": "NBA", "name": "John Smith Jr.", "last_team_id": "nba:team:LAC"}])

    def tearDown(self):
        self.store.close()

    def test_matching(self):
        with RunLog(self.store, "value-view", {}) as run:
            quotes = kalshi_props.quotes(self.store, run, "2026-10-21", [GAME], fetch=fetch)
        self.assertEqual(len(quotes), 1)                                  # other day skipped; ambiguous Smith skipped
        q = quotes[0]
        self.assertEqual((q["player_id"], q["market_type"], q["line"], q["yes_ask"], q["no_ask"]),
                         ("espn:nba:player:1", "player_points", 14.5, 0.40, 0.62))
        self.assertEqual(run.counts["props_player_unmatched"], 1)

    def test_prob_over_and_items(self):
        f = {"game_id": GAME["game_id"], "market_type": "player_points", "player_id": "espn:nba:player:1",
             "selection": "over", "line": 12.5, "probability": 0.5, "missing": [],
             "inputs": {"model_status": "champion", "p_play": 0.9, "role": "published"},
             "distribution": {"start": 10, "probs": [0.25, 0.25, 0.25, 0.25]}}            # 10..13 equally likely
        self.assertAlmostEqual(kalshi_props.prob_over(f, 11.5), 0.5)      # DNP settles at fair price: p_play not applied
        self.assertEqual(kalshi_props.prob_over(f, 13.5), 0.0)            # trimmed tail (< 1e-6): really ~0
        capped = dict(f, distribution={"start": 13, "probs": [0.5, 0.5], "stat": "fg3m"})      # 14 = "14 or more"
        self.assertIsNone(kalshi_props.prob_over(dict(capped, distribution={**capped["distribution"], "start": 14}), 15.5))
        self.assertAlmostEqual(kalshi_props.prob_over(capped, 13.5), 0.5)     # AUDIT-3 F21: below the cap still exact
        quote = {"game_id": GAME["game_id"], "market_type": "player_points", "player_id": "espn:nba:player:1",
                 "line": 11.5, "instrument": "T", "yes_ask": 0.42, "yes_bid": 0.40, "no_ask": 0.60, "no_bid": 0.58}
        items = value.prop_items([f], [quote])
        over, under = items[0][0], items[1][0]
        self.assertAlmostEqual(over["probability"], 0.5)
        self.assertAlmostEqual(under["probability"], 0.5)
        self.assertEqual((over["line"], items[0][1][0]["ask"], items[1][1][0]["ask"]), (11.5, 0.42, 0.60))
        r = value.assess(over, items[0][1], 0.03)
        self.assertEqual(r["decision"], "value_candidate")                # 0.50 - 0.42 - fee 0.02


if __name__ == "__main__":
    unittest.main()


class ClosingRowsTest(unittest.TestCase):
    """C17: one stored main line per player x stat (mid nearest 50%), only from a real two-sided book."""
    def test_main_line_only(self):
        from datetime import datetime, timezone
        from ninety.sports.nba import kalshi_props
        def q(line, bid, ask, player="espn:nba:player:1", market="player_points", ticker=None):
            return {"game_id": "g1", "market_type": market, "player_id": player, "line": line, "venue": "kalshi",
                    "instrument": ticker or f"T-{market}-{player}-{line}", "yes_bid": bid, "yes_ask": ask,
                    "no_bid": None if ask is None else round(1 - ask, 4), "no_ask": None if bid is None else round(1 - bid, 4)}
        quotes = [q(19.5, 0.70, 0.72), q(24.5, 0.47, 0.50), q(29.5, 0.20, 0.23),
                  q(4.5, 0.45, 0.70, market="player_rebounds"),                 # spread too wide: never a closing price
                  q(5.5, None, 0.40, market="player_assists")]                 # one-sided: skipped
        rows = kalshi_props.closing_rows(quotes, datetime(2026, 10, 26, 23, 0, tzinfo=timezone.utc))
        self.assertEqual([(r["market_type"], r["line"]) for r in rows], [("player_points", 24.5)])
        self.assertEqual(rows[0]["selection"], "over")
        self.assertEqual(rows[0]["player_id"], "espn:nba:player:1")
        self.assertTrue(rows[0]["id"].startswith("price:"))
