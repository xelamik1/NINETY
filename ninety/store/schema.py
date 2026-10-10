"""Reads ninety/store/schema.sql so Python knows every table's columns and write rules.

schema.sql is the single source of truth: the Supabase database is created from it,
and the local SQLite mirror plus the write rules below are derived from it, so the
two backends cannot drift apart silently.
"""
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import json
import re

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


@dataclass(frozen=True)
class Table:
    name: str
    columns: tuple          # column names in schema order
    types: dict             # column -> postgres type word (text, jsonb, integer, ...)
    required: frozenset     # NOT NULL columns without a default
    primary_key: tuple
    rule: str               # append_only | limited_update | mutable
    mutable_columns: frozenset = frozenset()
    defaults: tuple = ()    # ((column, value-or-"now()"), ...) from DEFAULT clauses


def _strip_comments(sql):
    return "\n".join(line.split("--")[0] for line in sql.splitlines())


def _split_top_level(body):
    parts, depth, current = [], 0, []
    for char in body:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    if "".join(current).strip():
        parts.append("".join(current).strip())
    return parts


def _table_body(sql, start):
    depth = 0
    for index in range(start, len(sql)):
        if sql[index] == "(":
            depth += 1
        elif sql[index] == ")":
            depth -= 1
            if depth == 0:
                return sql[start + 1:index]
    raise ValueError("unterminated create table")


@lru_cache(maxsize=1)
def tables():
    sql = _strip_comments(SCHEMA_PATH.read_text(encoding="utf-8"))
    append_only = set()
    block = re.search(r"foreach t in array array\[(.*?)\] loop\s+execute format\('create or replace trigger", sql, re.S)
    if block:
        append_only = set(re.findall(r"'([a-z_]+)'", block.group(1)))
    limited = {name: frozenset(re.findall(r"'([a-z_]+)'", cols))
               for name, cols in re.findall(r"before update or delete on public\.(\w+)\s+for each row execute function "
                                            r"public\.only_mutable_columns\(([^)]*)\)", sql)}
    result = {}
    for match in re.finditer(r"create table if not exists public\.(\w+) \(", sql):
        name = match.group(1)
        body = _table_body(sql, match.end() - 1)
        columns, types, required, primary_key, defaults = [], {}, set(), (), []
        for part in _split_top_level(body):
            words = part.split()
            if not words:
                continue
            if words[0] == "check":
                continue
            if words[0] == "primary" and words[1] == "key":
                primary_key = tuple(c.strip() for c in part[part.index("(") + 1:part.rindex(")")].split(","))
                continue
            column, kind = words[0], words[1]
            columns.append(column)
            types[column] = kind
            lowered = part.lower()
            if "primary key" in lowered:
                primary_key = (column,)
            if "not null" in lowered and "default" not in lowered and "primary key" not in lowered:
                required.add(column)
            found = re.search(r"\bdefault\s+(now\(\)|'([^']*)'(?:::jsonb)?|true|false|-?\d+(?:\.\d+)?)", part)
            if found:
                raw = found.group(1)
                if raw == "now()":
                    value = "now()"
                elif raw in ("true", "false"):
                    value = raw == "true"
                elif raw.startswith("'"):
                    value = json.loads(found.group(2)) if kind == "jsonb" else found.group(2)
                else:
                    value = float(raw) if "." in raw or kind == "numeric" else int(raw)
                defaults.append((column, value))
        rule = "append_only" if name in append_only else "limited_update" if name in limited else "mutable"
        result[name] = Table(name, tuple(columns), types, frozenset(required), primary_key, rule,
                             limited.get(name, frozenset()), tuple(defaults))
    return result


def table(name):
    known = tables()
    if name not in known:
        raise ValueError("unknown table: " + str(name))
    return known[name]


def seed_leagues():
    """League rows seeded by schema.sql, so the local mirror matches Supabase."""
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    block = sql[sql.index("insert into public.leagues"):]
    rows = []
    for league_id, sport, name, rules in re.findall(r"\('(\w+)', '(\w+)', '((?:[^']|'')*)', '(\{[^']*\})'\)", block):
        rows.append({"league_id": league_id, "sport": sport, "name": name.replace("''", "'"), "rules": json.loads(rules)})
    return rows
