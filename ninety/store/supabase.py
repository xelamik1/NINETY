"""Supabase (Postgres) backend over the PostgREST HTTP API.

Runs on Alex's PC or server only. The secret key comes from Settings (env or the
private secret file) and is sent in request headers; it is never logged, printed,
or put in error messages. Row Level Security blocks every other key.
"""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request
import zlib
from .base import Store, StoreError
from .schema import tables

MAX_RESPONSE = 20_000_000


def _utc_text(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()


def _filter_value(kind, value):
    if value is None:
        return "is.null"
    if kind == "boolean":
        return "eq." + ("true" if value else "false")
    if kind == "jsonb":
        return "eq." + json.dumps(value, separators=(",", ":"), sort_keys=True)
    return "eq." + str(value)


class UrllibTransport:
    """Minimal HTTPS client. Tests replace it with a fake."""

    def __init__(self, timeout=20):
        self.timeout = timeout
        self.last_wire_bytes = 0  # bytes actually downloaded (what Supabase bills as egress)

    def __call__(self, method, url, headers, body=None):
        # gzip: JSON shrinks ~5-10x on the wire; urllib does not ask for it by default
        request = urllib.request.Request(url, data=body, method=method, headers={**headers, "Accept-Encoding": "gzip"})
        self.last_wire_bytes = 0
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                data = response.read(MAX_RESPONSE + 1)
                self.last_wire_bytes = len(data)
                if response.headers.get("Content-Encoding", "").lower() == "gzip":
                    unzip = zlib.decompressobj(wbits=31)
                    data = unzip.decompress(data, MAX_RESPONSE + 1)
                if len(data) > MAX_RESPONSE:
                    return 502, b'{"message":"response too large"}'
                return response.status, data
        except urllib.error.HTTPError as exc:
            data = exc.read(65536)
            if (exc.headers or {}).get("Content-Encoding", "").lower() == "gzip":
                try:
                    data = zlib.decompressobj(wbits=31).decompress(data, 65536)
                except zlib.error:
                    data = b"{}"
            return exc.code, data
        except (urllib.error.URLError, TimeoutError, OSError):
            return 0, b'{"message":"network failure reaching Supabase"}'


class SupabaseStore(Store):
    backend = "supabase"

    def __init__(self, url, secret_key, transport=None):
        if not (isinstance(url, str) and url.startswith("https://") and url.rstrip("/").endswith(".supabase.co")):
            raise StoreError("SUPABASE_URL must be https://<project>.supabase.co")
        if not isinstance(secret_key, str) or len(secret_key) < 20:
            raise StoreError("SUPABASE_SECRET_KEY missing or malformed")
        self.base = url.rstrip("/") + "/rest/v1/"
        self._key = secret_key
        self.transport = transport or UrllibTransport()
        self.egress = {}  # table -> [requests, bytes downloaded] for this process

    def __repr__(self):
        return f"SupabaseStore(base={self.base!r})"  # never shows the key

    # ---- http ----
    def _headers(self, prefer=None):
        headers = {"apikey": self._key, "Content-Type": "application/json", "Accept": "application/json"}
        if self._key.startswith("eyJ"):  # legacy JWT service_role key also needs Authorization
            headers["Authorization"] = "Bearer " + self._key
        if prefer:
            headers["Prefer"] = prefer
        return headers

    def _call(self, method, table_name, query=None, body=None, prefer=None):
        url = self.base + table_name + ("?" + urllib.parse.urlencode(query, safe=",.()*:") if query else "")
        payload = json.dumps(body, allow_nan=False).encode() if body is not None else None
        status, data = self.transport(method, url, self._headers(prefer), payload)
        tally = self.egress.setdefault(table_name, [0, 0])
        tally[0] += 1
        tally[1] += getattr(self.transport, "last_wire_bytes", len(data or b""))
        if status == 0 or status >= 400:
            try:
                detail = json.loads(data or b"{}")
                message = detail.get("message") or detail.get("hint") or "request failed"
            except (ValueError, AttributeError):
                message = "request failed"
            message = str(message).replace(self._key, "***")[:300]
            raise StoreError(f"supabase {method} {table_name} failed ({status}): {message}")
        if not data:
            return None
        try:
            return json.loads(data)
        except ValueError:
            raise StoreError(f"supabase {method} {table_name}: invalid JSON response") from None

    def _filters(self, table_name, where):
        spec = tables()[table_name]
        return {column: _filter_value(spec.types[column], value) for column, value in where.items()}

    # ---- primitives ----
    def _get(self, table_name, key):
        query = self._filters(table_name, key)
        query["limit"] = "1"
        rows = self._call("GET", table_name, query)
        return rows[0] if rows else None

    def _insert(self, table_name, row):
        self._call("POST", table_name, body=row, prefer="return=minimal")

    def _get_many(self, table_name, column, values):
        if not values:
            return []
        quoted = ",".join('"' + str(v).replace("\\", "\\\\").replace('"', '\\"') + '"' for v in values)
        return self._call("GET", table_name, {column: f"in.({quoted})", "limit": str(len(values))}) or []

    @staticmethod
    def _by_columns(rows):
        """PostgREST bulk writes need every object in one request to have the same keys."""
        groups = {}
        for row in rows:
            groups.setdefault(tuple(sorted(row)), []).append(row)
        return groups.values()

    def _insert_many(self, table_name, rows):
        for group in self._by_columns(rows):
            self._call("POST", table_name, body=group, prefer="return=minimal")

    def _upsert_many(self, table_name, rows):
        spec = tables()[table_name]
        for group in self._by_columns(rows):
            self._call("POST", table_name, {"on_conflict": ",".join(spec.primary_key)}, body=group,
                       prefer="resolution=merge-duplicates,return=minimal")

    def _upsert(self, table_name, row):
        spec = tables()[table_name]
        self._call("POST", table_name, {"on_conflict": ",".join(spec.primary_key)}, body=row,
                   prefer="resolution=merge-duplicates,return=minimal")

    def _update(self, table_name, key, changes):
        self._call("PATCH", table_name, self._filters(table_name, key), body=changes, prefer="return=minimal")

    def storage_report(self):
        """-> {"database_bytes": int, "tables": {name: bytes}} via the storage_report() SQL function."""
        report = self._call("POST", "rpc/storage_report", body={})
        if not isinstance(report, dict) or not isinstance(report.get("database_bytes"), int):
            raise StoreError("storage_report returned an unexpected shape")
        return report

    def _select(self, table_name, where, order_by, descending, limit, offset=0, newer_than=None, after=None):
        query = self._filters(table_name, where)
        if newer_than:
            query[newer_than[0]] = "gt." + _utc_text(newer_than[1])
        if after:
            query[after[0]] = "gt." + str(after[1])
        columns = [order_by] if isinstance(order_by, str) else list(order_by or [])
        if columns:
            query["order"] = ",".join(f"{c}.{'desc' if descending else 'asc'}" for c in columns)
        query["limit"] = str(limit)
        if offset:
            query["offset"] = str(offset)
        return self._call("GET", table_name, query) or []


def open_store(settings):
    """Pick the backend from settings (NINETY_STORE=local|supabase)."""
    if settings.store_backend == "supabase":
        url = settings.secrets.get("SUPABASE_URL", "")
        store = SupabaseStore(url, settings.secrets.get("SUPABASE_SECRET_KEY", ""))
        # local copy of append-only evidence (store/cache.py), one folder per project
        store.cache_dir = str(Path(settings.local_db).parent / "cache" / ("supabase-" + hashlib.sha256(url.encode()).hexdigest()[:8]))
        return store
    from .local import LocalStore
    return LocalStore(settings.local_db)
