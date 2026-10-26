"""Soccer in the loop (roadmap B8): baseline model, grid, run-slate, 90-minute settlement."""
from datetime import datetime, timedelta, timezone
import random
import unittest
from unittest import mock
from ninety.features.soccer import game_packet, history_as_of
from ninety.models import plugins
from ninety.models.soccer import SoccerGrid, regulation, replay
from ninety.run import forecast_soccer, settle
from ninety.runlog import RunLog
from ninety.sports.soccer import clubs
from ninety.store.local import LocalStore

T0 = datetime(2025, 8, 16, 14, 0, tzinfo=timezone.utc)
STRONG, WEAK, MID = "soc:team:382", "soc:team:337", "soc:team:363"     # Man City, Sunderland, Chelsea


def match(n, home, away, hg, ag, day, status="final", extra=False, reg=None, comp="EPL"):
    tip = T0 + timedelta(days=day)
    return {"id": f"o{n}", "game_id": f"espn:soc:game:{n}", "league_id": comp, "season": "2025-26",
            "phase": "regular", "scheduled_at": tip.isoformat(), "home_id": home, "away_id": away, "status": status,
            "home_score": hg if status == "final" else None, "away_score": ag if status == "final" else None,
            "neutral_site": False, "source": "t", "observed_at": (tip + timedelta(hours=3)).isoformat(),
            "raw": {"regulation_score": reg if reg is not None else ([hg, ag] if status == "final" else None),
                    "extra_time": extra}}


def season(n=60, seed=4):
    rng = random.Random(seed)
    strength = {STRONG: 0.6, MID: 0.1, WEAK: -0.5}
    rows = []
    for i in range(n):
        home, away = rng.sample(list(strength), 2)
        hg = sum(rng.random() < 0.13 * (1.3 + strength[home] - strength[away]) for _ in range(12))
        ag = sum(rng.random() < 0.11 * (1.3 + strength[away] - strength[home]) for _ in range(12))
        rows.append(match(i, home, away, hg, ag, day=3 * i))
    return rows


class ModelTest(unittest.TestCase):
    def test_strong_team_learned_and_no_future(self):
        games = season()
        rows = replay(games)
        self.assertEqual(replay(games[:30]), rows[:30])
        later = [r for r, g in zip(rows, games) if g["home_id"] == STRONG and g["away_id"] == WEAK][-1]
        self.assertGreater(later["home_exp"], later["away_exp"])

    def test_regulation_score_rules(self):
        self.assertEqual(regulation(match(1, STRONG, WEAK, 3, 2, 0, extra=True, reg=[3, 0])), (3, 0))
        self.assertIsNone(regulation(match(1, STRONG, WEAK, 3, 2, 0, extra=True, reg=[None, None])))
        self.assertEqual(regulation(match(1, STRONG, WEAK, 1, 1, 0)), (1, 1))

    def test_grid_consistency(self):
        g = SoccerGrid(1.8, 0.9)
        h, d, a = g.one_x_two()
        self.assertAlmostEqual(h + d + a, 1.0, places=9)
        self.assertGreater(h, a)
        over, under, push = g.total(2.5)
        self.assertAlmostEqual(over + under + push, 1.0, places=9)
        self.assertEqual(push, 0)
        self.assertGreater(g.total(2)[2], 0)                         # whole line can push
        self.assertAlmostEqual(g.spread("home", -0.5)[0], h, places=9)  # "-0.5" == home wins
        self.assertLess(g.btts(), 1.0)
        self.assertAlmostEqual(SoccerGrid(1.2, 1.2).one_x_two()[0], SoccerGrid(1.2, 1.2).one_x_two()[2], places=9)


class LoopTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.store.upsert("teams", clubs.store_rows())
        self.history = season()
        self.store.insert("games", self.history)
        last = max(datetime.fromisoformat(g["scheduled_at"]) for g in self.history)
        self.tip = last + timedelta(days=3)
        self.game = match(999, STRONG, WEAK, None, None, (self.tip - T0).days, status="scheduled")
        self.game["observed_at"] = (self.tip - timedelta(days=1)).isoformat()
        self.store.insert("games", self.game)
        self.cutoff = self.tip - timedelta(hours=2)

    def tearDown(self):
        self.store.close()

    def run_slate(self, now=None):
        with mock.patch.object(forecast_soccer.slate, "pull", lambda *a, **k: [dict(self.game)]):
            with RunLog(self.store, "run-slate", {}) as run:
                _, rows, refused = forecast_soccer.run_slate(self.store, run, "EPL", "d", now=now or self.cutoff)
        return run, rows, refused

    def test_rows_and_idempotent(self):
        run, rows, _ = self.run_slate()
        one = [r for r in rows if r["market_type"] == "1x2"]
        self.assertEqual({r["selection"] for r in one}, {STRONG, WEAK, "draw"})
        self.assertAlmostEqual(sum(r["probability"] for r in one), 1.0, places=5)
        self.assertEqual(sorted({r["line"] for r in rows if r["market_type"] == "total"}), [1.5, 2.5, 3.5])
        btts = {r["selection"]: r["probability"] for r in rows if r["market_type"] == "btts"}
        self.assertAlmostEqual(btts["btts_yes"] + btts["btts_no"], 1.0, places=5)
        run, _, _ = self.run_slate(now=self.cutoff + timedelta(minutes=5))
        self.assertEqual(run.counts.get("forecasts_new"), 0)

    def test_low_data_flag_for_unknown_club(self):
        packet = game_packet(self.store, dict(self.game, away_id="soc:team:4411"), self.cutoff)
        self.assertTrue(any("few matches known (0)" in m for m in packet["missing"]))

    def test_history_respects_cutoff(self):
        early = history_as_of(self.history, T0 + timedelta(days=10))
        self.assertEqual(len(early), 4)                              # days 0, 3, 6, 9 known by day 10

    def finish(self, hg, ag, extra=False, reg=None):
        final = dict(self.game, id="final", status="final", home_score=hg, away_score=ag,
                     observed_at=(self.tip + timedelta(hours=3)).isoformat(),
                     raw={"regulation_score": reg if reg is not None else [hg, ag], "extra_time": extra})
        with mock.patch("ninety.sports.soccer.slate.pull", lambda *a, **k: [final]),                 mock.patch("ninety.sports.soccer.boxscore.pull", lambda *a, **k: {"stored": 0, "failed": 0}):
            with RunLog(self.store, "settle", {}) as run:
                _, reviews = settle.settle_soccer(self.store, run, "EPL", "d", now=self.tip + timedelta(hours=4))
        return run, {r["forecast_id"]: r for r in reviews}

    def test_settle_on_90_minutes(self):
        _, rows, _ = self.run_slate()
        run, reviews = self.finish(3, 2, extra=True, reg=[2, 2])     # 2-2 at 90 minutes, 3-2 after extra time
        by = {(r["market_type"], r["selection"], r["line"]): reviews[r["forecast_id"]]["outcome"] for r in rows}
        self.assertEqual(by[("1x2", "draw", None)], "win")            # draw at 90 minutes
        self.assertEqual(by[("1x2", STRONG, None)], "loss")
        self.assertEqual(by[("btts", "btts_yes", None)], "win")
        self.assertEqual(by[("total", "over", 3.5)], "win")           # 4 goals at 90
        result = self.store.select("results")[0]
        self.assertEqual((result["home_score"], result["details"]["final_home"]), (2, 3))

    def test_unknown_90_minute_score_left_unresolved(self):
        self.run_slate()
        run, reviews = self.finish(3, 2, extra=True, reg=[None, None])
        self.assertEqual(reviews, {})
        self.assertEqual(run.counts["games_unresolved"], 1)

    def test_plugin_registered(self):
        self.assertIn("soccer_poisson", plugins.PLUGINS)


if __name__ == "__main__":
    unittest.main()


class LeagueStrengthTest(unittest.TestCase):
    def test_strength_only_in_cross_league_games(self):
        # same two clubs, same scores: a domestic meeting ignores league strength, a cup meeting uses it
        dom = [match(i, STRONG, WEAK, 1, 1, day=i) for i in range(3)]
        cup = dict(match(9, STRONG, "soc:team:510", 1, 1, day=10, comp="UCL"))       # Viking (Norway)
        nor = [match(20 + i, "soc:team:510", "soc:team:9999", 2, 0, day=i, comp="ELITESERIEN") for i in range(3)]
        rows = replay(dom + nor + [cup])
        cup_row = next(r for r in rows if r["game_id"] == cup["game_id"])
        self.assertGreater(cup_row["home_exp"], cup_row["away_exp"])                 # EPL side favoured despite Viking's wins


class LineupLoopTest(unittest.TestCase):
    """C16: a version with lineup_weight reads the published XI; no XI = no adjustment, said so."""
    def setUp(self):
        from ninety.models.soccer import SoccerParams
        self.store = LocalStore()
        self.store.upsert("teams", clubs.store_rows())
        self.history = season()
        self.store.insert("games", self.history)
        last = max(datetime.fromisoformat(g["scheduled_at"]) for g in self.history)
        self.tip = last + timedelta(days=3)
        self.game = match(999, STRONG, WEAK, None, None, (self.tip - T0).days, status="scheduled")
        self.game["observed_at"] = (self.tip - timedelta(days=1)).isoformat()
        self.store.insert("games", self.game)
        self.cutoff = self.tip - timedelta(hours=2)
        params = SoccerParams(lineup_weight=0.5)
        self.store.insert("model_versions", {"version_id": params.version_id(), "league_id": "EPL", "kind": "soccer_poisson",
                                             "params": params.as_dict(), "status": "champion"})
        squad = [f"espn:soc:player:{i}" for i in range(1, 17)]
        self.squad = squad
        self.store.upsert("players", [{"player_id": p, "league_id": "EPL", "name": p, "position": None,
                                       "provider_ids": {}, "last_team_id": STRONG, "last_seen_at": None} for p in squad])
        logs = []
        for g in self.history:
            if STRONG in (g["home_id"], g["away_id"]):
                for i, p in enumerate(squad):
                    logs.append({"id": f"l:{g['game_id']}:{i}", "game_id": g["game_id"], "player_id": p, "team_id": STRONG,
                                 "starter": i < 11, "did_not_play": i >= 11, "minutes_seconds": 5400 if i < 11 else None,
                                 "minutes_precision": "derived_from_events", "stats": {}, "source": "t",
                                 "observed_at": g["observed_at"]})
        for i in range(0, len(logs), 400):
            self.store.insert("player_game_logs", logs[i:i + 400])

    def tearDown(self):
        self.store.close()

    def forecast(self, now):
        with RunLog(self.store, "run-slate", {}) as run:
            rows, _ = forecast_soccer.forecast_games(self.store, run, [dict(self.game)], now)
        return {r["selection"]: r for r in rows if r["market_type"] == "1x2"}

    def publish(self, starters, at):
        self.store.insert("availability", [{"id": f"a{at}{p}", "league_id": "EPL", "game_id": self.game["game_id"],
                                            "player_id": p, "team_id": STRONG, "status": "starting", "detail": "starting XI",
                                            "source": "t", "source_published_at": None, "raw": {}, "observed_at": at}
                                           for p in starters])

    def test_xi_read_before_cutoff_only(self):
        self.assertTrue(forecast_soccer.uses_lineups(self.store, "EPL"))
        before = self.forecast(self.cutoff)
        self.assertEqual(before[STRONG]["inputs"]["xi_share"], {STRONG: None, WEAK: None})
        self.assertTrue(any("starting XI not published" in m for m in before[STRONG]["missing"]))
        self.assertFalse(any(m.startswith("lineups and injuries") for m in before[STRONG]["missing"]))
        rotated = self.squad[5:16]                                      # 5 regulars rested
        self.publish(rotated, (self.cutoff + timedelta(minutes=30)).isoformat())
        again = self.forecast(self.cutoff)                              # XI published AFTER this cutoff: unseen
        self.assertEqual(again[STRONG]["inputs"]["xi_share"][STRONG], None)
        later = self.forecast(self.cutoff + timedelta(minutes=45))
        self.assertLess(later[STRONG]["inputs"]["xi_share"][STRONG], 1.0)
        self.assertLess(later[STRONG]["probability"], before[STRONG]["probability"])
        self.assertNotEqual(later[STRONG]["forecast_id"], before[STRONG]["forecast_id"])   # new inputs, new frozen row
