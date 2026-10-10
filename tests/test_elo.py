"""NBA Elo + ratings (roadmap P2.1). Hand-made games, no network."""
from datetime import datetime, timedelta, timezone
import random
import unittest
from ninety.models import elo, games as game_reader, ratings
from ninety.models.elo import EloParams, replay
from ninety.runlog import RunLog
from ninety.sports.nba import teams
from ninety.store.local import LocalStore

T0 = datetime(2025, 1, 6, 0, 0, tzinfo=timezone.utc)   # 7 PM ET on Jan 5


def g(n, home, away, hs, as_, day=0, season="2024-25", neutral=False, hours=0, phase="regular", status="final"):
    return {"id": f"obs{n}", "game_id": f"espn:nba:game:{n}", "league_id": "NBA", "season": season, "phase": phase,
            "scheduled_at": (T0 + timedelta(days=day, hours=hours)).isoformat(),
            "home_id": f"nba:team:{home}", "away_id": f"nba:team:{away}", "status": status,
            "home_score": hs, "away_score": as_, "neutral_site": neutral, "source": "test",
            "observed_at": (T0 + timedelta(days=day, hours=5)).isoformat()}


class EloMathTest(unittest.TestCase):
    def test_probability_and_multiplier(self):
        self.assertAlmostEqual(elo.win_probability(0), 0.5)
        self.assertAlmostEqual(elo.win_probability(400), 10 / 11)
        self.assertGreater(elo.mov_multiplier(20, 0), elo.mov_multiplier(5, 0))
        self.assertLess(elo.mov_multiplier(20, 300), elo.mov_multiplier(20, 0))   # favourite's blowout counts less

    def test_first_game_uses_home_edge_only(self):
        (p,), final, _ = replay([g(1, "BOS", "NYK", 110, 100)])
        self.assertAlmostEqual(p["p_home"], elo.win_probability(100))
        self.assertAlmostEqual(final["nba:team:BOS"] + final["nba:team:NYK"], 3000)   # zero-sum
        self.assertGreater(final["nba:team:BOS"], 1500)

    def test_neutral_site_no_home_edge(self):
        (p,), _, _ = replay([g(1, "BOS", "NYK", 110, 100, neutral=True)])
        self.assertAlmostEqual(p["p_home"], 0.5)

    def test_bigger_win_moves_more(self):
        _, small, _ = replay([g(1, "BOS", "NYK", 101, 100)])
        _, big, _ = replay([g(1, "BOS", "NYK", 130, 100)])
        self.assertGreater(big["nba:team:BOS"], small["nba:team:BOS"])

    def test_no_mov_option(self):
        _, a, _ = replay([g(1, "BOS", "NYK", 101, 100)], EloParams(mov=False))
        _, b, _ = replay([g(1, "BOS", "NYK", 140, 100)], EloParams(mov=False))
        self.assertAlmostEqual(a["nba:team:BOS"], b["nba:team:BOS"])


class EloReplayTest(unittest.TestCase):
    def season(self):
        rng = random.Random(7)
        codes = ["BOS", "NYK", "LAL", "DEN", "MIA", "PHX"]
        out = []
        for n in range(60):
            home, away = rng.sample(codes, 2)
            hs = rng.randint(90, 130)
            out.append(g(n, home, away, hs, hs + rng.choice([-12, -5, -2, 3, 7, 15]), day=n // 3, hours=n % 3))
        return out

    def test_input_order_does_not_matter(self):
        games = self.season()
        shuffled = games[:]
        random.Random(1).shuffle(shuffled)
        self.assertEqual(replay(games)[0], replay(shuffled)[0])
        self.assertEqual(replay(games)[1], replay(shuffled)[1])

    def test_no_future_information(self):
        games = self.season()
        full, _, _ = replay(games)
        early, _, _ = replay(games[:30])
        self.assertEqual(full[:30], early)          # later games never change earlier probabilities
        changed = [dict(x) for x in games]
        changed[45]["home_score"] += 40
        # changing game 45's score changes nothing up to and including game 45's own pregame probability
        self.assertEqual([x["p_home"] for x in replay(changed)[0][:46]], [x["p_home"] for x in full[:46]])
        self.assertNotEqual(replay(changed)[0][46:], full[46:])

    def test_back_to_back_penalty(self):
        games = [g(1, "BOS", "NYK", 110, 100, day=0), g(2, "LAL", "DEN", 110, 100, day=0),
                 g(3, "BOS", "LAL", 110, 100, day=1)]   # BOS played yesterday, LAL too
        preds, _, _ = replay(games)
        self.assertEqual((preds[2]["home_rest_days"], preds[2]["away_rest_days"]), (1, 1))
        base = preds[2]["home_pre"] + 100 - preds[2]["away_pre"]
        self.assertAlmostEqual(preds[2]["diff"], base)    # both tired: penalties cancel
        games[1] = g(2, "LAL", "DEN", 110, 100, day=-3)
        preds, _, _ = replay(games)
        self.assertAlmostEqual(preds[2]["diff"], preds[2]["home_pre"] + 100 - 25 - preds[2]["away_pre"])

    def test_season_carry_over(self):
        games = [g(1, "BOS", "NYK", 140, 90), g(2, "BOS", "NYK", 110, 100, day=200, season="2025-26")]
        preds, _, _ = replay(games)
        after_first = replay(games[:1])[1]["nba:team:BOS"]
        self.assertAlmostEqual(preds[1]["home_pre"], 1505 + 0.75 * (after_first - 1505))
        self.assertIsNotNone(preds[1]["home_rest_days"])

    def test_no_update_games_are_predicted_but_not_learned(self):
        games = self.season()
        frozen = frozenset(x["game_id"] for x in games[20:30])
        preds, final, _ = replay(games, no_update=frozen)
        self.assertEqual(len(preds), 60)
        changed = [dict(x, home_score=x["home_score"] + 50) if x["game_id"] in frozen else x for x in games]
        preds2, final2, _ = replay(changed, no_update=frozen)
        self.assertEqual(final, final2)          # their results never reach any rating
        self.assertEqual([p["p_home"] for p in preds], [p["p_home"] for p in preds2])

    def test_deterministic_version_id(self):
        self.assertEqual(EloParams().version_id(), EloParams().version_id())
        self.assertNotEqual(EloParams().version_id(), EloParams(k=25).version_id())


class RatingsStoreTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", teams.store_rows())

    def tearDown(self):
        self.store.close()

    def update(self):
        with RunLog(self.store, "ratings-update", {}) as run:
            final, preds = ratings.update(self.store, run)
        return run, final, preds

    def test_reader_skips_preseason_unfinished_and_uses_latest_observation(self):
        rows = [g(1, "BOS", "NYK", 110, 100), g(2, "LAL", "DEN", 100, 99, phase="preseason"),
                g(3, "MIA", "PHX", None, None, status="scheduled", day=1), g(4, "MIA", "PHX", 99, 99, day=2)]
        self.store.insert("games", rows)
        later = {**g(1, "BOS", "NYK", 100, 111), "id": "obs1b", "observed_at": (T0 + timedelta(days=9)).isoformat()}
        self.store.insert("games", later)       # a correction: NYK actually won
        finals = game_reader.finished_games(self.store)
        self.assertEqual([x["game_id"] for x in finals], ["espn:nba:game:1"])
        self.assertEqual(finals[0]["away_score"], 111)

    def test_update_writes_once_and_as_of_is_after_game(self):
        self.store.insert("games", [g(1, "BOS", "NYK", 110, 100), g(2, "BOS", "LAL", 99, 104, day=2)])
        run, final, preds = self.update()
        self.assertEqual(run.counts["ratings_new"], 4)
        rows = self.store.select("ratings", order_by="as_of", limit=100)
        self.assertEqual(rows[0]["as_of"][:16], (T0 + timedelta(hours=4)).isoformat()[:16])
        version = self.store.get("model_versions", {"version_id": EloParams().version_id()})
        self.assertEqual((version["kind"], version["status"]), ("elo", "challenger"))
        run, _, _ = self.update()
        self.assertEqual((run.counts.get("ratings_new"), run.counts["ratings_unchanged"]), (0, 4))
        self.assertEqual(len(self.store.select("ratings", limit=100)), 4)

    def test_new_game_appends_only_new_rows(self):
        self.store.insert("games", [g(1, "BOS", "NYK", 110, 100)])
        self.update()
        self.store.insert("games", [g(2, "BOS", "LAL", 99, 104, day=2)])
        run, _, _ = self.update()
        self.assertEqual(run.counts["ratings_new"], 2)


if __name__ == "__main__":
    unittest.main()
