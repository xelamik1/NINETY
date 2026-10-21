"""Storage watch (C11). Fake store sizes, temp history file."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from ninety.run import storage
from ninety.store.local import LocalStore

MB = 1024 * 1024
T0 = datetime(2026, 10, 21, 7, 0, tzinfo=timezone.utc)


class FakeStore:
    def __init__(self, size):
        self.size = size

    def storage_report(self):
        return {"database_bytes": self.size, "tables": {"player_game_logs": self.size // 2, "forecasts": self.size // 4}}


class StorageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "h.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_growth_and_days_left(self):
        first = storage.check(FakeStore(200 * MB), now=T0, history_path=self.path)
        self.assertIsNone(first["per_day"])                                  # one check: growth unknown
        self.assertIn("not known yet", storage.describe(first))
        later = storage.check(FakeStore(210 * MB), now=T0 + timedelta(days=1), history_path=self.path)
        self.assertAlmostEqual(later["per_day"] / MB, 10.0)
        self.assertAlmostEqual(later["days_left"], 29.0)
        self.assertFalse(later["warn"])
        self.assertIn("10.0 MB/day", storage.describe(later))
        full = storage.check(FakeStore(420 * MB), now=T0 + timedelta(days=2), history_path=self.path)
        self.assertTrue(full["warn"])
        self.assertIn("WARNING", storage.describe(full))

    def test_local_store_report(self):
        store = LocalStore()
        try:
            r = store.storage_report()
            self.assertGreater(r["database_bytes"], 0)
            self.assertIsInstance(r["tables"], dict)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
