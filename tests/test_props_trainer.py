"""Props settings trainer (C5a). Synthetic players with stable rates; no network."""
from datetime import datetime, timedelta, timezone
import random
import unittest
from ninety.models import props_trainer as pt
from ninety.models.props import PropsParams


def season(seed=2, n=240):
    rng = random.Random(seed)
    teams = [f"nba:team:T{i}" for i in range(6)]
    rate = {f"{t}:p{j}": rng.uniform(0.2, 0.8) for t in teams for j in range(8)}
    games, by_game = [], {}
    start = datetime(2025, 10, 22, 23, 0, tzinfo=timezone.utc)
    for i in range(n):
        home, away = rng.sample(teams, 2)
        gid = f"espn:nba:game:{i}"
        day = start + timedelta(hours=12 * i)
        games.append({"game_id": gid, "season": "2025-26", "scheduled_at": day.isoformat(), "home_id": home,
                      "away_id": away, "status": "final", "home_score": 110, "away_score": 100})
        rows = []
        for t in (home, away):
            for j in range(8):
                pid = f"{t}:p{j}"
                minutes = rng.uniform(18, 36)
                pts = sum(rng.random() < rate[pid] for _ in range(int(minutes)))
                rows.append({"game_id": gid, "team_id": t, "player_id": pid, "did_not_play": False,
                             "minutes_seconds": int(minutes * 60),
                             "stats": {"pts": pts, "reb": pts // 3, "ast": pts // 4, "fg3m": pts // 6}})
        by_game[gid] = rows
    return games, by_game


class PropsTrainerTest(unittest.TestCase):
    def test_report_and_locked_never_chooses(self):
        games, by_game = season()
        grid = [PropsParams(prior_minutes=p, dispersion_scale=d) for p in (100.0, 400.0) for d in (0.6, 1.6)]
        report = pt.train(games, by_game, grid=grid)
        self.assertGreater(report["locked"]["n"], 0)
        self.assertGreater(report["dev"]["n"], report["locked"]["n"] // 4)
        # changing ONLY locked-game stat lines must not change the chosen settings
        from ninety.models.trainer import split
        labels = split(games)
        changed = {gid: [dict(r, stats={k: v * 3 for k, v in r["stats"].items()}) if labels[gid] == "locked" else r
                         for r in rows] for gid, rows in by_game.items()}
        later = [g for g in games]
        self.assertEqual(pt.train(later, changed, grid=grid)["params"], report["params"])

    def test_default_version_id_unchanged(self):
        self.assertEqual(PropsParams().version_id(), "props-baseline-nba-v1-6d69364300")
        self.assertNotEqual(PropsParams(dispersion_scale=1.6).version_id(), PropsParams().version_id())


if __name__ == "__main__":
    unittest.main()


class OwnPriorTest(unittest.TestCase):
    def test_star_shrinks_toward_own_rate(self):
        from ninety.models.props import predict_player
        rows = [{"game_id": f"g{i}", "did_not_play": False, "minutes": 34.0, "stats": {"pts": 32}} for i in range(10)]
        packet = {"availability": {}, "players": {"T": {"star": rows}}, "team_recent_games": {"T": [f"g{i}" for i in range(10)]},
                  "prop_priors": {"pts": 0.48}, "player_long": {"star": {"minutes": 1400.0, "pts": 1300.0}}}
        mean = lambda d: sum(k * p for k, p in enumerate(d.pmf))
        league, _ = predict_player(packet, "T", "star", "pts", PropsParams(prior_minutes=200.0))
        own, _ = predict_player(packet, "T", "star", "pts", PropsParams(prior_minutes=200.0, own_prior=True))
        self.assertGreater(mean(own), mean(league) + 2)                    # no longer dragged to league average
        self.assertEqual(PropsParams().version_id(), "props-baseline-nba-v1-6d69364300")
