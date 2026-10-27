"""Corners model + trainer (B12). Synthetic league where corner-earning strength is real; no network."""
from datetime import datetime, timedelta, timezone
import math
import random
import unittest
from ninety.models import corners as cm, corners_trainer as ct
from tests.test_soccer_trainer import poisson


def season(seed=4):
    rng = random.Random(seed)
    clubs = [f"c{i}" for i in range(20)]
    won = {c: rng.gauss(0, 0.25) for c in clubs}
    games, stats = [], []
    for s_index, season_label in enumerate(("2024-25", "2025-26")):
        start = datetime(2024 + s_index, 8, 10, 15, 0, tzinfo=timezone.utc)
        for i in range(380):
            h, a = rng.sample(clubs, 2)
            gid = f"m{s_index}{i}"
            day = start + timedelta(hours=8 * i)
            games.append({"game_id": gid, "league_id": "EPL", "season": season_label, "scheduled_at": day.isoformat(),
                          "home_id": h, "away_id": a, "status": "final", "home_score": 1, "away_score": 1,
                          "observed_at": day.isoformat(), "raw": {"regulation_score": [1, 1]}})
            for team, lam in ((h, math.exp(math.log(5) + 0.1 + won[h] - won[a] / 2)), (a, math.exp(math.log(5) + won[a] - won[h] / 2))):
                stats.append({"game_id": gid, "team_id": team, "stats": {"corners": poisson(rng, lam)},
                              "observed_at": day.isoformat()})
    return games, stats


class CornersTest(unittest.TestCase):
    def test_pmf_and_at_least(self):
        pmf = cm.nb_pmf(10.0, 20.0)
        self.assertAlmostEqual(sum(pmf), 1.0, places=9)
        self.assertAlmostEqual(cm.prob_at_least(pmf, 9), sum(pmf[9:]))
        self.assertGreater(cm.prob_at_least(pmf, 8), cm.prob_at_least(pmf, 9))

    def test_missing_counts_not_learned(self):
        games, stats = season()
        out = cm.replay(games[:30], {}, cm.CornersParams())
        self.assertTrue(all(p["actual"] is None for p in out))
        self.assertTrue(all(abs(p["away_exp"] - out[0]["away_exp"]) < 1e-9 for p in out))   # nothing learned

    def test_trainer_beats_baseline_and_locked_never_chooses(self):
        games, stats = season()
        grid = [cm.CornersParams(lr=lr, size=s) for lr in (0.01, 0.04) for s in (20.0, 80.0)]
        report = ct.train(games, cm.corners_by_game(stats), grid=grid)
        self.assertEqual(report["locked"]["n"], 152)
        self.assertLess(report["locked"]["log_loss"], report["baseline_locked"]["log_loss"])
        from ninety.models.soccer_trainer import split
        labels = split(games)
        flipped = [dict(s, stats={"corners": 0}) if labels[s["game_id"]] == "locked" else s for s in stats]
        self.assertEqual(ct.train(games, cm.corners_by_game(flipped), grid=grid)["params"], report["params"])


if __name__ == "__main__":
    unittest.main()


class CornersPipelineTest(unittest.TestCase):
    def test_rows_quotes_and_grading(self):
        from ninety.run import forecast_soccer, settle, value
        from ninety.sports.soccer import clubs
        from ninety.store.local import LocalStore
        store = LocalStore()
        try:
            store.upsert("teams", clubs.store_rows())
            epl = [r["team_id"] for r in clubs.store_rows() if r["league_id"] == "EPL"][:4]
            start = datetime(2026, 8, 15, 14, 0, tzinfo=timezone.utc)
            games, stats = [], []
            for i in range(24):
                h, a = epl[i % 4], epl[(i + 1) % 4]
                day = start + timedelta(days=3 * i)
                gid = f"espn:soc:game:{100 + i}"
                games.append({"id": f"o{i}", "game_id": gid, "league_id": "EPL", "season": "2026-27", "phase": "regular",
                              "scheduled_at": day.isoformat(), "home_id": h, "away_id": a, "status": "final",
                              "home_score": 1, "away_score": 0, "source": "test", "raw": {"regulation_score": [1, 0]},
                              "observed_at": (day + timedelta(hours=3)).isoformat()})
                for team, c in ((h, 6), (a, 4)):
                    stats.append({"id": f"s{i}{team}", "game_id": gid, "team_id": team, "league_id": "EPL",
                                  "stats": {"corners": c}, "source": "test", "observed_at": (day + timedelta(hours=3)).isoformat()})
            store.insert("games", games)
            store.insert("team_game_stats", stats)
            kick = start + timedelta(days=80)
            upcoming = {"id": "up", "game_id": "espn:soc:game:999", "league_id": "EPL", "season": "2026-27", "phase": "regular",
                        "scheduled_at": kick.isoformat(), "home_id": epl[0], "away_id": epl[1], "status": "scheduled",
                        "source": "test", "raw": {}, "observed_at": (kick - timedelta(days=1)).isoformat()}
            store.insert("games", [upcoming])
            from ninety.models import plugins
            default = plugins.resolve(store, "soccer_corners", "EPL")       # C11d: corners rows need an approved model
            store.insert("model_versions", {"version_id": default["version_id"], "league_id": "EPL", "kind": "soccer_corners",
                                            "params": {}, "status": "champion"})
            rows = forecast_soccer.forecast_game(store, upcoming, kick - timedelta(hours=5), "run1")
            corners = [r for r in rows if r["market_type"] == "corners_total"]
            self.assertEqual(sorted({r["line"] for r in corners}), [8.5, 9.5, 10.5])
            over = next(r for r in corners if r["line"] == 9.5 and r["selection"] == "over")
            under = next(r for r in corners if r["line"] == 9.5 and r["selection"] == "under")
            self.assertAlmostEqual(over["probability"] + under["probability"], 1.0, places=5)
            self.assertTrue(over["model_version"].startswith("soccer-corners-v1"))
            snap = {"market_type": "corners_total", "selection": "over", "line": 9.5, "venue": "kalshi", "yes_ask": 0.5,
                    "yes_bid": 0.48, "no_ask": 0.52, "no_bid": 0.5, "id": "p", "instrument": "i"}
            self.assertEqual(value.quote_for(under, [snap], upcoming)[0]["ask"], 0.52)
            result = {"status": "final", "home_score": 2, "away_score": 1, "details": {"corners_total": 11}}
            self.assertEqual(settle.grade(over, result, upcoming)[0], "win")
            self.assertEqual(settle.grade(over, dict(result, details={}), upcoming)[0], "unresolved")
        finally:
            store.close()
