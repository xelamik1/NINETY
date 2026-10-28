"""One interface for the brain, whichever database sits behind it.

Every command in NINETY talks to the store through these methods only. The same
write rules are checked here before any backend sees the data, and the Postgres
triggers check them again on the server.

Write rules (from schema.sql):
- append_only tables (evidence, forecasts, reviews, ...): insert only. Re-inserting the
  exact same row is a harmless no-op; a different row under the same key is an error.
- limited_update tables (model_versions, prompt_versions, lessons, experiments, runs):
  insert, then only the listed status-like columns may change.
- mutable tables (leagues, teams, players): reference data, upsert allowed.
"""
from datetime import datetime, timezone
import json
import math
from .schema import table

MAX_ROWS_PER_CALL = 500
GET_CHUNK = 100          # keys per existence read (keeps URLs short)


class StoreError(ValueError):
    """A write or read broke the brain's rules. The message never contains secrets."""


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def _check_value(column, kind, value):
    if value is None:
        return
    if kind == "jsonb":
        try:
            json.dumps(value, allow_nan=False)
        except (TypeError, ValueError):
            raise StoreError(f"column {column} must be JSON-serialisable and finite") from None
    elif kind in ("integer",):
        if type(value) is not int:
            raise StoreError(f"column {column} must be an integer")
    elif kind == "numeric":
        if type(value) not in (int, float) or not math.isfinite(value):
            raise StoreError(f"column {column} must be a finite number")
    elif kind == "boolean":
        if type(value) is not bool:
            raise StoreError(f"column {column} must be true/false")
    elif kind in ("text", "timestamptz"):
        if not isinstance(value, str):
            raise StoreError(f"column {column} must be text")
        if kind == "timestamptz":
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                raise StoreError(f"column {column} must be an ISO timestamp") from None
            if parsed.tzinfo is None:
                raise StoreError(f"column {column} needs a timezone")


def _instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def validate_row(table_name, row):
    """Shared checks so both backends reject the same bad rows."""
    spec = table(table_name)
    if not isinstance(row, dict) or not row:
        raise StoreError("row must be a non-empty object")
    unknown = set(row) - set(spec.columns)
    if unknown:
        raise StoreError(f"unknown columns for {table_name}: {sorted(unknown)}")
    missing = [c for c in spec.required if row.get(c) is None]
    if missing:
        raise StoreError(f"missing required columns for {table_name}: {sorted(missing)}")
    for column in spec.primary_key:
        if row.get(column) in (None, ""):
            raise StoreError(f"primary key column {column} is required")
    for column, value in row.items():
        _check_value(column, spec.types[column], value)
    if table_name == "forecasts":
        for column in ("probability", "push_probability"):
            value = row.get(column)
            if value is not None and not 0 <= value <= 1:
                raise StoreError(f"{column} must be between 0 and 1")
        if _instant(row["made_at"]) >= _instant(row["scheduled_at"]):
            raise StoreError("a BEFORE-slot forecast must be made before the game starts")
    return spec


class Store:
    """Backends implement the five _primitive methods; callers use the public ones."""

    backend = "abstract"

    # ---- public API ----
    def close(self):
        """Release resources (no-op for HTTP backends)."""

    def insert(self, table_name, rows):
        """Insert one row or a list. Returns the number of rows newly written.

        Rows are checked in batches: one read finds which keys already exist, one write
        adds the new rows. The rules are the same as row-by-row: an identical re-insert is
        a no-op, a different row under an existing key is an error.
        """
        rows = [rows] if isinstance(rows, dict) else list(rows)
        if not rows:
            return 0
        if len(rows) > MAX_ROWS_PER_CALL:
            raise StoreError(f"at most {MAX_ROWS_PER_CALL} rows per call")
        spec = None
        for row in rows:
            spec = validate_row(table_name, row)
        keyed = {}
        for row in rows:
            key = tuple(row[c] for c in spec.primary_key)
            if key in keyed:
                if not self._same(spec, keyed[key], row):
                    raise StoreError(f"{table_name}: two different rows in one batch use key {key}")
                continue
            keyed[key] = row
        existing = self._existing(table_name, spec, list(keyed))
        new_rows = []
        for key, row in keyed.items():
            old = existing.get(key)
            if old is not None:
                if spec.rule == "mutable":
                    raise StoreError(f"{table_name} row exists; use upsert for reference data")
                if not self._same(spec, old, row):
                    raise StoreError(f"{table_name} is {spec.rule.replace('_', '-')}: a different row "
                                     f"already uses key {dict(zip(spec.primary_key, key))}")
                continue
            new_rows.append(row)
        if new_rows:
            self._insert_many(table_name, new_rows)
        return len(new_rows)

    def _existing(self, table_name, spec, keys):
        """key tuple -> stored row, for the keys that exist."""
        found = {}
        if len(spec.primary_key) == 1:
            column = spec.primary_key[0]
            values = [k[0] for k in keys]
            for i in range(0, len(values), GET_CHUNK):
                for row in self._get_many(table_name, column, values[i:i + GET_CHUNK]):
                    found[(row[column],)] = row
        else:
            for key in keys:
                row = self._get(table_name, dict(zip(spec.primary_key, key)))
                if row is not None:
                    found[key] = row
        return found

    def get_many(self, table_name, values):
        """Rows for many primary-key values (single-column keys only) -> {value: row}."""
        spec = table(table_name)
        if len(spec.primary_key) != 1:
            raise StoreError(f"{table_name} has a multi-column key")
        found = self._existing(table_name, spec, [(v,) for v in dict.fromkeys(values)])
        return {k[0]: row for k, row in found.items()}

    def upsert(self, table_name, rows):
        """Reference data only (leagues, teams, players)."""
        rows = [rows] if isinstance(rows, dict) else list(rows)
        if len(rows) > MAX_ROWS_PER_CALL:
            raise StoreError(f"at most {MAX_ROWS_PER_CALL} rows per call")
        for row in rows:
            spec = validate_row(table_name, row)
            if spec.rule != "mutable":
                raise StoreError(f"{table_name} cannot be upserted ({spec.rule})")
        if rows:
            self._upsert_many(table_name, rows)
        return len(rows)

    def update(self, table_name, key, changes):
        """Change status-like columns on limited_update tables."""
        spec = table(table_name)
        if spec.rule == "append_only":
            raise StoreError(f"{table_name} is append-only")
        if set(key) != set(spec.primary_key):
            raise StoreError("update needs the full primary key")
        if not changes:
            raise StoreError("nothing to update")
        if spec.rule == "limited_update" and not set(changes) <= spec.mutable_columns:
            blocked = sorted(set(changes) - spec.mutable_columns)
            raise StoreError(f"{table_name}: columns {blocked} are immutable")
        for column, value in changes.items():
            if column not in spec.types:
                raise StoreError(f"unknown column {column}")
            _check_value(column, spec.types[column], value)
        if self._get(table_name, key) is None:
            raise StoreError(f"{table_name}: no row with key {key}")
        self._update(table_name, key, changes)

    def get(self, table_name, key):
        table(table_name)
        return self._get(table_name, key)

    def select(self, table_name, where=None, order_by=None, descending=False, limit=100, offset=0, newer_than=None):
        """newer_than=(column, timestamp): only rows with column strictly after it (incremental reads)."""
        spec = table(table_name)
        where = where or {}
        self._check_newer(spec, newer_than)
        for column in list(where) + ([order_by] if order_by else []):
            if column not in spec.columns:
                raise StoreError(f"unknown column {column} in {table_name}")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise StoreError("limit must be 1-1000")
        if type(offset) is not int or offset < 0:
            raise StoreError("offset must be a non-negative integer")
        if offset and not order_by:
            raise StoreError("paging needs order_by, or pages could overlap")
        return self._select(table_name, where, order_by, descending, limit, offset, newer_than)

    def select_all(self, table_name, where=None, order_by=None, page=1000, max_rows=200_000, newer_than=None):
        """Every matching row, page by page. The primary key breaks ties so pages never overlap."""
        rows = []
        for batch in self.pages(table_name, where, order_by, page, newer_than):
            rows.extend(batch)
            if len(batch) == page and len(rows) >= max_rows:
                raise StoreError(f"{table_name}: more than {max_rows} rows; narrow the query")
        return rows

    def pages(self, table_name, where=None, order_by=None, page=1000, newer_than=None):
        """Yields every matching row one page (list) at a time, without holding them all (backups)."""
        spec = table(table_name)
        self._check_newer(spec, newer_than)
        if order_by not in spec.columns:
            raise StoreError("select_all needs a valid order_by column")
        for column in (where or {}):
            if column not in spec.columns:
                raise StoreError(f"unknown column {column} in {table_name}")
        order = [order_by] + [c for c in spec.primary_key if c != order_by]
        keyset = spec.primary_key == (order_by,)
        offset, after = 0, None
        while True:
            # ordered by a one-column primary key: ask for "keys after the last one" (an index lookup);
            # deep OFFSETs make the database re-read every earlier row and time out on big tables
            batch = self._select(table_name, where or {}, order, False, page, 0 if keyset else offset, newer_than,
                                 (order_by, after) if keyset and after is not None else None)
            if batch:
                yield batch
            if len(batch) < page:
                return
            offset += len(batch)
            after = batch[-1][order_by]

    def latest(self, table_name, where=None, order_by="observed_at"):
        rows = self.select(table_name, where, order_by=order_by, descending=True, limit=1)
        return rows[0] if rows else None

    # ---- helpers ----
    @staticmethod
    def _check_newer(spec, newer_than):
        if newer_than is None:
            return
        column, value = newer_than
        if column not in spec.columns or spec.types[column] != "timestamptz" or not value:
            raise StoreError("newer_than needs (timestamp column, timestamp)")

    @staticmethod
    def _same(spec, existing, row):
        for column, value in row.items():
            stored = existing.get(column)
            if spec.types[column] == "timestamptz" and value is not None and stored is not None:
                if _instant(value) != _instant(stored):
                    return False
            elif spec.types[column] == "numeric" and value is not None and stored is not None:
                if float(value) != float(stored):
                    return False
            elif stored != value:
                return False
        return True

    # ---- backend primitives ----
    def _get(self, table_name, key):
        raise NotImplementedError

    def _insert(self, table_name, row):
        raise NotImplementedError

    # Batch primitives. Defaults fall back to one call per row; backends override them.
    def _get_many(self, table_name, column, values):
        return [r for r in (self._get(table_name, {column: v}) for v in values) if r is not None]

    def _insert_many(self, table_name, rows):
        for row in rows:
            self._insert(table_name, row)

    def _upsert_many(self, table_name, rows):
        for row in rows:
            self._upsert(table_name, row)

    def _upsert(self, table_name, row):
        raise NotImplementedError

    def _update(self, table_name, key, changes):
        raise NotImplementedError

    def _select(self, table_name, where, order_by, descending, limit, offset=0, newer_than=None, after=None):
        raise NotImplementedError
