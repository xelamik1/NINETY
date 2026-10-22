"""C11c: only the main lines of line markets are stored."""
import unittest
from ninety.sports import prices


class NearestLinesTest(unittest.TestCase):
    def test_keeps_nine_nearest_coin_flip(self):
        rows = [{"game_id": "g", "market_type": "total", "selection": "over", "line": 200.5 + 2 * i,
                 "yes_bid": round(0.97 - 0.03 * i, 2), "yes_ask": round(0.99 - 0.03 * i, 2)} for i in range(30)]
        rows.append({"game_id": "g", "market_type": "moneyline", "selection": "LAL", "line": None, "yes_bid": 0.6, "yes_ask": 0.61})
        kept = prices.nearest_lines(rows)
        totals = sorted(r["line"] for r in kept if r["market_type"] == "total")
        self.assertEqual(len(totals), 9)
        mids = {r["line"]: (r["yes_bid"] + r["yes_ask"]) / 2 for r in rows if r["market_type"] == "total"}
        self.assertTrue(all(abs(mids[l] - 0.5) <= 0.15 for l in totals))
        self.assertTrue(any(r["market_type"] == "moneyline" for r in kept))


if __name__ == "__main__":
    unittest.main()
