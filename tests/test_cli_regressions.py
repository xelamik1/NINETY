"""Exercise the real command-line boundary, not only direct dispatch calls."""
import hermetic_env  # noqa: F401  (drop personal NINETY_* settings before anything reads them)
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from ninety.cli import MAX_INPUT_BYTES
from ninety.ledger import Ledger


class CliRegressions(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)/"cli.sqlite3"
        self.env = {**os.environ, "NINETY_NETWORK_ENABLED": "false"}
        self.env.pop("NINETY_SECRET_FILE", None)

    def tearDown(self):
        self.temp.cleanup()

    def run_cli(self, payload, command="job", path=None):
        return subprocess.run([sys.executable, "-m", "ninety.cli", command,
                               "--db", str(path or self.path)], input=payload,
                              capture_output=True, timeout=15, env=self.env)

    def test_nonobject_or_malformed_id_has_controlled_json_error(self):
        for payload in (b'[]', b'{"job_id":{}}', b'{"job_id":null}', b'{"job_id":[]}'):
            with self.subTest(payload=payload):
                result = self.run_cli(payload)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(json.loads(result.stdout)["error"], "invalid_request")
                self.assertEqual(result.stderr, b"")

    def test_duplicate_keys_nonfinite_and_deep_input_reject_before_database(self):
        payloads = [b'{"job_id":"one","job_id":"two"}', b'{"job_id":1e309}',
                    b'{"job_id":NaN}', b'{"job_id":'+b'['*80+b'0'+b']'*80+b'}',
                    b'{"job_id":'+b'['*1500+b'0'+b']'*1500+b'}', b'\xff']
        for payload in payloads:
            with self.subTest(payload=payload[:60]):
                result = self.run_cli(payload)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(json.loads(result.stdout)["error"], "invalid_request")
                self.assertEqual(result.stderr, b"")
                self.assertFalse(self.path.exists())

    def test_oversized_input_is_rejected(self):
        result = self.run_cli(b'{"job_id":"'+b'x'*MAX_INPUT_BYTES+b'"}')
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["error"], "invalid_request")
        self.assertFalse(self.path.exists())

    def test_storage_failure_is_sanitized(self):
        # Opening a directory as SQLite is portable and does not require chmod.
        result = self.run_cli(b'{"job_id":"one"}', path=Path(self.temp.name))
        self.assertEqual(result.returncode, 3)
        self.assertEqual(json.loads(result.stdout)["error"], "storage_unavailable")
        self.assertNotIn(self.temp.name.encode(), result.stdout+result.stderr)

    def test_job_and_health_still_work(self):
        store = Ledger(self.path)
        try:
            job_id = store.enqueue("cli-job", {"kind": "fixture"})
        finally:
            store.close()
        result = self.run_cli(json.dumps({"job_id": job_id}).encode())
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["status"], "queued")
        health = self.run_cli(b"", command="health")
        self.assertEqual(health.returncode, 0)
        body = json.loads(health.stdout)
        self.assertTrue(body["historical_player_evidence_available"])
        self.assertEqual(body["production_models"], [])


if __name__ == "__main__":
    unittest.main()
