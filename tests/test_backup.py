"""Backups + restore drill (roadmap A9). LocalStore + temp folder, no network."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from ninety.run import backup
from ninety.store.local import LocalStore

NOW = datetime(2026, 10, 28, 6, 0, tzinfo=timezone.utc)


def game(i, created):
    return {"id": f"g{i}", "game_id": f"espn:nba:game:{i}", "league_id": "NBA", "scheduled_at": "2026-10-20T23:30:00Z",
            "home_id": "nba:team:BOS", "away_id": "nba:team:NYK", "status": "scheduled", "source": "espn",
            "observed_at": "2026-10-20T15:00:00+00:00", "created_at": created.isoformat()}


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", [{"team_id": "nba:team:BOS", "league_id": "NBA", "name": "Boston"},
                                    {"team_id": "nba:team:NYK", "league_id": "NBA", "name": "New York"}])
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "backups"

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_incremental_stores_each_row_once(self):
        self.store.insert("games", [game(i, NOW - timedelta(hours=5)) for i in range(3)])
        first = backup.backup(self.store, self.root, now=NOW)
        self.assertEqual(first["games"], {"new": 3, "rows": 3, "kind": "incremental"})
        # a row created 5 minutes before the last synced row (inside the overlap) + one created later
        self.store.insert("games", [game(3, NOW - timedelta(hours=5, minutes=5)), game(4, NOW + timedelta(minutes=30))])
        second = backup.backup(self.store, self.root, now=NOW + timedelta(hours=1))
        self.assertEqual(second["games"], {"new": 2, "rows": 5, "kind": "incremental"})          # the 3 old rows are not stored again
        third = backup.backup(self.store, self.root, now=NOW + timedelta(hours=2))
        self.assertEqual(third["games"], {"new": 0, "rows": 5, "kind": "incremental"})
        manifest = backup.load_manifest(self.root)
        self.assertEqual(len(manifest["tables"]["games"]["parts"]), 2)     # nothing new = no empty file
        orphan = self.root / "games" / "part-19990101T000000.jsonl.gz"     # left by a crashed run
        orphan.write_bytes(b"")
        backup.backup(self.store, self.root, now=NOW + timedelta(hours=3))
        self.assertFalse(orphan.exists())
        self.assertEqual(len(list((self.root / "games").glob("*.gz"))), 2)
        self.assertEqual(manifest["tables"]["teams"]["kind"], "snapshot")

    def test_snapshots_capture_changes_and_are_pruned(self):
        for k in range(backup.KEEP_SNAPSHOTS + 2):
            self.store.upsert("teams", {"team_id": "nba:team:BOS", "league_id": "NBA", "name": f"Boston {k}"})
            backup.backup(self.store, self.root, now=NOW + timedelta(days=k))
        snaps = backup.load_manifest(self.root)["tables"]["teams"]["snapshots"]
        self.assertEqual(len(snaps), backup.KEEP_SNAPSHOTS)
        self.assertEqual(len(list((self.root / "teams").glob("full-*.jsonl.gz"))), backup.KEEP_SNAPSHOTS)
        names = {r["name"] for r in backup.read_rows(self.root / snaps[-1]["file"])}
        self.assertIn(f"Boston {backup.KEEP_SNAPSHOTS + 1}", names)       # newest copy has the newest name

    def test_crash_before_manifest_never_deletes_files_it_names(self):
        # AUDIT-3 F29: old snapshots were deleted BEFORE the new manifest was saved
        from unittest import mock
        for k in range(backup.KEEP_SNAPSHOTS):
            backup.backup(self.store, self.root, now=NOW + timedelta(days=k))
        with mock.patch.object(backup, "_save_manifest", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                backup.backup(self.store, self.root, now=NOW + timedelta(days=9))
        for snap in backup.load_manifest(self.root)["tables"]["teams"]["snapshots"]:
            self.assertTrue((self.root / snap["file"]).exists())

    def test_restore_drill_round_trip(self):
        for start in range(0, 1200, 400):                                   # > one page
            self.store.insert("games", [game(i, NOW - timedelta(hours=i)) for i in range(start, start + 400)])
        backup.backup(self.store, self.root, now=NOW)
        self.store.insert("games", game(5000, NOW + timedelta(hours=1)))
        backup.backup(self.store, self.root, now=NOW + timedelta(hours=2))
        result = backup.drill(self.root, Path(self.tmp.name) / "drill.sqlite", keep=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["tables"]["games"], (1201, 1201))
        restored = LocalStore(result["path"])
        try:
            self.assertEqual(restored.get("games", {"id": "g7"}), self.store.get("games", {"id": "g7"}))
            self.assertEqual(restored.get("teams", {"team_id": "nba:team:NYK"})["name"], "New York")
        finally:
            restored.close()
        self.assertIn("restore drill OK", backup.describe_drill(result))

    def test_restore_backup_command_only_into_empty_brain(self):
        from tests.test_cli_main import run
        self.store.insert("games", [game(i, NOW - timedelta(hours=1)) for i in range(3)])
        backup.backup(self.store, self.root, now=NOW)
        code, text = run(["restore-backup", "--confirm", "--from", str(self.root)], self.store)
        self.assertNotEqual(code, 0)                                         # the source brain has rows
        self.assertEqual(len(self.store.select("games")), 3)
        empty = LocalStore()
        try:
            code, _ = run(["restore-backup", "--from", str(self.root)], empty)
            self.assertNotEqual(code, 0)                                     # --confirm required
            code, text = run(["restore-backup", "--confirm", "--from", str(self.root)], empty)
            self.assertEqual(code, 0, text)
            self.assertEqual(len(empty.select("games")), 3)
            self.assertEqual(empty.get("teams", {"team_id": "nba:team:BOS"})["name"], "Boston")
        finally:
            empty.close()

    def test_drill_catches_a_missing_part(self):
        self.store.insert("games", [game(i, NOW - timedelta(hours=1)) for i in range(3)])
        backup.backup(self.store, self.root, now=NOW)
        manifest = backup.load_manifest(self.root)
        manifest["tables"]["games"]["rows"] = 4                           # promise more than the files hold
        (self.root / "manifest.json").write_text(__import__("json").dumps(manifest), encoding="utf-8")
        result = backup.drill(self.root, Path(self.tmp.name) / "drill.sqlite")
        self.assertFalse(result["ok"])
        self.assertFalse(Path(result["path"]).exists())                  # drill copy removed by default
        self.assertIn("games 4->3", backup.describe_drill(result))


if __name__ == "__main__":
    unittest.main()
