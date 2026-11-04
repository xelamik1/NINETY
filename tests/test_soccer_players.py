"""Soccer player lines (roadmap P10.11). Recorded Everton v Chelsea 2026-10-17 summary, no network."""
import copy
import json
from pathlib import Path
import unittest
from ninety.runlog import RunLog
from ninety.sports.soccer import boxscore, clubs
from ninety.store.local import LocalStore

SUMMARY = json.loads((Path(__file__).parent / "fixtures" / "espn_epl_summary_eve_che_2026-10-17.json").read_text(encoding="utf-8"))
GAME = {"game_id": "espn:soc:game:401878771", "league_id": "EPL", "status": "final", "home_id": "soc:team:368",
        "away_id": "soc:team:363", "scheduled_at": "2026-10-17T11:30:00+00:00", "raw": {"extra_time": False}}
NOW = "2026-10-18T00:00:00+00:00"


def logs_of(body=SUMMARY, game=GAME):
    return boxscore.parse(body, game, NOW)


class ParseTest(unittest.TestCase):
    def test_minutes_add_up_to_eleven_players(self):
        _, logs, problems = logs_of()
        self.assertEqual(problems, [])
        for team in (GAME["home_id"], GAME["away_id"]):
            played = [l for l in logs if l["team_id"] == team and not l["did_not_play"]]
            self.assertAlmostEqual(sum(l["minutes_seconds"] for l in played) / 60, 990, delta=1)
            self.assertEqual(sum(1 for l in played if l["starter"]), 11)

    def test_substitution_minutes(self):
        _, logs, _ = logs_of()
        off = next(l for l in logs if l["player_id"] == "espn:soc:player:214402")      # Maitland-Niles off at ~55'
        on = next(l for l in logs if l["player_id"] == "espn:soc:player:368864")       # Tyrique George on
        self.assertAlmostEqual(off["minutes_seconds"] + on["minutes_seconds"], 90 * 60, delta=2)
        self.assertEqual(off["minutes_precision"], "derived_from_events")

    def test_unused_subs_kept_as_dnp_with_null_stats(self):
        _, logs, _ = logs_of()
        dnp = [l for l in logs if l["did_not_play"]]
        self.assertTrue(dnp)
        self.assertTrue(all(l["minutes_seconds"] is None and l["stats"]["goals"] is None for l in dnp))
        self.assertEqual(dnp[0]["stats"]["dnp_reason"], "unused substitute")

    def test_red_card_cuts_minutes_and_extra_time_extends(self):
        body = copy.deepcopy(SUMMARY)
        starter = next(p for p in body["rosters"][0]["roster"] if p["starter"] and not p["subbedOut"])
        body["keyEvents"].append({"type": {"type": "red-card"}, "clock": {"value": 30 * 60},
                                  "participants": [{"athlete": {"id": starter["athlete"]["id"]}}]})
        _, logs, _ = logs_of(body)
        row = next(l for l in logs if l["player_id"] == "espn:soc:player:" + starter["athlete"]["id"])
        self.assertEqual(row["minutes_seconds"], 30 * 60)
        _, logs, _ = logs_of(game=dict(GAME, raw={"extra_time": True}))
        full = next(l for l in logs if l["player_id"] == "espn:soc:player:" + starter["athlete"]["id"])
        self.assertEqual(full["minutes_seconds"], 120 * 60)

    def test_missing_substitution_event_means_unknown_minutes(self):
        body = copy.deepcopy(SUMMARY)
        body["keyEvents"] = [e for e in body["keyEvents"] if e["type"]["type"] != "substitution"]
        _, logs, problems = logs_of(body)
        subs = [l for l in logs if not l["did_not_play"] and not l["starter"]]
        self.assertTrue(subs and all(l["minutes_seconds"] is None for l in subs))
        self.assertTrue(any("minutes unknown" in p for p in problems))

    def test_wrong_match_and_not_final(self):
        with self.assertRaises(ValueError):
            logs_of(game=dict(GAME, home_id="soc:team:382"))
        with self.assertRaises(ValueError):
            logs_of(game=dict(GAME, status="live"))

    def test_summary_must_be_this_event(self):
        # AUDIT-3 F14: same two clubs is not enough (they meet twice a season, and in cups)
        bad = []
        for change in ("id", "league", "date", "status"):
            body = copy.deepcopy(SUMMARY)
            if change == "id":
                body["header"]["id"] = "401878999"
            elif change == "league":
                body["header"]["league"]["slug"] = "eng.league_cup"
            elif change == "date":
                body["header"]["competitions"][0]["date"] = "2027-02-20T15:00Z"
            else:
                body["header"]["competitions"][0]["status"]["type"]["completed"] = False
            with self.assertRaises(ValueError, msg=change):
                logs_of(body)
            bad.append(change)
        self.assertEqual(len(bad), 4)
        with self.assertRaises(ValueError):
            boxscore.check_match(SUMMARY, dict(GAME, league_id="UCL"))


class PullTest(unittest.TestCase):
    def test_store_and_rerun(self):
        store = LocalStore()
        try:
            store.upsert("teams", clubs.store_rows())
            fetch = lambda url: {"status": "ok", "error_code": None, "body": copy.deepcopy(SUMMARY)}
            with RunLog(store, "t", {}) as run:
                first = boxscore.pull(store, run, "EPL", [GAME], fetch=fetch)
                second = boxscore.pull(store, run, "EPL", [GAME], fetch=fetch)
            self.assertEqual((first["stored"], second["stored"]), (1, 1))
            self.assertEqual(run.counts["player_lines_new"], 40)
            self.assertEqual(run.counts["player_lines_unchanged"], 40)
            palmer = [p for p in store.select("players", limit=100) if p["name"] == "Cole Palmer"][0]
            self.assertEqual((palmer["league_id"], palmer["last_team_id"]), ("EPL", "soc:team:363"))
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
