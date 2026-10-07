"""Launch only our local child API; verify endpoints/job durability; stop it.

No account/provider calls. Test token is random and never printed/stored.
"""
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen
from urllib.error import HTTPError

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
executable = root/"target/debug/ninety-api.exe"
if not executable.exists():
    executable = root/"bin/ninety-api.exe"
if not executable.exists():
    raise SystemExit("Build the local Rust executable first")
with tempfile.TemporaryDirectory() as directory:
    env = os.environ.copy()
    env["NINETY_PYTHON"] = sys.executable
    env["NINETY_DB"] = str(Path(directory)/"smoke.sqlite3")
    env["NINETY_API_TOKEN"] = secrets.token_urlsafe(32)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env["NINETY_BIND"] = f"127.0.0.1:{port}"
    process = subprocess.Popen([str(executable)], cwd=root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"

    def request(path, payload=None, auth=True):
        headers = {"Authorization": "Bearer "+env["NINETY_API_TOKEN"]} if auth else {}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode() if payload is not None else None
        with urlopen(Request(base+path, data=body, headers=headers), timeout=10) as response:
            return json.load(response)

    try:
        for attempt in range(40):
            try:
                health = request("/api/health")
                break
            except (OSError, HTTPError):
                time.sleep(.1)
        else:
            raise AssertionError("API did not start")
        assert health["fixture_only"] is True
        try:
            request("/api/receipts", auth=False)
        except HTTPError as exc:
            assert exc.code == 401
        else:
            raise AssertionError("Unauthenticated API request accepted")
        from ninety.examples import fixture
        payload = {"idempotency_key": "smoke", "packet": fixture()}
        job = request("/api/jobs", payload)
        assert request("/api/jobs", payload) == job
        subprocess.run([sys.executable, "-m", "ninety.cli", "worker-once"], cwd=root, env=env,
                       check=True, capture_output=True, timeout=20)
        status = request("/api/jobs/"+job["job_id"])
        assert status["status"] == "complete"
        receipts = request("/api/receipts")
        assert len(receipts) == 1
        detail = request("/api/receipts/"+receipts[0]["id"])
        assert detail["forecast"]["artifact"]["kind"] == "synthetic_fixture"
        assert all(d["decision"]["real_money_ready"] is False for d in detail["decisions"])
        print(json.dumps({"http_smoke": "passed", "checks": ["authenticated_health", "unauthorized_rejected",
                          "idempotent_enqueue", "separate_worker", "saved_job_status", "receipt_detail", "research_gates"]}))
    finally:
        process.terminate()
        process.wait(timeout=10)
