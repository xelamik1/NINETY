"""Totals model (roadmap P2.3). Synthetic games, no network."""
import math
import random
import unittest
from unittest import mock
from ninety.models import boxsums, totals, trainer
from ninety.models.totals import TotalsParams
from ninety.runlog import RunLog
from ninety.sports.nba import teams
from ninety.store.local import LocalStore
from tests.test_trainer import synthetic_games

SMALL = [TotalsParams(rate_lr=r, carry_over=c) for r in (0.03, 0.1) for c in (0.5, 0.9)]


def boxes_for(games, poss=100.0, missing=()):
    out = {}
    for g in games:
        for side in ("home", "away"):
            key = (g["game_id"], g[f"{side}_id"])
            out[key] = None if g["game_id"] in missing else {"possessions": poss}
    return out


def log(game_id, player, team, stats, dnp=False, observed="2026-01-01T00:00:00+00:00"):
    return {"id": f"pgl:{game_id}:{player}:{observed}", "game_id": game_id, "player_id": f"espn:nba:player:{player}",
            "team_id": team, "starter": True, "did_not_play": dnp, "minutes_seconds": None if dnp else 1800,
            "minutes_precision": "minutes", "stats": stats, "source": "test", "observed_at": observed}


class CrpsTest(unittest.TestCase):
    def test_known_values(self):
        # CRPS of N(0,1) at its mean = (sqrt(2) - 1) / sqrt(pi)
        self.assertAlmostEqual(totals.crps_normal(0, 0, 1), (math.sqrt(2) - 1) / math.sqrt(math.pi))
        self.assertGreater(totals.crps_normal(10, 0, 1), totals.crps_normal(1, 0, 1))
        self.assertAlmostEqual(totals.crps_normal(220, 230, 15), totals.crps_normal(240, 230, 15))


class BoxSumsTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", teams.store_rows())
        for p in ("1", "2", "3", "4"):
            self.store.upsert("players", {"player_id": f"espn:nba:player:{p}", "league_id": "NBA", "name": p})

    def bench(self, team):
        """DNP lines so a team's box has the full-feed size (boxsums.MIN_LINES)."""
        rows = []
        for i in range(boxsums.MIN_LINES):
            pid = f"{team[-3:]}{i}"
            self.store.upsert("players", {"player_id": f"espn:nba:player:{pid}", "league_id": "NBA", "name": pid})
            rows.append(log("g1", pid, team, {}, dnp=True))
        self.store.insert("player_game_logs", rows)

    def tearDown(self):
        self.store.close()

    def test_sums_dnp_and_missing(self):
        full = {"pts": 20, "fga": 15, "fta": 5, "oreb": 2, "tov": 3}
        self.store.insert("player_game_logs", [
            log("g1", "1", "nba:team:BOS", full), log("g1", "2", "nba:team:BOS", {k: None for k in full}, dnp=True),
            log("g1", "3", "nba:team:NYK", full), log("g1", "4", "nba:team:NYK", {**full, "oreb": None})])
        self.assertIsNone(boxsums.team_boxes(self.store)[("g1", "nba:team:BOS")])   # 2 lines = partial feed (F12)
        self.bench("nba:team:BOS")
        self.bench("nba:team:NYK")
        boxes = boxsums.team_boxes(self.store)
        self.assertEqual(boxes[("g1", "nba:team:BOS")]["possessions"], 15 - 2 + 3 + 0.44 * 5)
        self.assertIsNone(boxes[("g1", "nba:team:NYK")])      # one missing count -> unavailable, not zero

    def test_latest_observation_wins(self):
        self.store.insert("player_game_logs", [
            log("g1", "1", "nba:team:BOS", {"pts": 10, "fga": 10, "fta": 0, "oreb": 0, "tov": 0}),
            log("g1", "1", "nba:team:BOS", {"pts": 12, "fga": 11, "fta": 0, "oreb": 0, "tov": 0},
                observed="2026-01-02T00:00:00+00:00")])
        self.bench("nba:team:BOS")
        self.assertEqual(boxsums.team_boxes(self.store)[("g1", "nba:team:BOS")]["pts"], 12)


class ReplayTest(unittest.TestCase):
    def test_first_game_is_league_average(self):
        g = synthetic_games()[:1]
        (row,) = totals.replay(g, boxes_for(g))
        self.assertAlmostEqual(row["exp_total"], 2 * totals.START_PACE * totals.START_RATE / 100)
        self.assertAlmostEqual(row["exp_margin"], totals.START_PACE * TotalsParams().home_edge / 100)

    def test_no_future_information_and_order(self):
        games = synthetic_games()
        boxes = boxes_for(games)
        full = totals.replay(games, boxes)
        self.assertEqual(totals.replay(games[:100], boxes), full[:100])
        shuffled = games[:]
        random.Random(2).shuffle(shuffled)
        self.assertEqual(totals.replay(shuffled, boxes), full)

    def test_early_boost_moves_strength_not_scoring_level(self):
        # C18: a faster early-season strength update changes margins, never the game totals
        games = synthetic_games()[:200]
        boxes = boxes_for(games)
        plain = totals.replay(games, boxes)
        boosted = totals.replay(games, boxes, TotalsParams(early_boost=1.0, early_games=20))
        for p, q in zip(plain, boosted):
            self.assertAlmostEqual(p["exp_total"], q["exp_total"], places=9)
        self.assertTrue(any(abs(p["exp_margin"] - q["exp_margin"]) > 1e-6 for p, q in zip(plain, boosted)))
        self.assertEqual(totals.replay(games, boxes, TotalsParams(early_boost=0.0)), plain)
        self.assertNotIn("early_boost", TotalsParams().as_dict())       # pre-C18 version ids unchanged
        self.assertNotEqual(TotalsParams(early_boost=1.0).version_id(), TotalsParams().version_id())

    def test_luck_adjustment_moves_scoring_level_not_strength(self):
        # C19: three-point luck changes what totals learn, never the margins
        games = synthetic_games()[:200]
        boxes = boxes_for(games)
        for key, box in boxes.items():
            if box is not None:
                box["fg3a"], box["fg3m"] = 35, 17 if key[1] == "nba:team:ATL" else 12     # ATL shoots hot
        plain = totals.replay(games, boxes)
        luck = totals.replay(games, boxes, TotalsParams(luck_weight=0.75))
        for p, q in zip(plain, luck):
            self.assertAlmostEqual(p["exp_margin"], q["exp_margin"], places=9)
        self.assertTrue(any(abs(p["exp_total"] - q["exp_total"]) > 1e-6 for p, q in zip(plain, luck)))
        no_threes = {k: (None if v is None else {x: y for x, y in v.items() if x not in ("fg3a", "fg3m")})
                     for k, v in boxes.items()}
        self.assertEqual(totals.replay(games, no_threes, TotalsParams(luck_weight=0.75)), totals.replay(games, no_threes))
        self.assertNotIn("luck_weight", TotalsParams().as_dict())

    def test_back_to_back_costs_margin_not_total(self):
        # C21: the 2nd night of a back-to-back moves the margin toward the rested side; totals unchanged
        first = {"game_id": "b1", "season": "2025-26", "scheduled_at": "2025-11-01T23:30:00+00:00",
                 "home_id": "nba:team:ATL", "away_id": "nba:team:BOS", "home_score": 110, "away_score": 105}
        second = {**first, "game_id": "b2", "scheduled_at": "2025-11-02T23:30:00+00:00", "away_id": "nba:team:CHI"}
        late = {**first, "game_id": "b3", "scheduled_at": "2025-11-03T03:30:00+00:00",     # 10:30 PM ET on Nov 2
                "home_id": "nba:team:DEN", "away_id": "nba:team:BOS"}
        games = [first, second, late]
        boxes = boxes_for(games)
        plain = {r["game_id"]: r for r in totals.replay(games, boxes)}
        tired = {r["game_id"]: r for r in totals.replay(games, boxes, TotalsParams(b2b_edge=3.0))}
        self.assertAlmostEqual(tired["b1"]["exp_margin"], plain["b1"]["exp_margin"], places=9)     # nobody tired
        self.assertAlmostEqual(tired["b2"]["exp_margin"], plain["b2"]["exp_margin"] - 3.0, places=6)   # ATL at home, tired
        self.assertAlmostEqual(tired["b3"]["exp_margin"], plain["b3"]["exp_margin"] + 3.0, places=1)   # BOS away, tired
        for gid in plain:
            self.assertAlmostEqual(tired[gid]["exp_total"], plain[gid]["exp_total"], places=6)
        self.assertNotIn("b2b_edge", TotalsParams().as_dict())

    def test_high_scoring_team_rises(self):
        games = synthetic_games()[:60]
        for g in games:
            if g["home_id"] == "nba:team:ATL":
                g["home_score"] += 30
        rows = totals.replay(games, boxes_for(games))
        later = [r for r, g in zip(rows, games) if g["home_id"] == "nba:team:ATL"]
        self.assertGreater(later[-1]["exp_home"], later[0]["exp_home"])

    def test_missing_box_falls_back_to_points(self):
        games = synthetic_games()[:40]
        rows = totals.replay(games, boxes_for(games, missing={g["game_id"] for g in games}))
        self.assertTrue(all(not r["possessions_known"] for r in rows))
        self.assertTrue(all(math.isfinite(r["exp_total"]) for r in rows))


class TrainTotalsTest(unittest.TestCase):
    def test_locked_results_do_not_choose_settings(self):
        games = synthetic_games()
        boxes = boxes_for(games)
        report = trainer.train_totals(games, boxes, grid=SMALL)
        self.assertEqual(report["locked"]["total"]["n"], 72)
        self.assertIn("crps", report["baselines"]["locked"]["total"])
        labels = trainer.split(games)
        changed = [dict(g, home_score=g["home_score"] + 40) if labels[g["game_id"]] == "locked" else g for g in games]
        self.assertEqual(trainer.train_totals(changed, boxes, grid=SMALL)["params"], report["params"])

    def test_registered_as_totals_challenger(self):
        store = LocalStore()
        try:
            store.upsert("teams", teams.store_rows())
            store.insert("games", synthetic_games())
            with mock.patch.object(trainer, "totals_candidates", lambda: iter(SMALL)):
                with RunLog(store, "train", {}) as run:
                    version_id, report = trainer.run_totals_training(store, run)
            row = store.get("model_versions", {"version_id": version_id})
            self.assertEqual((row["kind"], row["status"]), ("totals", "challenger"))
            self.assertIn("sigma_total", row["params"])
            self.assertEqual(row["training"]["possessions_known_share"], 0.0)   # no box scores stored here
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()


class OvertimeTest(unittest.TestCase):
    def games(self, ot_period):
        rows = synthetic_games()[:30]
        for g in rows:
            g["period"] = 4
        rows[5] = dict(rows[5], period=ot_period)            # one game goes to overtime
        return rows

    def test_ot_game_does_not_inflate_pace_when_adjusted(self):
        rows = self.games(6)                                  # double overtime: 58 minutes
        boxes = boxes_for(rows, poss=100.0)
        boxes.update({(rows[5]["game_id"], rows[5][s]): {"possessions": 121.0} for s in ("home_id", "away_id")})
        plain = totals.replay(rows, boxes, TotalsParams())
        adjusted = totals.replay(rows, boxes, TotalsParams(ot_adjust=True))
        self.assertEqual(plain[:6], adjusted[:6])             # identical up to and including that game
        later_plain = [r["exp_total"] for r in plain[6:]]
        later_adj = [r["exp_total"] for r in adjusted[6:]]
        self.assertLess(sum(later_adj), sum(later_plain))     # 121 poss in 58 min ~ 100 per 48: no pace jump

    def test_default_behaviour_unchanged_and_missing_period(self):
        rows = synthetic_games()[:30]                         # no period field at all
        boxes = boxes_for(rows)
        self.assertEqual(totals.replay(rows, boxes, TotalsParams(ot_adjust=True)),
                         totals.replay(rows, boxes, TotalsParams()))   # no OT known = treated as 48 minutes
