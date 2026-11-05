"""Official NBA injury report (roadmap A4). Recorded PDF from 2026-03-10 5:00 PM ET, no network."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest
from ninety.features.nba import game_packet
from ninety.runlog import RunLog
from ninety.sports.nba import injury_report as ir, teams
from ninety.store.local import LocalStore

PDF = (Path(__file__).parent / "fixtures" / "nba_injury_report_2026-03-10_0500PM.pdf").read_bytes()
NOW = datetime(2026, 3, 10, 21, 5, tzinfo=timezone.utc)          # 5:05 PM ET


def fetcher(available=("2026-03-10_05_00PM",), body=PDF):
    calls = []

    def fetch(url, timeout=15):
        calls.append(url)
        if any(stamp in url for stamp in available):
            return {"status": "ok", "error_code": None, "body": body}
        return {"status": "unavailable", "error_code": "http_403", "body": None}
    fetch.calls = calls
    return fetch


class ParseTest(unittest.TestCase):
    def setUp(self):
        self.header, self.rows = ir.parse_pdf(PDF)

    def test_header_and_counts(self):
        self.assertEqual(self.header, "03/10/26 05:00 PM")
        self.assertEqual(ir.report_time(self.header), datetime(2026, 3, 10, 21, 0, tzinfo=timezone.utc))
        self.assertEqual(len(self.rows), 148)
        self.assertTrue(all(r["team"] for r in self.rows))              # team carried across page breaks

    def test_row_details(self):
        clayton = next(r for r in self.rows if r["player"] == "Clayton Jr., Walter")
        self.assertEqual((clayton["team"], clayton["status"], clayton["matchup"]),
                         ("Memphis Grizzlies", "Questionable", "MEM@PHI"))
        self.assertEqual(clayton["reason"], "Injury/Illness - Right Ankle; Sprain")
        kcp = next(r for r in self.rows if r["player"] == "Caldwell-Pope, Kentavious")
        self.assertEqual(kcp["reason"], "Injury/Illness - Right 5th Finger; Surgery Recovery")   # wrapped lines joined

    def test_not_yet_submitted(self):
        pending = [r for r in self.rows if r["player"] is None]
        self.assertEqual(len(pending), 10)
        self.assertTrue(all(r["status"] == "NOT YET SUBMITTED" for r in pending))

    def test_names_and_teams(self):
        self.assertEqual(ir.first_last("Clayton Jr., Walter"), "Walter Clayton Jr.")
        self.assertEqual(ir.first_last("Udeh, Jr., Ernest"), "Ernest Udeh Jr.")
        self.assertEqual(ir.team_id_for("LA Clippers"), "nba:team:LAC")
        self.assertEqual(ir.team_id_for("Philadelphia 76ers"), "nba:team:PHI")
        self.assertEqual(ir.team_id_for("Seattle SuperSonics"), teams.UNMATCHED)

    def test_slot_urls_newest_first(self):
        urls = ir.slot_urls(NOW, slots=3)
        self.assertTrue(urls[0][1].endswith("Injury-Report_2026-03-10_05_00PM.pdf"))
        self.assertTrue(urls[2][1].endswith("Injury-Report_2026-03-10_04_30PM.pdf"))


class PullTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", teams.store_rows())
        self.store.upsert("players", [
            {"player_id": "espn:nba:player:1", "league_id": "NBA", "name": "Walter Clayton Jr.", "last_team_id": "nba:team:MEM"},
            {"player_id": "espn:nba:player:2", "league_id": "NBA", "name": "Ja Morant", "last_team_id": "nba:team:MEM"},
            {"player_id": "espn:nba:player:3", "league_id": "NBA", "name": "Joel Embiid", "last_team_id": "nba:team:PHI"},
            {"player_id": "espn:nba:player:4", "league_id": "NBA", "name": "Ja Morant", "last_team_id": None}])

    def tearDown(self):
        self.store.close()

    def pull(self, fetch=None, now=NOW):
        with RunLog(self.store, "pull-availability", {}) as run:
            rows = ir.pull(self.store, run, now=now, fetch=fetch or fetcher())
        self.run = run
        return rows

    def test_stores_rows_with_report_time_and_matches_exact_names(self):
        rows = self.pull()
        clayton = next(r for r in rows if r["player_id"] == "espn:nba:player:1")
        self.assertEqual((clayton["status"], clayton["source"]), ("questionable", "nba_official_report"))
        self.assertEqual(clayton["source_published_at"], "2026-03-10T17:00:00-04:00")
        morant = next(r for r in rows if r["raw"].get("name_on_report") == "Morant, Ja")
        self.assertEqual(morant["player_id"], "espn:nba:player:2")      # team match beats the duplicate name
        unmatched = [r for r in rows if r["raw"].get("name_on_report") and not r["player_id"]]
        self.assertTrue(unmatched)                                       # kept, never guessed
        self.assertTrue(any("not matched" in e for e in self.run.notes))
        self.assertFalse(any("not matched" in e for e in self.run.errors))   # a note: the job isn't 'partial'

    def test_markers_and_not_submitted(self):
        rows = self.pull()
        statuses = {r["status"] for r in rows if r["player_id"] is None and not r["raw"].get("name_on_report")}
        self.assertEqual(statuses, {"team_snapshot", "not_yet_submitted"})

    def test_newest_slot_used_and_same_report_not_stored_twice(self):
        fetch = fetcher()
        self.pull(fetch=fetch, now=NOW + timedelta(minutes=20))         # 5:25 PM: 5:15 missing, 5:00 found
        self.assertEqual(sum("05_00PM" in u for u in fetch.calls), 1)
        self.assertTrue(any("05_15PM" in u for u in fetch.calls))
        before = len(self.store.select("availability", limit=1000))
        self.pull(now=NOW + timedelta(minutes=25))
        self.assertEqual(len(self.store.select("availability", limit=1000)), before)
        self.assertEqual(self.run.counts.get("official_report_unchanged"), 1)

    def test_nothing_published(self):
        self.assertEqual(self.pull(fetch=fetcher(available=())), [])
        self.assertEqual(self.run.counts["official_report_none"], 1)

    def test_not_a_pdf(self):
        self.assertEqual(self.pull(fetch=fetcher(body=b"<html>blocked</html>")), [])
        self.assertTrue(any("not a PDF" in e for e in self.run.errors))

    def test_official_beats_espn_in_packet(self):
        self.pull()
        espn_time = (NOW - timedelta(minutes=2)).isoformat()
        self.store.insert("availability", [
            {"id": "e-m", "league_id": "NBA", "team_id": "nba:team:PHI", "status": "team_snapshot",
             "source": "espn_unofficial", "observed_at": espn_time},
            {"id": "e-1", "league_id": "NBA", "team_id": "nba:team:PHI", "player_id": "espn:nba:player:3",
             "status": "day_to_day", "source": "espn_unofficial", "observed_at": espn_time}])
        game = {"game_id": "espn:nba:game:x", "league_id": "NBA", "season": "2025-26", "phase": "regular",
                "scheduled_at": (NOW + timedelta(hours=3)).isoformat(), "home_id": "nba:team:PHI",
                "away_id": "nba:team:MEM", "neutral_site": False}
        packet = game_packet(self.store, game, NOW + timedelta(minutes=1), observations=[], log_rows=[])
        embiid = next(i for i in packet["availability"]["nba:team:PHI"]["injuries"] if i["player_id"] == "espn:nba:player:3")
        self.assertEqual((embiid["status"], embiid["source"]), ("out", "nba_official_report"))
        self.assertIsNotNone(packet["availability"]["nba:team:PHI"]["official_report_at"])


if __name__ == "__main__":
    unittest.main()
