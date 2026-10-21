"""Soccer starting XIs (A5). Fake ESPN summary, no network."""
from datetime import datetime, timedelta, timezone
import unittest
from ninety.run import autopilot
from ninety.runlog import RunLog
from ninety.sports.soccer import clubs, lineups
from ninety.store.local import LocalStore

KICK = datetime(2026, 10, 21, 16, 45, tzinfo=timezone.utc)


def club(league):
    rows = [r for r in clubs.store_rows() if r["league_id"] == league]
    return rows[0], rows[1]


class SoccerLineupTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", clubs.store_rows())
        self.home, self.away = club("EPL")
        self.game = {"game_id": "espn:soc:game:1", "league_id": "EPL", "status": "scheduled",
                     "scheduled_at": KICK.isoformat(), "home_id": self.home["team_id"], "away_id": self.away["team_id"]}

    def tearDown(self):
        self.store.close()

    def summary(self, home_starters=11, away_starters=11):
        def roster(team, n, base):
            return {"team": {"id": team["provider_ids"]["espn"]}, "formation": "4-3-3",
                    "roster": [{"starter": i < n, "athlete": {"id": str(base + i), "displayName": f"P{base + i}"},
                                "position": {"abbreviation": "M"}, "formationPlace": str(i + 1)} for i in range(18)]}
        comp = {"competitors": [{"homeAway": "home", "team": {"id": self.home["provider_ids"]["espn"]}},
                                {"homeAway": "away", "team": {"id": self.away["provider_ids"]["espn"]}}]}
        return {"header": {"competitions": [comp]},
                "rosters": [roster(self.home, home_starters, 100), roster(self.away, away_starters, 200)]}

    def poll(self, body, minutes_before):
        fetch = lambda url: {"status": "ok", "error_code": None, "body": body}
        with RunLog(self.store, "autopilot", {}) as run:
            return lineups.poll(self.store, run, [self.game], fetch=fetch, now=KICK - timedelta(minutes=minutes_before)), run

    def test_confirmed_only_with_eleven_and_stored_once(self):
        report, _ = self.poll(self.summary(home_starters=0, away_starters=0), 60)
        self.assertEqual(set(report[self.game["game_id"]].values()), {"not published"})
        report, run = self.poll(self.summary(away_starters=10), 50)
        self.assertEqual(report[self.game["game_id"]][self.away["team_id"]], "partial")
        self.assertEqual(len(lineups.latest_xi(self.store, self.game["game_id"], self.home["team_id"])), 11)
        self.assertEqual(lineups.latest_xi(self.store, self.game["game_id"], self.away["team_id"]), set())
        _, run = self.poll(self.summary(away_starters=10), 40)                  # same XI: nothing new
        self.assertNotIn("soccer_xi_snapshots", run.counts)

    def test_outside_window_not_fetched(self):
        report, _ = self.poll(self.summary(), 120)
        self.assertEqual(report, {})

    def test_plan_schedules_soccer_lineups_once(self):
        games = [dict(self.game), dict(self.game, game_id="espn:soc:game:2")]
        due = autopilot.plan(KICK - timedelta(minutes=30), games, {})
        self.assertEqual(sum(j == "soccer_lineups" for j, _, _ in due), 2)          # tick polls once
        self.assertFalse(any(j in ("lineup_poll", "reforecast") for j, _, _ in due))


if __name__ == "__main__":
    unittest.main()
