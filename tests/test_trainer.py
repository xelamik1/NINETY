"""Elo trainer + model registry (roadmap P2.2). Synthetic seasons, no network."""
from datetime import datetime, timedelta, timezone
import random
import unittest
from ninety import __main__ as menu
from ninety.models import metrics, trainer
from ninety.models.elo import EloParams
from ninety.runlog import RunLog
from ninety.settings import Settings
from ninety.sports.nba import teams
from ninety.store.local import LocalStore
import contextlib
import io

CODES = [t.abbrev for t in teams.TEAMS[:10]]
SMALL_GRID = [EloParams(k=k, home_edge=h) for k in (10.0, 25.0) for h in (50.0, 100.0)]


def synthetic_games(seed=3, per_season=180):
    """Two seasons where team strength really matters, so a good Elo beats 'home always'."""
    rng = random.Random(seed)
    strength = {c: rng.gauss(0, 120) for c in CODES}
    games, n = [], 0
    for s_index, season in enumerate(("2024-25", "2025-26")):
        start = datetime(2024 + s_index, 10, 22, 23, 0, tzinfo=timezone.utc)
        for i in range(per_season):
            home, away = rng.sample(CODES, 2)
            p = 1 / (1 + 10 ** (-(strength[home] - strength[away] + 70) / 400))
            home_won = rng.random() < p
            hs = rng.randint(100, 125)
            margin = rng.randint(1, 15)
            day = start + timedelta(days=i // 3, hours=i % 3)
            games.append({"id": f"o{n}", "game_id": f"espn:nba:game:{n}", "league_id": "NBA", "season": season,
                          "phase": "regular", "scheduled_at": day.isoformat(), "home_id": f"nba:team:{home}",
                          "away_id": f"nba:team:{away}", "status": "final", "home_score": hs if home_won else hs - margin,
                          "away_score": hs - margin if home_won else hs, "neutral_site": False, "source": "test",
                          "observed_at": (day + timedelta(hours=5)).isoformat()})
            n += 1
    return games


class MetricsTest(unittest.TestCase):
    def test_values(self):
        pairs = [(0.8, True), (0.8, False), (0.5, True)]
        self.assertAlmostEqual(metrics.brier(pairs), (0.04 + 0.64 + 0.25) / 3)
        self.assertAlmostEqual(metrics.accuracy(pairs), (1 + 0 + 0.5) / 3)
        self.assertEqual(metrics.summary([]), {"n": 0})
        self.assertLess(metrics.log_loss([(0.9, True)]), metrics.log_loss([(0.6, True)]))
        self.assertEqual(sum(b["n"] for b in metrics.calibration(pairs)), 3)
        self.assertEqual(metrics.calibration([(1.0, True)])[0]["band"], "0.9-1.0")


class SplitTest(unittest.TestCase):
    def test_blocks(self):
        games = synthetic_games()
        labels = trainer.split(games)
        first = [labels[g["game_id"]] for g in games if g["season"] == "2024-25"]
        second = [labels[g["game_id"]] for g in games if g["season"] == "2025-26"]
        self.assertEqual(first[:27], ["warmup"] * 27)                 # 15% of 180
        self.assertNotIn("warmup", second)                            # warm-up only in the first season
        self.assertEqual(first[-36:], ["locked"] * 36)                # last 20% of EACH season
        self.assertEqual(second[-36:], ["locked"] * 36)
        self.assertTrue(all(x.startswith("dev:") for x in first[27:-36]))


class TrainTest(unittest.TestCase):
    def test_report_is_honest_and_locked_never_chooses(self):
        games = synthetic_games()
        report = trainer.train(games, grid=SMALL_GRID)
        self.assertEqual(report["blocks"]["locked"], 72)
        self.assertEqual(report["locked"]["n"], 72)
        self.assertLess(report["locked"]["log_loss"], report["baselines"]["home_rate_locked"]["log_loss"])
        # Changing ONLY locked-game results must not change the chosen settings.
        labels = trainer.split(games)
        flipped = [dict(g) for g in games]
        for g in flipped:
            if labels[g["game_id"]] == "locked":
                g["home_score"], g["away_score"] = g["away_score"], g["home_score"]
        self.assertEqual(trainer.train(flipped, grid=SMALL_GRID)["params"], report["params"])

    def test_deterministic(self):
        games = synthetic_games()
        a, b = trainer.train(games, grid=SMALL_GRID), trainer.train(games, grid=SMALL_GRID)
        self.assertEqual(a["params"], b["params"])
        self.assertEqual(a["locked"], b["locked"])

    def test_too_few_games(self):
        with self.assertRaises(ValueError):
            trainer.train(synthetic_games(per_season=50), grid=SMALL_GRID)


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", teams.store_rows())
        self.store.insert("games", synthetic_games())

    def tearDown(self):
        self.store.close()

    def run_cmd(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = menu.main(argv, settings=Settings(), store=self.store)
        return code, out.getvalue()

    def train(self):
        with mock_grid():
            with RunLog(self.store, "train", {}) as run:
                return trainer.run_training(self.store, run)

    def test_train_saves_challenger_once(self):
        version_id, report = self.train()
        row = self.store.get("model_versions", {"version_id": version_id})
        self.assertEqual(row["status"], "challenger")
        self.assertEqual(row["metrics"]["locked"]["n"], 72)
        self.assertEqual(row["training"]["data_hash"], report["data_hash"])
        self.assertEqual(self.train()[0], version_id)     # same data + settings: no duplicate
        self.assertEqual(len(self.store.select("model_versions")), 1)

    def test_promote_needs_confirm_and_retires_old_champion(self):
        version_id, _ = self.train()
        code, text = self.run_cmd(["promote", "--version", version_id, "--approved-by", "Alex"])
        self.assertEqual(code, 1)
        self.assertIn("--confirm", text)
        self.assertEqual(self.store.get("model_versions", {"version_id": version_id})["status"], "challenger")
        code, text = self.run_cmd(["promote", "--version", version_id, "--approved-by", "Alex", "--confirm"])
        self.assertEqual(code, 0, text)
        row = self.store.get("model_versions", {"version_id": version_id})
        self.assertEqual((row["status"], row["approved_by"]), ("champion", "Alex"))
        self.assertIsNotNone(row["approved_at"])
        # a second challenger replaces it; the first is retired, never deleted
        other = dict(row, version_id="elo-nba-v1-other", status="challenger", approved_by=None, approved_at=None)
        other.pop("created_at", None)
        self.store.insert("model_versions", other)
        retired = trainer.promote(self.store, "elo-nba-v1-other", "Alex")
        self.assertEqual(retired, [version_id])
        self.assertEqual(self.store.get("model_versions", {"version_id": version_id})["status"], "retired")
        self.assertEqual(trainer.champion(self.store)["version_id"], "elo-nba-v1-other")

    def test_promote_unknown_or_blank_approver(self):
        version_id, _ = self.train()
        with self.assertRaises(ValueError):
            trainer.promote(self.store, "nope", "Alex")
        with self.assertRaises(ValueError):
            trainer.promote(self.store, version_id, "  ")

    def test_models_listing(self):
        self.train()
        code, text = self.run_cmd(["models"])
        self.assertIn("challenger", text)
        self.assertIn("locked log loss", text)


@contextlib.contextmanager
def mock_grid():
    from unittest import mock
    with mock.patch.object(trainer, "candidates", lambda: iter(SMALL_GRID)):
        yield


if __name__ == "__main__":
    unittest.main()


class PairedAndLooksTest(unittest.TestCase):
    def test_paired_difference(self):
        better = metrics.paired_difference([0.5, 0.6, 0.4, 0.5] * 20, [0.7, 0.8, 0.6, 0.7] * 20)
        self.assertEqual(better["verdict"], "A better")
        same = metrics.paired_difference([0.5, 0.7] * 10, [0.7, 0.5] * 10)
        self.assertEqual(same["verdict"], "not distinguishable")
        self.assertEqual(metrics.paired_difference([], []), {"n": 0})

    def test_locked_looks_counted(self):
        store = LocalStore()
        try:
            store.upsert("teams", teams.store_rows())
            store.insert("games", synthetic_games())
            with mock_grid():
                with RunLog(store, "train", {}) as run:
                    _, first = trainer.run_training(store, run)
                    _, again = trainer.run_training(store, run)          # same data + settings: same look
            self.assertEqual((first["locked_looks"], again["locked_looks"]), (1, 1))
            self.assertIn("vs_default_elo", first["paired"])
            exp = store.select("experiments")[0]
            self.assertEqual(exp["design"]["kind"], "elo")
        finally:
            store.close()
