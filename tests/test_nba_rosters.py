"""Current NBA rosters -> players (fix 2026-10-20). Fake ESPN, no network."""
from datetime import datetime, timezone
import unittest
from ninety.runlog import RunLog
from ninety.sports.nba import rosters, teams
from ninety.store.local import LocalStore

NOW = datetime(2026, 10, 21, 11, 0, tzinfo=timezone.utc)


def roster(team, players):
    return {"team": {"id": team.espn_id, "abbreviation": team.abbrev},
            "athletes": [{"id": pid, "displayName": name, "position": {"abbreviation": "F"}} for pid, name in players]}


class RosterTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", teams.store_rows())
        self.bodies = {t.espn_id: roster(t, [(f"{t.espn_id}{i:02d}", f"Player {t.abbrev} {i}") for i in range(18)])
                       for t in teams.TEAMS}

    def tearDown(self):
        self.store.close()

    def fetch(self, url):
        espn_id = url.rsplit("/teams/", 1)[1].split("/")[0]
        body = self.bodies.get(espn_id)
        return {"status": "ok", "error_code": None, "body": body} if body else \
               {"status": "not_found", "error_code": "http_404", "body": None}

    def pull(self, now=NOW):
        with RunLog(self.store, "load-rosters", {}) as run:
            n = rosters.pull(self.store, run, fetch=self.fetch, now=now)
        return n, run

    def test_new_players_and_moves(self):
        lac, tor = teams.team("nba:team:LAC"), teams.team("nba:team:TOR")
        self.store.upsert("players", [{"player_id": "espn:nba:player:3913176", "league_id": "NBA", "name": "Brandon Ingram",
                                       "provider_ids": {"espn": "3913176", "kalshi": "INGRAM"},
                                       "last_team_id": tor.team_id, "last_seen_at": "2026-04-10T02:00:00+00:00"}])
        self.bodies[lac.espn_id]["athletes"].append({"id": "3913176", "displayName": "Brandon Ingram"})
        n, run = self.pull()
        self.assertEqual(n, 30 * 18 + 1)
        row = self.store.get("players", {"player_id": "espn:nba:player:3913176"})
        self.assertEqual(row["last_team_id"], lac.team_id)
        self.assertEqual(row["provider_ids"], {"espn": "3913176", "kalshi": "INGRAM"})   # other ids kept
        self.assertEqual(run.counts["roster_moves"], 1)
        self.assertIsNotNone(self.store.get("players", {"player_id": f"espn:nba:player:{lac.espn_id}00"}))

    def test_newer_box_score_wins(self):
        pid = f"espn:nba:player:{teams.TEAMS[0].espn_id}00"
        self.store.upsert("players", [{"player_id": pid, "league_id": "NBA", "name": "X", "provider_ids": {"espn": pid[-4:]},
                                       "last_team_id": teams.TEAMS[1].team_id, "last_seen_at": "2026-10-22T02:00:00+00:00"}])
        self.pull()
        self.assertEqual(self.store.get("players", {"player_id": pid})["last_team_id"], teams.TEAMS[1].team_id)

    def test_bad_rosters_skipped_never_guessed(self):
        first, second, third = teams.TEAMS[:3]
        self.bodies[first.espn_id]["team"]["id"] = "999"                       # wrong team
        self.bodies[second.espn_id]["athletes"] = self.bodies[second.espn_id]["athletes"][:3]   # too short
        dup = self.bodies[third.espn_id]["athletes"][0]
        self.bodies[teams.TEAMS[3].espn_id]["athletes"].append(dict(dup))      # on two rosters
        del self.bodies[teams.TEAMS[4].espn_id]                                # fetch fails
        n, run = self.pull()
        self.assertEqual(n, 27 * 18 - 1)                                       # 3 teams skipped, dup dropped
        self.assertIsNone(self.store.get("players", {"player_id": f"espn:nba:player:{dup['id']}"}))
        self.assertEqual(len(run.errors), 4)


if __name__ == "__main__":
    unittest.main()
