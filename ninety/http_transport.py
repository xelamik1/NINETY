"""Stdlib-only public HTTP transport with a killable whole-request deadline.

The worker is invoked by absolute path with isolated Python; it does not import
the project, load credentials, retry, or follow redirects. Its response protocol
and both sides of the pipe are bounded. Loopback is supported for offline tests,
not exposed through the application query contracts.
"""
import ipaddress
import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

MAX_BODY = 2_000_000
MAX_HEADER = 256
MAX_OUTPUT = MAX_BODY + MAX_HEADER + 1
MAX_REQUEST = 4096
PUBLIC_HOSTS = {"statsapi.mlb.com", "site.api.espn.com", "sports.core.api.espn.com", "external-api.kalshi.com", "gateway.polymarket.us",
                "ak-static.cms.nba.com"}   # official NBA injury report PDFs


def _valid_request(url, timeout):
    if not isinstance(url, str) or len(url) > 2048 or any(ord(c) < 32 for c in url):
        return False
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 20:
        return False
    try:
        parsed = urlsplit(url)
        if parsed.username is not None or parsed.password is not None or parsed.fragment:
            return False
        loopback = False
        try:
            loopback = ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:
            pass
        return (parsed.scheme == "https" and parsed.hostname in PUBLIC_HOSTS and parsed.port in (None, 443)
                or parsed.scheme in {"http", "https"} and loopback)
    except (ValueError, TypeError):
        return False


def _failure(code="network_failure", status="unavailable"):
    return {"status": status, "error_code": code, "body": None}


def fetch_public_bytes(url, timeout=10):
    """A socket timeout is insufficient for servers that keep trickling bytes."""
    if not _valid_request(url, timeout):
        return _failure("invalid_transport_request", "schema_invalid")
    started = time.monotonic()
    process = None
    reader = None
    output = []
    overflow = []
    try:
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        process = subprocess.Popen(
            [sys.executable, "-I", "-u", str(Path(__file__).resolve()), "--worker"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=flags, shell=False)

        def receive():
            try:
                data = process.stdout.read(MAX_OUTPUT + 1)
                if len(data) > MAX_OUTPUT:
                    overflow.append(True)
                    process.kill()
                output.append(data)
            except OSError:
                output.append(b"")

        # Read no more than the protocol limit even if the trusted helper fails.
        reader = threading.Thread(target=receive, daemon=True)
        reader.start()
        request = json.dumps({"url": url, "timeout": timeout}, separators=(",", ":")).encode("utf-8")
        if len(request) > MAX_REQUEST:
            return _failure("invalid_transport_request", "schema_invalid")
        process.stdin.write(request)
        process.stdin.close()
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            raise subprocess.TimeoutExpired(process.args, timeout)
        process.wait(timeout=remaining)
        reader.join(timeout=max(0, timeout-(time.monotonic()-started)))
        if reader.is_alive():
            raise subprocess.TimeoutExpired(process.args, timeout)
        if overflow:
            return _failure("invalid_transport_response", "schema_invalid")
        if process.returncode == 124:
            return _failure("request_deadline_exceeded")
        if process.returncode != 0 or not output:
            return _failure("transport_failure")
        raw = output[0]
        header, separator, body = raw.partition(b"\n")
        if not separator or len(header) > MAX_HEADER or len(body) > MAX_BODY:
            return _failure("invalid_transport_response", "schema_invalid")
        envelope = json.loads(header)
        if (not isinstance(envelope, dict) or set(envelope) != {"status", "error_code", "body_bytes"}
                or envelope["status"] not in {"ok", "unavailable", "not_found", "rate_limited", "schema_invalid"}
                or type(envelope["body_bytes"]) is not int or envelope["body_bytes"] != len(body)
                or envelope["error_code"] is not None and (not isinstance(envelope["error_code"], str)
                                                          or len(envelope["error_code"]) > 64)):
            return _failure("invalid_transport_response", "schema_invalid")
        if envelope["status"] != "ok":
            if body or not envelope["error_code"]:
                return _failure("invalid_transport_response", "schema_invalid")
            return _failure(envelope["error_code"], envelope["status"])
        if envelope["error_code"] is not None:
            return _failure("invalid_transport_response", "schema_invalid")
        return {"status": "ok", "error_code": None, "body": body}
    except subprocess.TimeoutExpired:
        return _failure("request_deadline_exceeded")
    except (OSError, ValueError, UnicodeError, TypeError):
        return _failure("transport_failure")
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait()
            if reader is not None:
                reader.join(timeout=1)
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    stream.close()


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _emit(status, error_code=None, body=b""):
    if len(body) > MAX_BODY:
        status, error_code, body = "schema_invalid", "response_too_large", b""
    header = json.dumps({"status": status, "error_code": error_code, "body_bytes": len(body)},
                        separators=(",", ":")).encode("ascii")
    sys.stdout.buffer.write(header + b"\n" + body)
    sys.stdout.buffer.flush()


def _worker():
    watchdog = None
    try:
        data = sys.stdin.buffer.read(MAX_REQUEST + 1)
        if len(data) > MAX_REQUEST:
            _emit("schema_invalid", "invalid_transport_request")
            return
        request = json.loads(data)
        if not isinstance(request, dict) or set(request) != {"url", "timeout"} or not _valid_request(request["url"], request["timeout"]):
            _emit("schema_invalid", "invalid_transport_request")
            return
        # This also bounds a worker whose supervising process dies unexpectedly.
        watchdog = threading.Timer(request["timeout"], lambda: os._exit(124))
        watchdog.daemon = True
        watchdog.start()
        req = Request(request["url"], headers={"Accept": "application/json", "User-Agent": "NINETY-research/0.2"})
        # Do not inherit proxy credentials or redirect requests through a proxy.
        with build_opener(ProxyHandler({}), _NoRedirect()).open(req, timeout=request["timeout"]) as response:
            body = response.read(MAX_BODY + 1)
        _emit("ok", body=body)
    except HTTPError as exc:
        status = "rate_limited" if exc.code == 429 else "not_found" if exc.code == 404 else "unavailable"
        _emit(status, "http_"+str(exc.code))
    except (URLError, TimeoutError, socket.timeout, OSError):
        _emit("unavailable", "network_failure")
    except (ValueError, UnicodeError, TypeError, KeyError):
        _emit("schema_invalid", "invalid_transport_request")
    finally:
        if watchdog is not None:
            watchdog.cancel()


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        _worker()
