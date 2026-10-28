"""Baseline props (roadmap B7): plug-in maths, packet histories, run-slate rows, settlement."""
from datetime import datetime, timedelta, timezone
import unittest
from unittest import mock
from ninety.features.nba import game_packet
from ninety.models import props
from ninety.run import forecast, settle
from ninety.runlog import RunLog
from ninety.sports.nba import teams
from ninety.store.local import LocalStore

T0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
HOME, AWAY = "nba:team:BOS", "nba:team:NYK"


def build_store(n_games=8, star_minutes=36, star_pts=30, bench_minutes=12):
    store = LocalStore()
    store.upsert("teams", teams.store_rows())
    players = {"star": HOME, "bench": HOME, "rookie": HOME, "away1": AWAY}
    store.upsert("players", [{"player_id": f"espn:nba:player:{p}", "league_id": "NBA", "name": p.title()}
                             for p in players])
    games, logs = [], []
    for i in range(n_games):
        tip = T0 + timedelta(days=2 * i)
        gid = f"espn:nba:game:{i}"
        games.append({"id": f"o{i}", "game_id": gid, "league_id": "NBA", "season": "2025-26", "phase": "regular",
                      "scheduled_at": tip.isoformat(), "home_id": HOME, "away_id": AWAY, "status": "final",
                      "home_score": 110 + i, "away_score": 100, "neutral_site": False, "source": "t",
                      "observed_at": (tip + timedelta(hours=5)).isoformat()})
        rows = [("star", star_minutes, star_pts, False), ("bench", bench_minutes, 4, False),
                ("away1", 30, 15, False)]
        if i >= n_games - 2:
            rows.append(("rookie", 10, 3, False))          # only 2 games: too few to forecast
        if i == 3:
            rows[1] = ("bench", None, None, True)           # a DNP
        for name, minutes, pts, dnp in rows:
            logs.append({"id": f"pgl-{i}-{name}", "game_id": gid, "player_id": f"espn:nba:player:{name}",
                         "team_id": players[name], "starter": name == "star", "did_not_play": dnp,
                         "minutes_seconds": None if minutes is None else minutes * 60, "minutes_precision": "minutes",
                         "stats": {"pts": pts, "reb": None if dnp else 5, "ast": None if dnp else 3,
                                   "fg3m": None if dnp else 1},
                         "source": "t", "observed_at": (tip + timedelta(hours=5)).isoformat()})
    store.insert("games", games)
    store.insert("player_game_logs", logs)
    upcoming = {"id": "up", "game_id": "espn:nba:game:up", "league_id": "NBA", "season": "2025-26",
                "phase": "regular", "scheduled_at": (T0 + timedelta(days=2 * n_games)).isoformat(),
                "home_id": HOME, "away_id": AWAY, "status": "scheduled", "home_score": None, "away_score": None,
                "neutral_site": False, "source": "t", "observed_at": (T0 + timedelta(days=2 * n_games - 1)).isoformat()}
    store.insert("games", upcoming)
    return store, upcoming


def cutoff(game):
    return datetime.fromisoformat(game["scheduled_at"]) - timedelta(hours=2)


class PropsModelTest(unittest.TestCase):
    def setUp(self):
        self.store, self.game = build_store()
        self.packet = game_packet(self.store, self.game, cutoff(self.game))

    def tearDown(self):
        self.store.close()

    def test_pmf_valid_and_star_above_bench(self):
        star, info = props.predict_player(self.packet, HOME, "espn:nba:player:star", "pts")
        bench, _ = props.predict_player(self.packet, HOME, "espn:nba:player:bench", "pts")
        self.assertAlmostEqual(sum(star.pmf), 1.0, places=6)
        self.assertGreater(props.mean(star), props.mean(bench))
        self.assertEqual(info["games_used"], 8)
        line = props.main_line(star)
        self.assertEqual(line % 1, 0.5)
        self.assertLess(abs(star.prob_over(line) - 0.5), 0.1)

    def test_shrinkage_toward_league_rate(self):
        _, info = props.predict_player(self.packet, HOME, "espn:nba:player:star", "pts")
        own = 30 / 36
        self.assertLess(info["rate_per_min"], own)                 # pulled down toward league average
        self.assertGreater(info["rate_per_min"], info["league_rate"])

    def test_more_minutes_more_points(self):
        low_store, game = build_store(star_minutes=24)
        try:
            low = props.predict_player(game_packet(low_store, game, cutoff(game)), HOME, "espn:nba:player:star", "pts")[0]
        finally:
            low_store.close()
        high = props.predict_player(self.packet, HOME, "espn:nba:player:star", "pts")[0]
        self.assertGreater(props.mean(high), props.mean(low))

    def test_out_and_thin_history_not_forecast(self):
        self.assertEqual(props.predict_player(self.packet, HOME, "espn:nba:player:rookie", "pts")[1],
                         "not enough recent games")
        snap = (cutoff(self.game) - timedelta(minutes=30)).isoformat()
        self.store.insert("availability", [
            {"id": "m", "league_id": "NBA", "team_id": HOME, "status": "team_snapshot", "source": "espn_unofficial",
             "observed_at": snap},
            {"id": "o", "league_id": "NBA", "team_id": HOME, "player_id": "espn:nba:player:star", "status": "out",
             "source": "espn_unofficial", "observed_at": snap}])
        packet = game_packet(self.store, self.game, cutoff(self.game))
        self.assertEqual(props.predict_player(packet, HOME, "espn:nba:player:star", "pts"), (None, "listed out"))

    def test_dnp_counts_against_p_play(self):
        _, info = props.predict_player(self.packet, HOME, "espn:nba:player:bench", "pts")
        self.assertAlmostEqual(info["p_play"], 7 / 8, places=3)

    def test_pra_uses_all_three(self):
        pra, _ = props.predict_player(self.packet, HOME, "espn:nba:player:star", "pra")
        pts, _ = props.predict_player(self.packet, HOME, "espn:nba:player:star", "pts")
        self.assertGreater(props.mean(pra), props.mean(pts))

    def test_history_respects_cutoff(self):
        early = game_packet(self.store, self.game, T0 + timedelta(days=5))      # games on days 0, 2, 4 known
        self.assertEqual(len(early["players"][HOME]["espn:nba:player:star"]), 3)


class PropsPipelineTest(unittest.TestCase):
    def setUp(self):
        self.store, self.game = build_store()

    def tearDown(self):
        self.store.close()

    def run_slate(self, now=None):
        with mock.patch.object(forecast.slate, "pull", lambda *a, **k: [dict(self.game)]):
            with RunLog(self.store, "run-slate", {}) as run:
                rows, _ = forecast.run_slate(self.store, run, "d", now=now or cutoff(self.game), explain=False)
        return rows

    def test_rows_once_per_player_stat_and_not_per_horizon(self):
        rows = [r for r in self.run_slate() if r["market_type"].startswith("player_")]
        self.assertEqual(len(rows), 3 * 5)                         # star, bench, away1 x 5 stats; rookie skipped
        r = next(x for x in rows if x["player_id"] == "espn:nba:player:star" and x["market_type"] == "player_points")
        d = r["distribution"]
        self.assertAlmostEqual(sum(d["probs"]), 1.0, places=3)
        later = self.run_slate(now=datetime.fromisoformat(self.game["scheduled_at"]) - timedelta(minutes=10))
        self.assertEqual([x for x in later if x["market_type"].startswith("player_")
                          and x["forecast_id"] not in {y["forecast_id"] for y in rows}], [])

    def finish(self, star_pts=None, star_dnp=False, star_minutes=36):
        tip = datetime.fromisoformat(self.game["scheduled_at"])
        observed = (tip + timedelta(hours=4)).isoformat()
        final = dict(self.game, id="up-final", status="final", home_score=111, away_score=99, observed_at=observed)
        if star_pts is not None or star_dnp:
            self.store.insert("player_game_logs", {
                "id": "pgl-up-star", "game_id": self.game["game_id"], "player_id": "espn:nba:player:star",
                "team_id": HOME, "starter": True, "did_not_play": star_dnp,
                "minutes_seconds": None if star_dnp else star_minutes * 60, "minutes_precision": "minutes",
                "stats": {"pts": star_pts, "reb": 4, "ast": 2, "fg3m": 1}, "source": "t", "observed_at": observed})
        with mock.patch.object(settle.slate, "pull", lambda *a, **k: [final]), \
                mock.patch.object(settle.boxscore, "pull", lambda *a, **k: {"stored": 0, "failed": 0}):
            with RunLog(self.store, "settle", {}) as run:
                _, reviews = settle.settle(self.store, run, "d", now=tip + timedelta(hours=5))
        return {(r["forecast_id"]): r for r in reviews}

    def star_points(self, rows):
        return next(x for x in rows if x["player_id"] == "espn:nba:player:star" and x["market_type"] == "player_points")

    def test_settle_props_win_loss_void_unresolved(self):
        rows = self.run_slate()
        star = self.star_points(rows)
        reviews = self.finish(star_pts=int(star["line"] + 1.5))
        self.assertEqual(reviews[star["forecast_id"]]["outcome"], "win")
        bench = next(x for x in rows if x["player_id"] == "espn:nba:player:bench" and x["market_type"] == "player_points")
        self.assertNotIn(bench["forecast_id"], reviews)              # no box line yet: unresolved, nothing written

    def test_dnp_is_void(self):
        rows = self.run_slate()
        reviews = self.finish(star_dnp=True)
        self.assertEqual(reviews[self.star_points(rows)["forecast_id"]]["outcome"], "void")

    def test_minutes_far_off_is_opportunity_error(self):
        snap = (cutoff(self.game) - timedelta(minutes=30)).isoformat()      # injury list known: not a data gap
        self.store.insert("availability", [
            {"id": f"m-{t}", "league_id": "NBA", "team_id": t, "status": "team_snapshot",
             "source": "espn_unofficial", "observed_at": snap} for t in (HOME, AWAY)])
        rows = self.run_slate()
        reviews = self.finish(star_pts=8, star_minutes=12)            # blowout / injury: 12 minutes
        self.assertEqual(reviews[self.star_points(rows)["forecast_id"]]["error_class"], "opportunity")


if __name__ == "__main__":
    unittest.main()


class RoleMinutesTest(unittest.TestCase):
    """C5c: minutes follow tonight's CONFIRMED role; unknown or projected starters change nothing."""
    def packet(self, starters=None, kind="confirmed"):
        rows = []
        for i in range(8):     # 4 games starting at 34 min, 4 off the bench at 20 min
            start = i % 2 == 0
            rows.append({"game_id": f"g{i}", "did_not_play": False, "minutes": 34.0 if start else 20.0, "starter": start,
                         "stats": {s: 10 for s in props.STATS}})
        bench = [{"game_id": f"g{i}", "did_not_play": False, "minutes": 18.0, "starter": False,
                  "stats": {s: 5 for s in props.STATS}} for i in range(8)]
        avail = {} if starters is None else {HOME: {"starters": starters, "starters_kind": kind, "injuries": []}}
        return {"availability": avail, "players": {HOME: {"swing": rows, "sixth": bench}},
                "team_recent_games": {HOME: [f"g{i}" for i in range(8)]}, "prop_priors": {s: 0.4 for s in props.STATS},
                "player_long": {}}

    def minutes(self, packet, player, params):
        _, info = props.predict_player(packet, HOME, player, "pts", params)
        return info["minutes_mean"], info.get("minutes_basis")

    def test_role_from_confirmed_starters(self):
        on = props.PropsParams(role_minutes=True, new_starter_bump=6.0)
        five = ["swing", "a", "b", "c", "d"]
        self.assertEqual(self.minutes(self.packet(five), "swing", on), (34.0, "starter"))
        self.assertEqual(self.minutes(self.packet(["a", "b", "c", "d", "e"]), "swing", on), (20.0, "bench"))
        self.assertEqual(self.minutes(self.packet(["sixth", "a", "b", "c", "d"]), "sixth", on), (24.0, "new starter"))

    def test_unknown_or_projected_changes_nothing(self):
        on = props.PropsParams(role_minutes=True, new_starter_bump=6.0)
        off = props.PropsParams()
        self.assertEqual(self.minutes(self.packet(), "swing", on), (27.0, "recent"))
        self.assertEqual(self.minutes(self.packet(["swing", "a", "b", "c", "d"], kind="projected"), "swing", on), (27.0, "recent"))
        self.assertEqual(self.minutes(self.packet(["swing", "a", "b", "c", "d"]), "swing", off), (27.0, None))   # old inputs unchanged
        self.assertNotIn("role_minutes", off.as_dict())                    # old version ids unchanged
        self.assertNotEqual(on.version_id(), off.version_id())


class ThreesLuckTest(unittest.TestCase):
    """C19b: a hot three-point stretch is discounted against the player's OWN long-run 3P%."""
    def packet(self, made):
        rows = [{"game_id": f"g{i}", "did_not_play": False, "minutes": 30.0, "starter": True, "fg3a": 8,
                 "stats": {"pts": 20 + 3 * (made - 3), "reb": 4, "ast": 3, "fg3m": made, "pra": 27 + 3 * (made - 3)}}
                for i in range(8)]
        long = {"minutes": 1200.0, "games": 40, "pts": 800.0, "reb": 160.0, "ast": 120.0, "fg3m": 120.0, "pra": 1080.0,
                "fg3a_long": 320.0, "fg3m_long": 120.0}                 # a 37.5% shooter long-run
        return {"availability": {}, "players": {HOME: {"p": rows}}, "team_recent_games": {HOME: [f"g{i}" for i in range(8)]},
                "prop_priors": {s: 0.5 for s in props.STATS}, "player_long": {"p": long}}

    def rate(self, made, params, stat="pts"):
        return props.predict_player(self.packet(made), HOME, "p", stat, params)[1]["rate_per_min"]

    def test_hot_streak_discounted_normal_shooting_untouched(self):
        on = props.PropsParams(luck_weight=0.75)
        self.assertLess(self.rate(6, on), self.rate(6, props.PropsParams()))         # 6 of 8: far above his 37.5%
        self.assertAlmostEqual(self.rate(3, on), self.rate(3, props.PropsParams()), places=2)   # 3 of 8 ~ his level
        self.assertEqual(self.rate(6, on, "reb"), self.rate(6, props.PropsParams(), "reb"))    # rebounds unaffected
        self.assertNotIn("luck_weight", props.PropsParams().as_dict())


class OpponentTest(ThreesLuckTest):
    """C20: rates scale with what tonight's opponent allows of the stat; unknown opponent = no change."""
    def info(self, allowed, params):
        packet = {**self.packet(3), "home_id": HOME, "away_id": AWAY, "allowed": allowed}
        return props.predict_player(packet, HOME, "p", "pts", params)[1]

    def test_soft_defence_raises_rate_unknown_leaves_it(self):
        on, off = props.PropsParams(opponent_weight=0.5), props.PropsParams()
        base = self.info({}, off)["rate_per_min"]
        soft = self.info({AWAY: {"pts": 1.10, "games": 15}}, on)
        self.assertAlmostEqual(soft["rate_per_min"], base * 1.05, places=3)
        self.assertEqual(soft["opponent_allows"], 1.10)
        own_side = self.info({HOME: {"pts": 1.10, "games": 15}}, on)        # his OWN team's defence: irrelevant
        self.assertEqual(own_side["rate_per_min"], base)
        self.assertIsNone(own_side["opponent_allows"])
        self.assertNotIn("opponent_allows", self.info({}, off))
        self.assertNotIn("opponent_weight", off.as_dict())


class AllowedRatiosTest(unittest.TestCase):
    def test_ratio_vs_league_and_missing_games_left_out(self):
        from ninety.features.nba import allowed_ratios
        history, by_game = [], {}
        for i in range(6):
            gid = f"g{i}"
            history.append({"game_id": gid, "home_id": HOME, "away_id": AWAY})
            def row(team, pts):
                return {"team_id": team, "did_not_play": False, "minutes_seconds": 1800,
                        "stats": {"pts": pts, "reb": 5, "ast": 5, "fg3m": 1}}
            by_game[gid] = [row(HOME, 120), row(AWAY, 100 if i else None)]       # AWAY's first game: pts missing
        out = allowed_ratios(history, by_game, (HOME, AWAY, "nba:team:LAL"))
        self.assertEqual(out[AWAY]["games"], 6)                       # AWAY allowed HOME's 120 six times
        self.assertAlmostEqual(out[AWAY]["pts"], 120 / ((6 * 120 + 5 * 100) / 11), places=3)
        self.assertEqual(out[HOME]["games"], 5)                       # the game with missing points is left out
        self.assertNotIn("nba:team:LAL", out)                         # no games: unknown, not 1.0
        history = history[:4]
        self.assertNotIn(HOME, allowed_ratios(history, by_game, (HOME,)))    # 3 complete games < 5


class BlowoutTest(ThreesLuckTest):
    """C23: a big expected margin trims a 30-minute player's minutes and adds to a bench player's."""
    def minutes(self, margin, params, played=30.0):
        packet = self.packet(3)
        for r in packet["players"][HOME]["p"]:
            r["minutes"] = played
        packet["expected_margin"] = margin
        return props.predict_player(packet, HOME, "p", "pts", params)[1]

    def test_regular_loses_bench_gains_close_game_unchanged(self):
        on, off = props.PropsParams(blowout_weight=0.1), props.PropsParams()
        self.assertAlmostEqual(self.minutes(-14.2, on)["minutes_mean"], 30.0 - 0.1 * 10 * 0.6, places=2)   # away side too
        self.assertAlmostEqual(self.minutes(14.0, on, played=14.0)["minutes_mean"], 14.0 + 0.1 * 10 * 1.0, places=2)
        self.assertEqual(self.minutes(3.6, on)["minutes_mean"], self.minutes(3.6, off)["minutes_mean"])   # within 4
        self.assertEqual(self.minutes(-14.2, on)["expected_margin"], 14)
        unknown = self.minutes(None, on)
        self.assertEqual(unknown["minutes_mean"], 30.0)
        self.assertIsNone(unknown["expected_margin"])
        self.assertNotIn("expected_margin", self.minutes(14.0, off))
        self.assertNotIn("blowout_weight", off.as_dict())
