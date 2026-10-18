"""Model plug-in contract (roadmap B1 / section 3a).

PluginConformance is the test EVERY plug-in must pass. A future model is added to
PLUGINS and automatically gets these checks.
"""
from datetime import datetime, timedelta, timezone
import unittest
from ninety.features.nba import game_packet, history_as_of
from ninety.models import plugins
from ninety.models.elo import EloParams
from ninety.models.outputs import CountDistribution, ScoreDistribution, WinProbabilities
from ninety.sports.nba import teams
from ninety.store.local import LocalStore
from tests.test_trainer import synthetic_games

GAMES = synthetic_games()
LAST = max(datetime.fromisoformat(g["scheduled_at"]) for g in GAMES)
UPCOMING = {"id": "obs-up", "game_id": "espn:nba:game:upcoming", "league_id": "NBA", "season": "2025-26",
            "phase": "regular", "scheduled_at": (LAST + timedelta(days=2)).isoformat(),
            "home_id": "nba:team:BOS", "away_id": "nba:team:ATL", "status": "scheduled", "home_score": None,
            "away_score": None, "neutral_site": False, "source": "test",
            "observed_at": (LAST + timedelta(days=1)).isoformat()}
CUTOFF = LAST + timedelta(days=2) - timedelta(hours=1)


def store_with_games():
    store = LocalStore()
    store.upsert("teams", teams.store_rows())
    store.insert("games", GAMES + [UPCOMING])
    return store


class OutputsTest(unittest.TestCase):
    def test_validation(self):
        WinProbabilities(home=0.6, away=0.4)
        WinProbabilities(home=0.5, away=0.2, draw=0.3)
        with self.assertRaises(ValueError):
            WinProbabilities(home=0.6, away=0.6)
        with self.assertRaises(ValueError):
            ScoreDistribution(home_mean=110, away_mean=105, total_sd=0, margin_sd=12)
        c = CountDistribution(pmf=(0.2, 0.3, 0.5), stat="ast", player_id="p")
        self.assertAlmostEqual(c.prob_over(0.5), 0.8)
        with self.assertRaises(ValueError):
            CountDistribution(pmf=(0.5, 0.6), stat="ast", player_id="p")


class PacketTest(unittest.TestCase):
    def setUp(self):
        self.store = store_with_games()

    def tearDown(self):
        self.store.close()

    def test_only_results_known_by_cutoff(self):
        last = max(GAMES, key=lambda g: g["scheduled_at"])
        tip = datetime.fromisoformat(last["scheduled_at"])
        early = history_as_of(self.store, tip + timedelta(hours=3))
        late = history_as_of(self.store, tip + timedelta(hours=5))
        self.assertNotIn(last["game_id"], [g["game_id"] for g in early])   # result not "known" yet
        self.assertIn(last["game_id"], [g["game_id"] for g in late])

    def test_corrections_after_cutoff_ignored(self):
        first = GAMES[0]
        fixed = {**first, "id": "obs-fix", "home_score": first["away_score"], "away_score": first["home_score"],
                 "observed_at": (CUTOFF + timedelta(days=1)).isoformat()}
        self.store.insert("games", fixed)
        packet = game_packet(self.store, UPCOMING, CUTOFF)
        seen = next(g for g in packet["history"] if g["game_id"] == first["game_id"])
        self.assertEqual(seen["home_score"], first["home_score"])           # the later correction isn't used

    def test_after_tip_refused_and_missing_listed(self):
        with self.assertRaises(ValueError):
            game_packet(self.store, UPCOMING, CUTOFF + timedelta(hours=2))
        packet = game_packet(self.store, UPCOMING, CUTOFF)
        self.assertIn("home: starters unknown", packet["missing"])
        self.assertIn("home: no injury snapshot before cutoff", packet["missing"])

    def test_starters_confirmed_beats_projected_and_respects_cutoff(self):
        self.store.upsert("players", [{"player_id": f"espn:nba:player:{i}", "league_id": "NBA", "name": str(i)}
                                      for i in range(3)])
        base = {"league_id": "NBA", "game_id": UPCOMING["game_id"], "team_id": "nba:team:BOS", "source": "t"}
        self.store.insert("availability", [
            {**base, "id": "p1", "player_id": "espn:nba:player:0", "status": "projected_starting",
             "observed_at": (CUTOFF - timedelta(minutes=30)).isoformat()},
            {**base, "id": "c1", "player_id": "espn:nba:player:1", "status": "starting",
             "observed_at": (CUTOFF - timedelta(minutes=20)).isoformat()},
            {**base, "id": "c2", "player_id": "espn:nba:player:2", "status": "starting",
             "observed_at": (CUTOFF + timedelta(minutes=5)).isoformat()}])          # after cutoff: ignored
        info = game_packet(self.store, UPCOMING, CUTOFF)["availability"]["nba:team:BOS"]
        self.assertEqual((info["starters_kind"], info["starters"]), ("confirmed", ["espn:nba:player:1"]))


class PluginConformance:
    """Every plug-in: right output type, deterministic, uses only the packet, and the
    placeholder score of the game being forecast never changes the forecast."""
    kind = None

    def setUp(self):
        self.store = store_with_games()
        self.packet = game_packet(self.store, UPCOMING, CUTOFF)

    def tearDown(self):
        self.store.close()

    def test_output_type_and_determinism(self):
        out1, chosen = plugins.predict(self.store, self.kind, self.packet)
        out2, _ = plugins.predict(self.store, self.kind, self.packet)
        self.assertIsInstance(out1, plugins.PLUGINS[self.kind].output)
        self.assertEqual(out1, out2)
        self.assertEqual(chosen["status"], "default")
        self.assertTrue(out1.model_version)

    def test_placeholder_score_is_irrelevant(self):
        plugin = plugins.PLUGINS[self.kind]
        out = plugin.predict(self.packet, plugin.default_params)
        original = plugins._stub
        try:
            plugins._stub = lambda p: {**original(p), "home_score": 0, "away_score": 99}
            self.assertEqual(plugin.predict(self.packet, plugin.default_params), out)
        finally:
            plugins._stub = original

    def test_future_games_in_store_do_not_matter(self):
        out, _ = plugins.predict(self.store, self.kind, self.packet)
        later = {**GAMES[-1], "id": "obs-future", "game_id": "espn:nba:game:future", "home_score": 150,
                 "away_score": 60, "scheduled_at": (CUTOFF + timedelta(days=3)).isoformat(),
                 "observed_at": (CUTOFF + timedelta(days=3, hours=5)).isoformat()}
        self.store.insert("games", later)
        again, _ = plugins.predict(self.store, self.kind, game_packet(self.store, UPCOMING, CUTOFF))
        self.assertEqual(out, again)


class EloConformanceTest(PluginConformance, unittest.TestCase):
    kind = "elo"

    def test_champion_params_are_used(self):
        default, _ = plugins.predict(self.store, "elo", self.packet)
        params = EloParams(home_edge=0.0, k=30.0)
        self.store.insert("model_versions", {"version_id": "elo-test-champ", "league_id": "NBA", "kind": "elo",
                                             "params": params.as_dict(), "status": "champion"})
        swapped, chosen = plugins.predict(self.store, "elo", self.packet)
        self.assertEqual((chosen["status"], swapped.model_version), ("champion", "elo-test-champ"))
        self.assertNotEqual(default.home, swapped.home)


class TotalsConformanceTest(PluginConformance, unittest.TestCase):
    kind = "totals"

    def test_default_spreads_flagged(self):
        out, _ = plugins.predict(self.store, "totals", self.packet)
        self.assertIn("spreads are defaults, not fitted", out.notes)


class RegistryTest(unittest.TestCase):
    def test_unknown_kind_and_two_champions(self):
        store = store_with_games()
        try:
            with self.assertRaises(ValueError):
                plugins.resolve(store, "crystal_ball")
            for v in ("a", "b"):
                store.insert("model_versions", {"version_id": v, "league_id": "NBA", "kind": "elo",
                                                "params": EloParams().as_dict(), "status": "champion"})
            with self.assertRaises(ValueError):
                plugins.resolve(store, "elo")
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
