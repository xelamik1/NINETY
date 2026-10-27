"""Soccer XI strength (C16): centred xi_share, no look-ahead, and the model's lineup term."""
from datetime import datetime, timedelta, timezone
import unittest
from ninety.features import soccer_lineup as sl
from ninety.models.soccer import SoccerParams, replay

START = datetime(2025, 8, 1, 15, 0, tzinfo=timezone.utc)
SQUAD = [f"p{i}" for i in range(16)]          # p0-p10 = usual XI, p11-p15 = bench


def logs(game_id, team, starters, bench=()):
    rows = [{"game_id": game_id, "player_id": p, "team_id": team, "starter": True, "minutes_seconds": 5400}
            for p in starters]
    rows += [{"game_id": game_id, "player_id": p, "team_id": team, "starter": False, "minutes_seconds": None}
             for p in bench]
    return rows


def game(i, home="A", away="B", score=(1, 1)):
    return {"game_id": f"g{i}", "league_id": "EPL", "season": "2025-26", "scheduled_at": (START + timedelta(days=7 * i)).isoformat(),
            "home_id": home, "away_id": away, "status": "final", "home_score": score[0], "away_score": score[1],
            "raw": {"regulation_score": list(score)}}


class ShareTest(unittest.TestCase):
    def test_usual_xi_is_one_and_rotation_lowers_it(self):
        prior = [logs(f"g{i}", "A", SQUAD[:11]) for i in range(6)]
        self.assertAlmostEqual(sl.share(prior, SQUAD[:11]), 1.0)
        rotated = sl.share(prior, SQUAD[:8] + SQUAD[11:14])          # 3 regulars rested
        self.assertAlmostEqual(rotated, 8 / 11)

    def test_missing_is_not_zero(self):
        prior = [logs(f"g{i}", "A", SQUAD[:11]) for i in range(6)]
        self.assertIsNone(sl.share(prior[:4], SQUAD[:11]))           # too few earlier matches
        self.assertIsNone(sl.share(prior, SQUAD[:10]))               # XI not complete

    def test_centred_on_the_clubs_own_level(self):
        self.assertAlmostEqual(sl.centred(0.84, []), 1.0)            # global usual until enough history
        self.assertAlmostEqual(sl.centred(0.70, [0.70, 0.70, 0.70]), 1.0)   # a heavy rotator rotating = normal
        self.assertAlmostEqual(sl.centred(0.60, [0.90, 0.90, 0.90]), 0.70)

    def test_history_shares_only_look_back(self):
        games = [game(i) for i in range(8)]
        team_logs = {"A": {g["game_id"]: logs(g["game_id"], "A", SQUAD[:11]) for g in games}}
        team_logs["A"]["g7"] = logs("g7", "A", SQUAD[5:16])           # last match: 6 regulars out
        before, _ = sl.history_shares(games[:7], team_logs)
        after, _ = sl.history_shares(games, team_logs)
        self.assertEqual(before, {k: v for k, v in after.items() if k != "g7"})   # a later XI never changes earlier shares
        self.assertNotIn("g4", after)                                 # first MIN_PRIOR matches: no share
        self.assertLess(after["g7"]["A"], after["g6"]["A"])
        live = sl.live_share(team_logs["A"], games[:7], "A", SQUAD[5:16])
        self.assertAlmostEqual(live, after["g7"]["A"])               # live = what history would say


class ModelTermTest(unittest.TestCase):
    def setUp(self):
        self.games = [game(i, *(("A", "B") if i % 2 else ("B", "A")), score=(2, 1) if i % 3 else (0, 0)) for i in range(30)]
        self.target = game(30, "A", "B")

    def test_off_by_default_and_ids_unchanged(self):
        plain = replay(self.games + [self.target], SoccerParams())
        with_lineups = replay(self.games + [self.target], SoccerParams(), lineups={"g30": {"A": 0.6}})
        self.assertEqual(plain, with_lineups)
        self.assertNotIn("lineup_weight", SoccerParams().as_dict())
        self.assertNotEqual(SoccerParams(lineup_weight=0.5).version_id(), SoccerParams().version_id())

    def test_weakened_xi_scores_less_and_concedes_more(self):
        p = SoccerParams(lineup_weight=0.5)
        normal = replay(self.games + [self.target], p)[-1]
        weak = replay(self.games + [self.target], p, lineups={"g30": {"A": 0.8, "B": 1.0}})[-1]
        self.assertLess(weak["home_exp"], normal["home_exp"])
        self.assertGreater(weak["away_exp"], normal["away_exp"])
        unknown = replay(self.games + [self.target], p, lineups={"g30": {"A": None}})[-1]
        self.assertEqual(unknown, normal)                             # no XI published -> no adjustment


if __name__ == "__main__":
    unittest.main()


class ShotsTermTest(unittest.TestCase):
    """C8d: ratings may learn from shots on target as well as goals; off by default; missing shots = goals."""
    def setUp(self):
        self.games = [game(i, "A", "B", score=(1, 1)) for i in range(20)] + [game(20, "A", "B")]

    def test_off_by_default_and_ids_unchanged(self):
        shots = {(g["game_id"], t): 9 for g in self.games for t in ("A", "B")}
        self.assertEqual(replay(self.games, SoccerParams()), replay(self.games, SoccerParams(), shots=shots))
        self.assertNotIn("xg_weight", SoccerParams().as_dict())
        self.assertNotEqual(SoccerParams(xg_weight=0.5).version_id(), SoccerParams().version_id())

    def test_dominant_shooting_raises_the_rating(self):
        p = SoccerParams(xg_weight=0.75)
        shots = {(g["game_id"], t): (9 if t == "A" else 1) for g in self.games[:20] for t in ("A", "B")}
        plain = replay(self.games, p)[-1]
        with_shots = replay(self.games, p, shots=shots)[-1]
        self.assertGreater(with_shots["home_exp"] - with_shots["away_exp"], plain["home_exp"] - plain["away_exp"])
        one_side = {k: v for k, v in shots.items() if k[1] == "A"}          # one side missing -> goals only
        self.assertEqual(replay(self.games, p, shots=one_side)[-1], plain)
