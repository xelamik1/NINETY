"""Static checks on the brain schema (roadmap P0.2). No database needed."""
import re
import unittest
from pathlib import Path

SCHEMA = (Path(__file__).resolve().parents[1] / "ninety" / "store" / "schema.sql").read_text(encoding="utf-8")
TABLES = ["leagues", "teams", "players", "games", "team_records", "player_game_logs", "availability",
          "price_snapshots", "results", "model_versions", "ratings", "prompt_versions", "forecasts",
          "reviews", "lessons", "experiments", "links", "runs", "ai_calls", "team_game_stats", "forecast_contexts"]
APPEND_ONLY = ["games", "team_records", "player_game_logs", "availability", "price_snapshots", "results",
               "ratings", "forecasts", "reviews", "ai_calls", "links", "team_game_stats", "forecast_contexts"]
STATUS_ONLY = ["model_versions", "prompt_versions", "lessons", "experiments", "runs"]


def array_after(marker):
    block = SCHEMA[SCHEMA.index(marker):]
    return re.findall(r"'([a-z_]+)'", block[:block.index("loop")])


class SchemaTest(unittest.TestCase):
    def test_every_table_created_once(self):
        for table in TABLES:
            self.assertEqual(len(re.findall(rf"create table if not exists public\.{table} \(", SCHEMA)), 1, table)
        self.assertEqual(len(re.findall(r"create table if not exists", SCHEMA)), len(TABLES))

    def test_rls_enabled_on_every_table(self):
        self.assertEqual(sorted(array_after("row level security")), sorted(TABLES))

    def test_evidence_and_forecasts_are_append_only(self):
        self.assertEqual(sorted(array_after("-- ---------- triggers")), sorted(APPEND_ONLY))

    def test_mutable_tables_only_change_listed_columns(self):
        for table in STATUS_ONLY:
            self.assertIn(f"before update or delete on public.{table}", SCHEMA)
        self.assertEqual(set(APPEND_ONLY) | set(STATUS_ONLY) | {"leagues", "teams", "players"}, set(TABLES))

    def test_before_slot_must_precede_game(self):
        self.assertIn("check (made_at < scheduled_at)", SCHEMA)

    def test_no_destructive_statements(self):
        code = "\n".join(line.split("--")[0] for line in SCHEMA.lower().splitlines())
        self.assertNotRegex(code, r"\bdrop\b|\btruncate\b|delete from")

    def test_probabilities_bounded(self):
        self.assertIn("probability numeric not null check (probability >= 0 and probability <= 1)", SCHEMA)


if __name__ == "__main__":
    unittest.main()
