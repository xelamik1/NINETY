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
binary = "ninety-api.exe" if os.name == "nt" else "ninety-api"
executable = root/"target/debug"/binary
if not executable.exists():
    executable = root/"bin"/binary
if not executable.exists():
    raise SystemExit("Build the local Rust executable first")
with tempfile.TemporaryDirectory() as directory:
    env = os.environ.copy()
    env["NINETY_PYTHON"] = sys.executable
    env["NINETY_DB"] = str(Path(directory)/"smoke.sqlite3")
    env["NINETY_API_TOKEN"] = secrets.token_urlsafe(32)
    env["NINETY_NETWORK_ENABLED"] = "false"
    env.pop("NINETY_SECRET_FILE", None)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env["NINETY_BIND"] = f"127.0.0.1:{port}"
    process = subprocess.Popen([str(executable)], cwd=root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"

    def request(path, payload=None, auth=True, raw=None):
        headers = {"Authorization": "Bearer "+env["NINETY_API_TOKEN"]} if auth else {}
        if payload is not None or raw is not None:
            headers["Content-Type"] = "application/json"
        body = raw if raw is not None else json.dumps(payload).encode() if payload is not None else None
        with urlopen(Request(base+path, data=body, headers=headers), timeout=10) as response:
            return json.load(response)

    def rejected(path, payload=None, *, code=422, raw=None):
        try:
            request(path, payload, raw=raw)
        except HTTPError as exc:
            assert exc.code == code, (path, exc.code, code)
        else:
            raise AssertionError("Malformed/conflicting HTTP request accepted")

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
        assert health["offline_benchmark_available"] is True
        assert health["production_models"] == []
        assert request("/api/providers")["settings"]["paid_calls_enabled"] is False
        query = "/api/slate?league=MLB&date=2026-10-06"
        assert request(query)["status"] == "not_collected"
        collection_request = {"idempotency_key": "collect-smoke", "league": "MLB", "date": "2026-10-06"}
        collection_job = request("/api/collections", collection_request)
        assert request("/api/collections", collection_request) == collection_job
        subprocess.run([sys.executable, "-m", "ninety.cli", "worker-once"], cwd=root, env=env,
                       check=True, capture_output=True, timeout=20)
        assert request("/api/jobs/"+collection_job["job_id"])["status"] == "complete"
        assert request(query)["status"] == "disabled"
        assert request("/api/coverage?league=MLB&date=2026-10-06")["slate_status"] == "disabled"
        assert request("/api/games/mlb:game:100")["status"] == "not_collected"
        try:
            request("/api/game-collections", {"idempotency_key": "no-parent", "collection_id": "missing", "event_id": "mlb:game:100"})
        except HTTPError as exc:
            assert exc.code == 422
        else:
            raise AssertionError("Unknown game parent accepted")
        market_query = "/api/market?venue=polymarket_us&instrument=fixture-market"
        assert request(market_query)["status"] == "not_collected"
        market_request = {"idempotency_key": "market-smoke", "venue": "polymarket_us", "instrument": "fixture-market"}
        market_job = request("/api/market-collections", market_request)
        assert request("/api/market-collections", market_request) == market_job
        subprocess.run([sys.executable, "-m", "ninety.cli", "worker-once"], cwd=root, env=env,
                       check=True, capture_output=True, timeout=20)
        assert request("/api/jobs/"+market_job["job_id"])["status"] == "complete"
        assert request(market_query)["status"] == "disabled"
        for path in ("/api/providers", "/api/coverage?league=MLB&date=2026-10-06", "/api/games/mlb:game:100", market_query):
            try:
                request(path, auth=False)
            except HTTPError as exc:
                assert exc.code == 401
            else:
                raise AssertionError("Evidence endpoint accepted missing authentication")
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
        conflicting = fixture(game_number=2)
        rejected("/api/jobs", {"idempotency_key": "smoke", "packet": conflicting})
        rejected("/api/jobs", raw=b"{", code=400)
        rejected("/api/jobs", {"idempotency_key": "wrong-type", "packet": {}, "unexpected": True})
        rejected("/api/jobs", {"idempotency_key": "oversized", "packet": "x"*262_144}, code=413)
        rejected("/api/slate?league=NBA", code=400)
        rejected("/api/slate?league=unsupported&date=2026-10-06")
        subprocess.run([sys.executable, "-m", "ninety.cli", "worker-once"], cwd=root, env=env,
                       check=True, capture_output=True, timeout=20)
        status = request("/api/jobs/"+job["job_id"])
        assert status["status"] == "complete"
        receipts = request("/api/receipts")
        assert len(receipts) == 1
        detail = request("/api/receipts/"+receipts[0]["id"])
        assert detail["forecast"]["artifact"]["kind"] == "synthetic_fixture"
        assert all(d["decision"]["real_money_ready"] is False for d in detail["decisions"])
        bad_packet = fixture()
        bad_packet["quotes"] = [bad_packet["markets"][0]["market_id"]]
        bad_job = request("/api/jobs", {"idempotency_key": "bad-quote-container", "packet": bad_packet})
        worker = subprocess.run([sys.executable, "-m", "ninety.cli", "worker-once"], cwd=root, env=env,
                                check=True, capture_output=True, timeout=20)
        assert json.loads(worker.stdout)["status"] == "failed"
        bad_status = request("/api/jobs/"+bad_job["job_id"])
        assert bad_status["status"] == "failed"
        assert bad_status["error_code"] == "invalid_fixture_contract"
        assert request("/api/receipts") == receipts
        assert request("/api/health")["production_models"] == []
        print(json.dumps({"http_smoke": "passed", "checks": ["authenticated_health", "unauthorized_rejected",
                          "idempotent_enqueue", "separate_worker", "saved_job_status", "receipt_detail", "research_gates",
                          "provider_status", "durable_collection", "explicit_unavailable_slate", "coverage_report",
                          "saved_game_read", "invalid_parent_rejected", "durable_market_collection",
                          "conflicting_idempotency_rejected", "malformed_json_rejected", "unknown_fields_rejected",
                          "oversized_request_rejected", "invalid_query_rejected", "bad_quote_job_fails_cleanly",
                          "invalid_job_does_not_publish", "production_models_remain_disabled"]}))
    finally:
        process.terminate()
        process.wait(timeout=10)
