"""Store contract tests (roadmap P0.3). Both backends must obey the same rules."""
import json
import os
import tempfile
import unittest
from urllib.parse import parse_qsl, urlsplit
from ninety.settings import Settings
from ninety.store import StoreError, open_store
from ninety.store.local import LocalStore
from ninety.store.schema import tables
from ninety.store.supabase import SupabaseStore

URL = "https://example123.supabase.co"
KEY = "sb_secret_" + "x" * 30


class FakePostgrest:
    """Tiny in-memory PostgREST: eq/is.null filters, order, limit, upsert, patch."""

    def __init__(self):
        self.rows = {}
        self.calls = []

    def __call__(self, method, url, headers, body=None):
        self.calls.append((method, url, dict(headers)))
        assert headers["apikey"] == KEY
        parts = urlsplit(url)
        table = parts.path.rsplit("/", 1)[-1]
        query = dict(parse_qsl(parts.query))
        data = self.rows.setdefault(table, [])
        def match(row):
            for column, rule in query.items():
                if column in ("limit", "order", "on_conflict", "offset"):
                    continue
                if rule == "is.null":
                    if row.get(column) is not None:
                        return False
                elif str(row.get(column)).lower() != rule[3:].lower() and json.dumps(row.get(column), separators=(",", ":"), sort_keys=True) != rule[3:]:
                    return False
            return True
        if method == "GET":
            found = [r for r in data if match(r)]
            if "order" in query:
                for part in reversed(query["order"].split(",")):   # stable sorts, last key first
                    column, direction = part.split(".")
                    found.sort(key=lambda r: r.get(column) or "", reverse=direction == "desc")
            start = int(query.get("offset", 0))
            return 200, json.dumps(found[start:start + int(query.get("limit", 1000))]).encode()
        row = json.loads(body) if body else {}
        if method == "POST":
            keys = tables()[table].primary_key
            existing = [r for r in data if all(r.get(k) == row.get(k) for k in keys)]
            if existing:
                if "merge-duplicates" in headers.get("Prefer", ""):
                    existing[0].update(row)
                    return 201, b""
                return 409, b'{"message":"duplicate key value violates unique constraint"}'
            data.append(row)
            return 201, b""
        if method == "PATCH":
            for r in data:
                if match(r):
                    r.update(row)
            return 204, b""
        return 405, b'{"message":"method not allowed"}'


def game(**changes):
    row = {"id": "obs1", "game_id": "espn:nba:game:1", "league_id": "NBA", "scheduled_at": "2026-10-20T23:30:00Z",
           "home_id": "nba:team:BOS", "away_id": "nba:team:NYK", "status": "scheduled", "source": "espn",
           "observed_at": "2026-10-20T15:00:00Z", "raw": {"a": [1, 2]}}
    row.update(changes)
    return row


class StoreContract:
    def make(self):
        raise NotImplementedError

    def setUp(self):
        self.store = self.make()
        self.store.upsert("leagues", {"league_id": "NBA", "sport": "basketball", "name": "NBA"})
        self.store.upsert("teams", [{"team_id": "nba:team:BOS", "league_id": "NBA", "name": "Boston"},
                                    {"team_id": "nba:team:NYK", "league_id": "NBA", "name": "New York"}])

    def test_append_only_insert_is_idempotent_but_never_overwrites(self):
        self.assertEqual(self.store.insert("games", game()), 1)
        self.assertEqual(self.store.insert("games", game()), 0)
        with self.assertRaises(StoreError):
            self.store.insert("games", game(status="final"))
        with self.assertRaises(StoreError):
            self.store.update("games", {"id": "obs1"}, {"status": "final"})

    def test_latest_returns_newest_observation(self):
        self.store.insert("games", [game(), game(id="obs2", status="final", home_score=101, away_score=99,
                                                 observed_at="2026-10-21T03:00:00Z")])
        latest = self.store.latest("games", {"game_id": "espn:nba:game:1"})
        self.assertEqual((latest["status"], latest["home_score"]), ("final", 101))
        self.assertEqual(latest["raw"], {"a": [1, 2]})

    def test_limited_update_only_changes_listed_columns(self):
        self.store.insert("runs", {"run_id": "r1", "command": "x", "started_at": "2026-10-10T00:00:00Z"})
        self.store.update("runs", {"run_id": "r1"}, {"status": "ok", "counts": {"games": 3}})
        self.assertEqual(self.store.get("runs", {"run_id": "r1"})["counts"], {"games": 3})
        with self.assertRaises(StoreError):
            self.store.update("runs", {"run_id": "r1"}, {"command": "y"})

    def test_upsert_only_for_reference_tables(self):
        self.store.upsert("teams", {"team_id": "nba:team:BOS", "league_id": "NBA", "name": "Boston Celtics"})
        self.assertEqual(self.store.get("teams", {"team_id": "nba:team:BOS"})["name"], "Boston Celtics")
        with self.assertRaises(StoreError):
            self.store.upsert("games", game())

    def test_validation_rejects_bad_rows_before_sending(self):
        with self.assertRaises(StoreError):
            self.store.insert("games", game(unknown_column=1))
        with self.assertRaises(StoreError):
            self.store.insert("games", {k: v for k, v in game().items() if k != "home_id"})
        with self.assertRaises(StoreError):
            self.store.insert("games", game(home_score="101"))
        with self.assertRaises(StoreError):
            self.store.insert("games", game(observed_at="2026-10-20 15:00:00"))
        with self.assertRaises(StoreError):
            self.store.insert("games", game(raw={"bad": float("nan")}))

    def test_forecast_must_be_before_game_and_probability_bounded(self):
        base = {"forecast_id": "f1", "game_id": "espn:nba:game:1", "league_id": "NBA", "horizon": "pregame_t60",
                "market_type": "moneyline", "selection": "nba:team:BOS", "probability": 0.6,
                "model_version": "elo:test", "inputs": {}, "inputs_hash": "h", "cutoff_at": "2026-10-20T22:30:00Z",
                "made_at": "2026-10-20T22:31:00Z", "scheduled_at": "2026-10-20T23:30:00Z"}
        with self.assertRaises(StoreError):
            self.store.insert("forecasts", {**base, "made_at": "2026-10-20T23:45:00Z"})
        with self.assertRaises(StoreError):
            self.store.insert("forecasts", {**base, "probability": 1.2})

    def test_select_guards(self):
        with self.assertRaises(StoreError):
            self.store.select("games", {"nope": 1})
        with self.assertRaises(StoreError):
            self.store.select("games", limit=5000)
        with self.assertRaises(ValueError):
            self.store.select("not_a_table")


class PagingContract:
    def test_select_all_pages_without_gaps_or_overlap(self):
        rows = [{**game(), "id": f"g{i:03d}", "game_id": f"espn:nba:game:{i}",
                 "observed_at": "2026-10-09T12:00:00+00:00"} for i in range(23)]
        self.store.insert("games", rows)
        got = self.store.select_all("games", order_by="observed_at", page=5)
        self.assertEqual(sorted(r["id"] for r in got), sorted(r["id"] for r in rows))
        self.assertEqual(len(got), 23)

    def test_offset_needs_order(self):
        with self.assertRaises(StoreError):
            self.store.select("games", offset=5)
        with self.assertRaises(StoreError):
            self.store.select_all("games", order_by="nope")


class LocalStoreTest(StoreContract, PagingContract, unittest.TestCase):
    def make(self):
        return LocalStore()

    def tearDown(self):
        self.store.close()

    def test_sqlite_triggers_also_block_raw_updates(self):
        self.store.insert("games", game())
        with self.assertRaises(Exception):
            self.store.db.execute("UPDATE games SET status='final'")


class SupabaseStoreTest(StoreContract, PagingContract, unittest.TestCase):
    def make(self):
        self.fake = FakePostgrest()
        return SupabaseStore(URL, KEY, transport=self.fake)

    def test_key_sent_as_header_never_in_url_or_errors(self):
        self.store.insert("games", game())
        for method, url, headers in self.fake.calls:
            self.assertNotIn(KEY, url)
            self.assertNotIn("Authorization", headers)  # new sb_secret_ keys go in apikey only
        self.assertNotIn(KEY, repr(self.store))
        leaky = SupabaseStore(URL, KEY, transport=lambda *a: (500, json.dumps({"message": "bad " + KEY}).encode()))
        with self.assertRaises(StoreError) as caught:
            leaky.select("games")
        self.assertNotIn(KEY, str(caught.exception))

    def test_network_failure_is_a_clean_error(self):
        broken = SupabaseStore(URL, KEY, transport=lambda *a: (0, b'{"message":"network failure reaching Supabase"}'))
        with self.assertRaises(StoreError):
            broken.select("leagues")

    def test_rejects_wrong_url(self):
        with self.assertRaises(StoreError):
            SupabaseStore("http://evil.example.com", KEY)


class OpenStoreTest(unittest.TestCase):
    def test_local_default(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = Settings.load({"NINETY_LOCAL_DB": os.path.join(folder, "b.sqlite3")})
            store = open_store(settings)
            self.assertEqual(store.backend, "local")
            store.close()

    def test_supabase_requires_credentials(self):
        with self.assertRaises(ValueError):
            Settings.load({"NINETY_STORE": "supabase"})
        settings = Settings.load({"NINETY_STORE": "supabase", "SUPABASE_URL": URL, "SUPABASE_SECRET_KEY": KEY})
        self.assertEqual(open_store(settings).backend, "supabase")
        self.assertNotIn(KEY, json.dumps(settings.public()))

    def test_local_mirror_applies_schema_defaults(self):
        store = LocalStore()
        store.insert("runs", {"run_id": "r", "command": "x", "started_at": "2026-10-10T00:00:00Z"})
        row = store.get("runs", {"run_id": "r"})
        self.assertEqual((row["status"], row["counts"], row["errors"], row["cost_usd"]), ("running", {}, [], 0.0))
        self.assertIsNotNone(row["created_at"])
        store.close()


if __name__ == "__main__":
    unittest.main()
