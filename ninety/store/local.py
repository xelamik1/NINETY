"""SQLite mirror of the Supabase brain, for tests and offline work.

Tables and write rules are generated from schema.sql, so this mirror and the real
database stay in step. JSON columns are stored as text; timestamps are stored as
UTC ISO strings so they sort correctly.
"""
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from .base import Store, StoreError, utc_now
from .schema import seed_leagues, tables


def _utc(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()


class LocalStore(Store):
    backend = "local"

    def __init__(self, path=":memory:"):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=15, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        if path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
        for spec in tables().values():
            columns = ", ".join(f'"{c}"' for c in spec.columns)
            pk = ", ".join(f'"{c}"' for c in spec.primary_key)
            self.db.execute(f'CREATE TABLE IF NOT EXISTS "{spec.name}" ({columns}, PRIMARY KEY ({pk}))')
            if spec.rule == "append_only":
                for op in ("UPDATE", "DELETE"):
                    self.db.execute(f'CREATE TRIGGER IF NOT EXISTS "{spec.name}_no_{op.lower()}" BEFORE {op} '
                                    f'ON "{spec.name}" BEGIN SELECT RAISE(ABORT, \'append-only\'); END')
            elif spec.rule == "limited_update":
                self.db.execute(f'CREATE TRIGGER IF NOT EXISTS "{spec.name}_no_delete" BEFORE DELETE '
                                f'ON "{spec.name}" BEGIN SELECT RAISE(ABORT, \'no delete\'); END')

        for league in seed_leagues():
            if self._get("leagues", {"league_id": league["league_id"]}) is None:
                self._insert("leagues", league)

    def close(self):
        self.db.close()

    # ---- encoding ----
    def _encode(self, table_name, row):
        spec = tables()[table_name]
        out = {}
        for column, value in row.items():
            kind = spec.types[column]
            if value is None:
                out[column] = None
            elif kind == "jsonb":
                out[column] = json.dumps(value, sort_keys=True, allow_nan=False)
            elif kind == "boolean":
                out[column] = 1 if value else 0
            elif kind == "timestamptz":
                out[column] = _utc(value)
            else:
                out[column] = value
        return out

    def _with_defaults(self, table_name, row):
        """Apply schema DEFAULTs like Postgres does for columns the caller left out."""
        spec = tables()[table_name]
        full = dict(row)
        for column, value in spec.defaults:
            if column not in full:
                full[column] = utc_now() if value == "now()" else json.loads(json.dumps(value))
        return full

    def _decode(self, table_name, record):
        spec = tables()[table_name]
        row = {}
        for column in spec.columns:
            value = record[column]
            kind = spec.types[column]
            if value is None:
                row[column] = None
            elif kind == "jsonb":
                row[column] = json.loads(value)
            elif kind == "boolean":
                row[column] = bool(value)
            else:
                row[column] = value
        return row

    def _where(self, table_name, where):
        spec = tables()[table_name]
        clauses, params = [], []
        for column, value in where.items():
            if value is None:
                clauses.append(f'"{column}" IS NULL')
                continue
            kind = spec.types[column]
            clauses.append(f'"{column}" = ?')
            params.append(_utc(value) if kind == "timestamptz" else
                          json.dumps(value, sort_keys=True) if kind == "jsonb" else
                          (1 if value else 0) if kind == "boolean" else value)
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", params

    # ---- primitives ----
    def _get(self, table_name, key):
        sql, params = self._where(table_name, key)
        record = self.db.execute(f'SELECT * FROM "{table_name}"{sql}', params).fetchone()
        return self._decode(table_name, record) if record else None

    def _insert(self, table_name, row):
        data = self._encode(table_name, self._with_defaults(table_name, row))
        columns = ", ".join(f'"{c}"' for c in data)
        marks = ", ".join("?" for _ in data)
        try:
            self.db.execute(f'INSERT INTO "{table_name}" ({columns}) VALUES ({marks})', list(data.values()))
        except sqlite3.IntegrityError as exc:
            raise StoreError(f"{table_name}: insert rejected ({exc})") from None

    def _upsert(self, table_name, row):
        spec = tables()[table_name]
        existing = self._get(table_name, {c: row[c] for c in spec.primary_key})
        data = self._encode(table_name, row if existing else self._with_defaults(table_name, row))
        if "updated_at" in spec.columns:
            data["updated_at"] = utc_now()
        columns = ", ".join(f'"{c}"' for c in data)
        marks = ", ".join("?" for _ in data)
        updates = ", ".join(f'"{c}" = excluded."{c}"' for c in data
                            if c not in spec.primary_key and c != "created_at")
        pk = ", ".join(f'"{c}"' for c in spec.primary_key)
        self.db.execute(f'INSERT INTO "{table_name}" ({columns}) VALUES ({marks}) '
                        f'ON CONFLICT ({pk}) DO UPDATE SET {updates}', list(data.values()))

    def _update(self, table_name, key, changes):
        data = self._encode(table_name, changes)
        sets = ", ".join(f'"{c}" = ?' for c in data)
        sql, params = self._where(table_name, key)
        self.db.execute(f'UPDATE "{table_name}" SET {sets}{sql}', list(data.values()) + params)

    def storage_report(self):
        """Same shape as Supabase's: whole file size, and per-table bytes from SQLite's dbstat when available."""
        page = self.db.execute("PRAGMA page_size").fetchone()[0]
        pages = self.db.execute("PRAGMA page_count").fetchone()[0]
        try:
            rows = self.db.execute("SELECT name, SUM(pgsize) FROM dbstat GROUP BY name").fetchall()
            sizes = {name: int(size) for name, size in rows if name in tables()}
        except sqlite3.DatabaseError:
            sizes = {}
        return {"database_bytes": int(page * pages), "tables": sizes}

    def _select(self, table_name, where, order_by, descending, limit, offset=0, newer_than=None, after=None):
        sql, params = self._where(table_name, where)
        if newer_than:
            sql += (" AND " if sql else " WHERE ") + f'"{newer_than[0]}" > ?'
            params.append(_utc(newer_than[1]))
        if after:
            sql += (" AND " if sql else " WHERE ") + f'"{after[0]}" > ?'
            params.append(after[1])
        columns = [order_by] if isinstance(order_by, str) else list(order_by or [])
        direction = "DESC" if descending else "ASC"
        order = (" ORDER BY " + ", ".join(f'"{c}" {direction}' for c in columns)) if columns else ""
        records = self.db.execute(f'SELECT * FROM "{table_name}"{sql}{order} LIMIT {int(limit)} OFFSET {int(offset)}',
                                  params).fetchall()
        return [self._decode(table_name, r) for r in records]
