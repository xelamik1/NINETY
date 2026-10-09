"""Default transport deadlines exercised with loopback fixtures, never providers."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from ninety.http_transport import MAX_BODY, MAX_OUTPUT, fetch_public_bytes
import ninety.http_transport as transport_module
from ninety.providers import fetch_json


class FixtureServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests.append(self.path)
        try:
            if self.path == "/slow-headers":
                time.sleep(2)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/fast")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/missing":
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = (b"x" * (MAX_BODY + 1) if self.path == "/too-large"
                    else b'{"value":1e309}' if self.path == "/nonfinite"
                    else b'{"value":1,"value":2}' if self.path == "/duplicate"
                    else b'{"score":0,"missing":null,"padding":"abcdefghijklmnopqrstuvwxyz"}')
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.path == "/trickle":
                for byte in body:
                    self.wfile.write(bytes((byte,)))
                    self.wfile.flush()
                    time.sleep(0.05)  # Frequent bytes defeat a per-socket timeout.
            else:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass  # Expected when the deadline kills the transport helper.


class WholeRequestDeadline(unittest.TestCase):
    def setUp(self):
        self.server = FixtureServer(("127.0.0.1", 0), Handler)
        self.server.requests = []
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:"+str(self.server.server_address[1])

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=1)

    def deadline_case(self, path):
        processes = []
        actual_popen = subprocess.Popen
        def popen(*args, **kwargs):
            result = actual_popen(*args, **kwargs)
            processes.append(result)
            return result
        started = time.monotonic()
        with patch("ninety.http_transport.subprocess.Popen", side_effect=popen) as spawn:
            result = fetch_json(self.url+path, timeout=0.6)
        elapsed = time.monotonic()-started
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["error_code"], "request_deadline_exceeded")
        self.assertIsNone(result["body"])
        self.assertLess(elapsed, 1.8)
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].poll())
        self.assertTrue(processes[0].stdin.closed)
        self.assertTrue(processes[0].stdout.closed)
        self.assertEqual(spawn.call_args.kwargs["shell"], False)
        self.assertEqual(spawn.call_args.args[0][1:3], ["-I", "-u"])
        if sys.platform == "win32":
            self.assertEqual(spawn.call_args.kwargs["creationflags"], subprocess.CREATE_NO_WINDOW)
        self.assertEqual(self.server.requests, [path])

    def test_delayed_headers_have_real_deadline_and_child_is_reaped(self):
        self.deadline_case("/slow-headers")

    def test_frequent_trickling_bytes_cannot_extend_whole_request_deadline(self):
        self.deadline_case("/trickle")

    def test_worker_has_own_deadline_even_without_parent_cancellation(self):
        started = time.monotonic()
        result = subprocess.run(
            [sys.executable, "-I", "-u", str(Path(transport_module.__file__).resolve()), "--worker"],
            input=json.dumps({"url": self.url+"/trickle", "timeout": 0.6}).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=3,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        self.assertEqual(result.returncode, 124)
        self.assertLess(time.monotonic()-started, 1.8)
        self.assertEqual(self.server.requests, ["/trickle"])

    def test_normal_json_remains_usable(self):
        result = fetch_json(self.url+"/fast", timeout=2)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["body"]["score"], 0)
        self.assertIsNone(result["body"]["missing"])

    def test_body_cap_enforced_inside_child_and_parent(self):
        result = fetch_json(self.url+"/too-large", timeout=2)
        self.assertEqual(result["status"], "schema_invalid")
        self.assertEqual(result["error_code"], "response_too_large")
        self.assertIsNone(result["body"])

    def test_strict_decoder_also_applies_to_default_transport(self):
        for path in ("/nonfinite", "/duplicate"):
            result = fetch_json(self.url+path, timeout=2)
            self.assertEqual(result["status"], "schema_invalid")
            self.assertEqual(result["error_code"], "invalid_json")
            self.assertIsNone(result["body"])

    def test_no_redirects_retries_or_raw_http_error_messages(self):
        for path, status, code in (("/redirect", "unavailable", "http_302"),
                                   ("/missing", "not_found", "http_404")):
            result = fetch_json(self.url+path, timeout=2)
            self.assertEqual(result["status"], status)
            self.assertEqual(result["error_code"], code)
        self.assertEqual(self.server.requests, ["/redirect", "/missing"])

    def test_unsupported_url_or_timeout_rejected_before_process_or_network(self):
        with patch("ninety.http_transport.subprocess.Popen") as spawn:
            for url, timeout in (("file:///private", 1), ("https://example.invalid", 1),
                                 (self.url+"/fast", float("inf")), (self.url+"/fast", 21),
                                 (self.url+"/fast", True)):
                result = fetch_public_bytes(url, timeout)
                self.assertEqual(result["status"], "schema_invalid")
                self.assertEqual(result["error_code"], "invalid_transport_request")
            spawn.assert_not_called()
        self.assertEqual(self.server.requests, [])


class BoundedHelperProtocol(unittest.TestCase):
    def fake(self, output):
        class Process:
            def __init__(self):
                self.stdin, self.stdout = io.BytesIO(), io.BytesIO(output)
                self.returncode = None
                self.kills = 0
                self.waits = 0
            def wait(self, timeout=None):
                self.waits += 1
                if self.returncode is None:
                    self.returncode = 0
                return self.returncode
            def poll(self):
                return self.returncode
            def kill(self):
                self.kills += 1
                self.returncode = -9
        return Process()

    def test_parent_read_cap_kills_helper_and_reaps_without_unbounded_buffer(self):
        process = self.fake(b"x"*(MAX_OUTPUT+2))
        with patch("ninety.http_transport.subprocess.Popen", return_value=process):
            result = fetch_public_bytes("https://statsapi.mlb.com/api/v1/schedule", timeout=2)
        self.assertEqual(result["error_code"], "invalid_transport_response")
        self.assertGreaterEqual(process.kills, 1)
        self.assertGreaterEqual(process.waits, 1)
        self.assertTrue(process.stdin.closed)
        self.assertTrue(process.stdout.closed)

    def test_malformed_or_unbounded_protocol_never_returns_body(self):
        for raw in (b"x"*257+b"\n", b'{}\n',
                    b'{"status":"ok","error_code":null,"body_bytes":100}\n{}',
                    b'{"status":"unavailable","error_code":null,"body_bytes":0}\n'):
            process = self.fake(raw)
            with patch("ninety.http_transport.subprocess.Popen", return_value=process):
                result = fetch_public_bytes("https://statsapi.mlb.com/api/v1/schedule", timeout=2)
            self.assertEqual(result["status"], "schema_invalid")
            self.assertEqual(result["error_code"], "invalid_transport_response")
            self.assertIsNone(result["body"])


if __name__ == "__main__":
    unittest.main()
