"""Append-only canonical evidence store + independent durable job state."""
from contextlib import contextmanager
from pathlib import Path
import json
import sqlite3
import time
import uuid
from .contracts import ContractError, canonical, digest, require, identity, number


class LeaseLost(ContractError):
    """This worker no longer owns the job; it must not publish or change its state."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY);
INSERT OR IGNORE INTO schema_version VALUES (1);
CREATE TABLE IF NOT EXISTS records(
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
 sha256 TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS links(
 child TEXT REFERENCES records(id), parent TEXT REFERENCES records(id),
 PRIMARY KEY(child,parent));
-- Ascending observation time plus SQLite's implicit rowid permits a reverse
-- scan for timestamp DESC,rowid DESC without loading every raw response.
CREATE INDEX IF NOT EXISTS collection_observed_lookup ON records(
 json_extract(payload,'$.query.league'), json_extract(payload,'$.query.date'),
 json_extract(payload,'$.observed_at')) WHERE kind='collection';
CREATE INDEX IF NOT EXISTS game_observed_lookup ON records(
 json_extract(payload,'$.event_id'), json_extract(payload,'$.observed_at'))
 WHERE kind='game_detail';
CREATE INDEX IF NOT EXISTS market_observed_lookup ON records(
 json_extract(payload,'$.query.venue'), json_extract(payload,'$.query.instrument'),
 json_extract(payload,'$.observed_at')) WHERE kind='market_snapshot';
CREATE TRIGGER IF NOT EXISTS records_no_update BEFORE UPDATE ON records
 BEGIN SELECT RAISE(ABORT,'immutable record'); END;
CREATE TRIGGER IF NOT EXISTS records_no_delete BEFORE DELETE ON records
 BEGIN SELECT RAISE(ABORT,'immutable record'); END;
CREATE TRIGGER IF NOT EXISTS links_no_update BEFORE UPDATE ON links
 BEGIN SELECT RAISE(ABORT,'immutable link'); END;
CREATE TRIGGER IF NOT EXISTS links_no_delete BEFORE DELETE ON links
 BEGIN SELECT RAISE(ABORT,'immutable link'); END;
CREATE TABLE IF NOT EXISTS jobs(
 id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE, request_hash TEXT NOT NULL,
 payload TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 lease_token TEXT, lease_until REAL, result TEXT, error_code TEXT);
"""


class Ledger:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=15, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def put(self, record_id, kind, payload, parents=()):
        identity(record_id)
        identity(kind)
        require(isinstance(parents, (list, tuple)), "parent IDs must be a sequence")
        for parent in parents:
            identity(parent)
        encoded, hashed = canonical(payload), digest(payload)
        old = self.db.execute("SELECT kind, sha256 FROM records WHERE id=?", (record_id,)).fetchone()
        if old:
            require(old["kind"] == kind and old["sha256"] == hashed, "immutable ID collision")
            return record_id
        self.db.execute("INSERT INTO records(id,kind,payload,sha256) VALUES (?,?,?,?)",
                        (record_id, kind, encoded, hashed))
        for parent in parents:
            self.db.execute("INSERT INTO links VALUES (?,?)", (record_id, parent))
        return record_id

    def get(self, record_id, kind=None):
        identity(record_id)
        if kind is not None:
            identity(kind)
        row = self.db.execute("SELECT kind,payload FROM records WHERE id=?", (record_id,)).fetchone()
        require(row is not None, "record not found")
        require(kind is None or row["kind"] == kind, "wrong record kind")
        return json.loads(row["payload"])

    def list(self, kind, limit=100):
        identity(kind)
        require(type(limit) is int and 1 <= limit <= 500, "invalid page size")
        rows = self.db.execute("SELECT id,payload FROM records WHERE kind=? ORDER BY rowid DESC LIMIT ?",
                               (kind, limit)).fetchall()
        return [{"id": r["id"], "record": json.loads(r["payload"])} for r in rows]

    def enqueue(self, key, payload):
        identity(key)
        request_hash = digest(payload)
        with self.transaction():
            old = self.db.execute("SELECT * FROM jobs WHERE idempotency_key=?", (key,)).fetchone()
            if old:
                require(old["request_hash"] == request_hash, "idempotency key used for different request")
                return old["id"]
            job_id = "job:" + uuid.uuid4().hex
            self.db.execute("INSERT INTO jobs(id,idempotency_key,request_hash,payload,status) VALUES (?,?,?,?,?)",
                            (job_id, key, request_hash, canonical(payload), "queued"))
        return job_id

    def job(self, job_id):
        identity(job_id)
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        require(row is not None, "job not found")
        return {"id": row["id"], "status": row["status"], "attempts": row["attempts"],
                "result": json.loads(row["result"]) if row["result"] else None,
                "error_code": row["error_code"]}

    def claim(self, now=None, lease_seconds=120):
        now = number(time.time() if now is None else now, 0)
        lease_seconds = number(lease_seconds, 0)
        require(lease_seconds > 0, "lease must be positive")
        with self.transaction():
            # Expired jobs have bounded attempts, not infinite retry loops.
            self.db.execute("UPDATE jobs SET status='failed',error_code='attempts_exhausted' "
                            "WHERE status IN ('queued','running') AND attempts>=3 "
                            "AND (lease_until IS NULL OR lease_until<=?)", (now,))
            row = self.db.execute("SELECT * FROM jobs WHERE attempts<3 AND "
                                  "(status='queued' OR (status='running' AND lease_until<=?)) "
                                  "ORDER BY rowid LIMIT 1", (now,)).fetchone()
            if row is None:
                return None
            token = uuid.uuid4().hex
            self.db.execute("UPDATE jobs SET status='running',attempts=attempts+1,lease_token=?,lease_until=? WHERE id=?",
                            (token, now+lease_seconds, row["id"]))
            return {"id": row["id"], "token": token, "payload": json.loads(row["payload"])}

    @contextmanager
    def active_lease(self, job_id, token, now=None):
        """Commit publication and completion atomically, fencing expired workers."""
        identity(job_id)
        identity(token)
        with self.transaction():
            now = number(time.time() if now is None else now, 0)
            row = self.db.execute("SELECT status,lease_token,lease_until FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not (row is not None and row["status"] == "running" and row["lease_token"] == token
                    and row["lease_until"] > now):
                raise LeaseLost("job lease lost")
            yield

    def finish(self, job_id, token, result=None, error_code=None):
        identity(job_id)
        identity(token)
        if error_code is not None:
            identity(error_code)
        status = "failed" if error_code else "complete"
        changed = self.db.execute("UPDATE jobs SET status=?,result=?,error_code=?,lease_until=NULL "
                                  "WHERE id=? AND status='running' AND lease_token=?",
                                  (status, canonical(result) if result is not None else None,
                                   error_code, job_id, token)).rowcount
        if changed != 1:
            raise LeaseLost("job lease lost")
