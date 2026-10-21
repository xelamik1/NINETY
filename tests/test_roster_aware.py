"""Roster-aware player lists (A8): traded players follow their new team, as of the cutoff."""
from datetime import datetime, timezone
import unittest
from ninety.features import nba

CUTOFF = datetime(2026, 10, 21, 22, 0, tzinfo=timezone.utc)


def games():
    """Last season: A plays B; player 'mover' plays for A, 'stay' for A, 'other' for B."""
    hist, by_game = [], {}
    for i in range(8):
        gid = f"g{i}"
        hist.append({"game_id": gid, "home_id": "A", "away_id": "B"})
        by_game[gid] = [
            {"player_id": "stay", "team_id": "A", "minutes_seconds": 1800, "did_not_play": False, "stats": {"pts": 10}},
            {"player_id": "mover", "team_id": "A", "minutes_seconds": 2000, "did_not_play": False, "stats": {"pts": 20}},
            {"player_id": "other", "team_id": "B", "minutes_seconds": 1500, "did_not_play": False, "stats": {"pts": 8}}]
    return hist, by_game


class RosterAwareTest(unittest.TestCase):
    def test_without_roster_unchanged(self):
        hist, by_game = games()
        players, team_games = nba.player_histories(hist, by_game, "A")
        self.assertEqual(set(players), {"stay", "mover"})
        self.assertEqual(len(team_games), 8)

    def test_traded_player_follows_new_team(self):
        hist, by_game = games()
        roster = {"stay": "A", "mover": "C"}
        a, _ = nba.player_histories(hist, by_game, "A", roster)
        self.assertEqual(set(a), {"stay"})                          # mover left A
        c, team_games = nba.player_histories(hist, by_game, "C", roster)
        self.assertEqual(set(c), {"mover"})                         # history from his A games
        self.assertEqual(len(c["mover"]), 8)
        self.assertEqual(c["mover"][-1]["game_id"], "g7")           # newest last
        self.assertEqual(team_games, [])

    def test_roster_seen_after_cutoff_ignored(self):
        players = [{"player_id": "mover", "last_team_id": "C", "last_seen_at": "2026-10-22T10:00:00+00:00"},
                   {"player_id": "stay", "last_team_id": "A", "last_seen_at": "2026-10-21T11:00:00Z"},
                   {"player_id": "x", "last_team_id": None, "last_seen_at": "2026-10-21T11:00:00Z"}]
        players.append({"player_id": "cut", "last_team_id": "A", "last_seen_at": "2026-04-10T02:00:00Z"})
        self.assertEqual(nba.roster_as_of(players, CUTOFF), {"stay": "A"})     # mover: after cutoff; cut: stale

    def test_released_player_dropped_when_roster_known(self):
        hist, by_game = games()
        a, _ = nba.player_histories(hist, by_game, "A", {"stay": "A", "other": "B"})   # mover on no roster
        self.assertEqual(set(a), {"stay"})


if __name__ == "__main__":
    unittest.main()
