"""Soccer settings trainer (C8a). Synthetic league with real team strength; no network."""
from datetime import datetime, timedelta, timezone
import math
import random
import unittest
from ninety.models import soccer_trainer as st
from ninety.models.soccer import SoccerParams, replay

SMALL = [SoccerParams(lr=lr, home_edge=h) for lr in (0.02, 0.06) for h in (0.1, 0.3)]


def poisson(rng, lam):
    k, p, threshold = 0, 1.0, math.exp(-lam)
    while True:
        p *= rng.random()
        if p <= threshold:
            return k
        k += 1


def matches(seed=5):
    rng = random.Random(seed)
    clubs = [f"c{i}" for i in range(20)]
    attack = {c: rng.gauss(0, 0.3) for c in clubs}
    out, n = [], 0
    for s_index, season in enumerate(("2024-25", "2025-26")):
        start = datetime(2024 + s_index, 8, 10, 15, 0, tzinfo=timezone.utc)
        for i in range(380):
            home, away = rng.sample(clubs, 2)
            lh = math.exp(math.log(1.35) + 0.25 + attack[home] - attack[away])
            la = math.exp(math.log(1.35) + attack[away] - attack[home])
            hs, as_ = poisson(rng, lh), poisson(rng, la)
            day = start + timedelta(hours=8 * i)
            out.append({"game_id": f"m{n}", "league_id": "EPL", "season": season, "scheduled_at": day.isoformat(),
                        "home_id": home, "away_id": away, "status": "final", "home_score": hs, "away_score": as_,
                        "observed_at": (day + timedelta(hours=3)).isoformat(), "raw": {"regulation_score": [hs, as_]}})
            n += 1
    return out


class SoccerTrainerTest(unittest.TestCase):
    def test_blocks(self):
        labels = st.split(matches())
        values = list(labels.values())
        self.assertEqual(values.count("warmup"), 57)                       # 15% of the first season only
        self.assertEqual(values.count("locked"), 152)                      # last 20% of each season
        hist = [{"game_id": "h1", "league_id": "ELITESERIEN", "season": "2026", "scheduled_at": "2026-04-01T15:00:00Z"}]
        self.assertEqual(st.split(hist)["h1"], "history")

    def test_beats_base_rates_and_locked_never_chooses(self):
        games = matches()
        report = st.train(games, grid=SMALL)
        self.assertEqual(report["locked"]["n"], 152)
        self.assertLess(report["locked"]["log_loss_1x2"], report["baselines"]["base_rates_locked"]["log_loss_1x2"])
        labels = st.split(games)
        flipped = [dict(g) for g in games]
        for g in flipped:
            if labels[g["game_id"]] == "locked":
                g["home_score"], g["away_score"] = g["away_score"], g["home_score"]
                g["raw"] = {"regulation_score": [g["home_score"], g["away_score"]]}
        self.assertEqual(st.train(flipped, grid=SMALL)["params"], report["params"])

    def test_lineup_mode_reports_against_the_same_settings_without_xi(self):
        games = matches()
        grid = [SoccerParams(lineup_weight=w) for w in st.LINEUP_WEIGHTS]
        report = st.train(games, grid=grid, lineups={})                    # no XI known: the term can't matter
        self.assertEqual(report["vs_same_without_lineups"]["mean_difference"], 0.0)
        self.assertIsNone(st.train(games, grid=SMALL)["vs_same_without_lineups"])

    def test_no_update_freezes_ratings(self):
        games = matches()[:50]
        frozen = replay(games, no_update=frozenset(g["game_id"] for g in games))
        self.assertTrue(all(abs(p["home_exp"] - frozen[0]["home_exp"]) < 1e-9 for p in frozen))   # nothing learned

    def test_cup_label_never_restarts_a_calendar_year_club_season(self):
        # AUDIT-3 F20: an Eliteserien club ("2026") playing the UCL ("2026-27") was shrunk at every switch
        def game(i, comp, season, home, away, hs, as_):
            day = datetime(2026, 8, 1, 18, tzinfo=timezone.utc) + timedelta(days=4 * i)
            return {"game_id": f"g{i}", "league_id": comp, "season": season, "scheduled_at": day.isoformat(),
                    "home_id": home, "away_id": away, "status": "final", "home_score": hs, "away_score": as_}
        rows = [("ELITESERIEN", "2026", "bodo", "n1", 3, 0), ("UCL", "2026-27", "bodo", "e1", 2, 0),
                ("ELITESERIEN", "2026", "n2", "bodo", 0, 3), ("UCL", "2026-27", "e2", "bodo", 0, 2),
                ("ELITESERIEN", "2026", "bodo", "n3", 1, 1)]
        mixed = [game(i, *r) for i, r in enumerate(rows)]
        one_label = [dict(g, season="2026") for g in mixed]
        self.assertAlmostEqual(replay(mixed)[-1]["home_exp"], replay(one_label)[-1]["home_exp"], places=9)
        new_season = mixed + [game(9, "ELITESERIEN", "2027", "bodo", "n4", 1, 1)]
        self.assertNotAlmostEqual(replay(new_season)[-1]["home_exp"],
                                  replay(new_season[:-1] + [dict(new_season[-1], season="2026")])[-1]["home_exp"], places=6)

    def test_too_few(self):
        with self.assertRaises(ValueError):
            st.train(matches()[:100], grid=SMALL)


if __name__ == "__main__":
    unittest.main()


class GoalSizeTest(unittest.TestCase):
    def test_nb_wider_tails_same_mean(self):
        from ninety.models.soccer import SoccerGrid, goal_pmf
        pois, nb = goal_pmf(1.5, 10), goal_pmf(1.5, 10, 6.0)
        self.assertAlmostEqual(sum(k * p for k, p in enumerate(nb)), 1.5, places=2)
        self.assertGreater(nb[0], pois[0])                    # more 0s
        self.assertGreater(sum(nb[5:]), sum(pois[5:]))        # and more big scores
        self.assertLess(SoccerGrid(1.5, 1.2, 6.0).total(0.5)[0], SoccerGrid(1.5, 1.2).total(0.5)[0])
        self.assertEqual(SoccerParams().version_id(), SoccerParams(goal_size=0.0).version_id())
