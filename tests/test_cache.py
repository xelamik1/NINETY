"""Local cache of append-only rows (roadmap A7). LocalStore + temp folder, no network."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from ninety.store import cache
from ninety.store.base import StoreError
from ninety.store.local import LocalStore

NOW = datetime(2026, 10, 20, 20, 0, tzinfo=timezone.utc)


def game(i, observed="2026-10-20T15:00:00+00:00", league="NBA"):
    return {"id": f"g{i}", "game_id": f"espn:nba:game:{i}", "league_id": league, "scheduled_at": "2026-10-20T23:30:00Z",
            "home_id": "nba:team:BOS", "away_id": "nba:team:NYK", "status": "scheduled", "source": "espn",
            "observed_at": observed}


class CacheTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.tmp = tempfile.TemporaryDirectory()
        self.store.cache_dir = self.tmp.name
        self.calls = []
        real = self.store.select_all
        def spy(*a, **k):
            self.calls.append(k.get("newer_than"))
            return real(*a, **k)
        self.store.select_all = spy

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def rows(self, now=NOW, where=None):
        return cache.cached_rows(self.store, "games", where or {"league_id": "NBA"}, now=now)

    def test_first_read_full_then_only_new_rows(self):
        self.store.insert("games", [game(1), game(2, "2026-10-20T14:00:00+00:00"), game(3)])
        first = self.rows()
        self.assertEqual([r["id"] for r in first], ["g2", "g1", "g3"])          # sorted by observed_at
        self.assertIsNone(self.calls[-1])                                        # full read
        self.store.insert("games", [game(4, "2026-10-19T10:00:00+00:00")])        # late backfill of an OLD game
        second = self.rows()
        self.assertIsNotNone(self.calls[-1])                                     # incremental read
        self.assertEqual([r["id"] for r in second], ["g4", "g2", "g1", "g3"])    # still picked up, no duplicates
        self.assertEqual(self.rows(), second)

    def test_matches_plain_read(self):
        self.store.insert("games", [game(i, f"2026-10-20T1{i}:00:00+00:00") for i in range(5)])
        cached = self.rows()
        self.store.insert("games", [game(9)])
        cached = self.rows()
        plain = self.store.select_all("games", {"league_id": "NBA"}, order_by="observed_at")
        self.assertEqual(sorted(r["id"] for r in cached), sorted(r["id"] for r in plain))

    def test_bad_or_old_file_rebuilds(self):
        self.store.insert("games", [game(1)])
        self.rows()
        path = next(Path(self.tmp.name).glob("games-*.json"))
        path.write_text("{not json", encoding="utf-8")
        self.assertEqual(len(self.rows()), 1)
        self.assertIsNone(self.calls[-1])
        self.rows(now=NOW + timedelta(days=8))
        self.assertIsNone(self.calls[-1])                                        # weekly rebuild
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["table"], "games")

    def test_queries_kept_apart(self):
        self.store.insert("games", [game(1), {**game(2), "league_id": "EPL"}])
        self.assertEqual([r["id"] for r in self.rows()], ["g1"])
        self.assertEqual([r["id"] for r in self.rows(where={"league_id": "EPL"})], ["g2"])

    def test_without_cache_dir_is_plain_read_and_mutable_tables_refused(self):
        self.store.cache_dir = None
        self.store.insert("games", [game(1)])
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])
        with self.assertRaises(StoreError):
            cache.cached_rows(self.store, "teams", {})


if __name__ == "__main__":
    unittest.main()
