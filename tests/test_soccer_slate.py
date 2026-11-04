"""Soccer slate (roadmap P10.3). Recorded ESPN samples + crafted edge cases, no network."""
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import unittest
from ninety.runlog import RunLog
from ninety.sports.soccer import clubs, slate
from ninety.store.local import LocalStore

FX = Path(__file__).parent / "fixtures"
UCL = json.loads((FX / "espn_ucl_scoreboard_2026-02-25.json").read_text(encoding="utf-8"))
AET_SUMMARY = json.loads((FX / "espn_ucl_summary_gal_juv_aet.json").read_text(encoding="utf-8"))
EPL_TABLE = json.loads((FX / "espn_epl_standings_2026.json").read_text(encoding="utf-8"))
NOW = datetime(2026, 2, 26, 12, 0, tzinfo=timezone.utc)
JUV_GAME = "espn:soc:game:401858765"


def fetcher(scoreboard=UCL, summary=AET_SUMMARY, standings=EPL_TABLE, summary_status="ok"):
    calls = []

    def fetch(url):
        calls.append(url)
        if "/summary" in url:
            if summary_status != "ok":
                return {"status": summary_status, "error_code": "http_503", "body": None}
            return {"status": "ok", "error_code": None, "body": copy.deepcopy(summary)}
        body = scoreboard if "/scoreboard" in url else standings
        return {"status": "ok", "error_code": None, "body": copy.deepcopy(body)}
    fetch.calls = calls
    return fetch


class SoccerSlateTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", clubs.store_rows())

    def tearDown(self):
        self.store.close()

    def pull(self, competition="UCL", day="2026-02-25", fetch=None, standings=False):
        with RunLog(self.store, "pull-slate", {}) as run:
            games = slate.pull(self.store, run, competition, day, fetch=fetch or fetcher(), now=NOW, standings=standings)
        return run, {g["game_id"]: g for g in games}

    def test_extra_time_keeps_90_minute_score(self):
        _, games = self.pull()
        juv = games[JUV_GAME]
        self.assertEqual((juv["home_score"], juv["away_score"]), (3, 2))       # ESPN headline incl. extra time
        self.assertEqual(juv["raw"]["regulation_score"], [3, 0])               # what markets settle on
        self.assertTrue(juv["raw"]["extra_time"])

    def test_normal_games_and_draws(self):
        _, games = self.pull()
        regulars = [g for g in games.values() if not g["raw"]["extra_time"]]
        self.assertEqual(len(regulars), 3)
        draw = next(g for g in regulars if g["home_score"] == g["away_score"])
        self.assertEqual(draw["raw"]["regulation_score"], [draw["home_score"], draw["away_score"]])
        self.assertEqual(draw["status"], "final")

    def test_unknown_90_minute_score_stays_unknown(self):
        run, games = self.pull(fetch=fetcher(summary_status="unavailable"))
        self.assertIsNone(games[JUV_GAME]["raw"]["regulation_score"])
        self.assertTrue(any("90-minute score unknown" in e for e in run.errors))

    def test_clubs_outside_table_added_from_espn_ids(self):
        # since P10.13 the table lists Juventus, Atalanta and Benfica (Europa / Conference League clubs):
        # start from a store without them to keep testing the "club ESPN reports but we don't list" path
        self.store.close()
        self.store = LocalStore()
        self.store.upsert("teams", [r for r in clubs.store_rows() if r["provider_ids"]["espn"] not in ("111", "105", "1929")])
        from unittest import mock
        trimmed = {k: v for k, v in clubs.CLUBS.items() if k not in ("111", "105", "1929")}
        with mock.patch.object(clubs, "CLUBS", trimmed):
            run, games = self.pull()
        self.assertEqual(run.counts["clubs_added"], 3)                          # Juventus, Atalanta, Benfica
        juve = self.store.get("teams", {"team_id": games[JUV_GAME]["home_id"]})
        self.assertEqual((juve["name"], juve["league_id"]), ("Juventus", "UCL"))
        self.assertEqual(juve["provider_ids"]["kalshi"], {})                   # no Kalshi code guessed

    def test_penalties_and_postponed(self):
        board = copy.deepcopy(UCL)
        pens = board["events"][0]["competitions"][0]
        pens["status"]["type"]["name"] = "STATUS_FINAL_PEN"
        for t, s in zip(pens["competitors"], ("4", "3")):
            t["shootoutScore"] = s
        post = board["events"][1]["competitions"][0]
        post["status"]["type"]["name"] = "STATUS_POSTPONED"
        _, games = self.pull(fetch=fetcher(scoreboard=board))
        g0 = games["espn:soc:game:" + board["events"][0]["id"]]
        self.assertEqual(g0["raw"]["shootout"], [4, 3])
        self.assertTrue(g0["raw"]["extra_time"])
        g1 = games["espn:soc:game:" + board["events"][1]["id"]]
        self.assertEqual((g1["status"], g1["home_score"]), ("postponed", None))

    def test_scheduled_has_no_fake_score(self):
        board = copy.deepcopy(UCL)
        c = board["events"][2]["competitions"][0]
        c["status"]["type"]["name"] = "STATUS_SCHEDULED"
        for t in c["competitors"]:
            t["score"] = "0"
        _, games = self.pull(fetch=fetcher(scoreboard=board))
        g = games["espn:soc:game:" + board["events"][2]["id"]]
        self.assertEqual((g["status"], g["home_score"], g["raw"]["regulation_score"]), ("scheduled", None, None))

    def test_rerun_writes_nothing(self):
        self.pull()
        run, _ = self.pull()
        self.assertEqual(run.counts.get("games_new"), 0)

    def test_bad_club_id_reported(self):
        board = copy.deepcopy(UCL)
        board["events"][0]["competitions"][0]["competitors"][0]["team"]["id"] = "not-an-id"
        run, games = self.pull(fetch=fetcher(scoreboard=board))
        self.assertEqual(len(games), 3)
        self.assertTrue(any("unmatched club" in e for e in run.errors))

    def test_unreadable_or_unmatched_events_mark_the_day_partial(self):
        board = copy.deepcopy(UCL)
        board["events"][0]["competitions"][0]["competitors"][0]["team"]["id"] = "not-an-id"
        del board["events"][1]["competitions"]
        outcome = {}
        with RunLog(self.store, "pull-slate", {}) as run:
            slate.pull(self.store, run, "UCL", "2026-02-25", fetch=fetcher(scoreboard=board), now=NOW,
                       standings=False, outcome=outcome)
        self.assertEqual(outcome, {"scoreboard_ok": True, "skipped": 2})      # AUDIT-3 F24
        outcome = {}
        with RunLog(self.store, "pull-slate", {}) as run:
            slate.pull(self.store, run, "UCL", "2026-02-25", fetch=fetcher(), now=NOW, standings=False, outcome=outcome)
        self.assertEqual(outcome["skipped"], 0)

    def test_standings(self):
        run, _ = self.pull(competition="EPL", day="2026-10-17", fetch=fetcher(scoreboard={"events": []}), standings=True)
        self.assertEqual(run.counts["records_new"], 20)
        city = self.store.latest("team_records", {"team_id": "soc:team:382"})
        self.assertEqual(city["season"], "2026-27")
        self.assertIsNotNone(city["extra"]["points"])
        self.assertIsNotNone(city["ties"])

    def test_labels_and_status_map(self):
        self.assertEqual((slate.season_label("MLS", 2026), slate.season_label("EPL", 2026)), ("2026", "2026-27"))
        self.assertEqual([slate.lifecycle(n) for n in ("STATUS_FULL_TIME", "STATUS_FIRST_HALF", "STATUS_HALFTIME",
                                                       "STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_ABANDONED",
                                                       "STATUS_WEIRD")],
                         ["final", "live", "live", "postponed", "cancelled", "delayed", "unknown"])
        self.assertEqual(slate.regulation_score(AET_SUMMARY), (3, 0))
        self.assertIsNone(slate.regulation_score({"header": {}}))


if __name__ == "__main__":
    unittest.main()
