"""Historical player evidence tests use synthetic feeds and temporary ledgers."""
import copy
from datetime import date, timedelta
from pathlib import Path
import tempfile
from urllib.parse import parse_qs, urlparse
import unittest

from ninety.collection import collect
from ninety.contracts import digest
from ninety.details import collect_details
from ninety.history import backfill
from ninety.ledger import Ledger
from ninety.player_evidence import backfill_details, build_player_evidence
from ninety.settings import Settings


START = "2025-05-01"
CLOCK = "2026-10-08T12:00:00Z"


def schedule(day):
    n = (date.fromisoformat(day)-date.fromisoformat(START)).days
    home, away = (1, 2) if n != 1 else (2, 1)
    game = {"gamePk": 100+n, "gameType": "R", "season": "2025", "gameNumber": 1,
            "officialDate": day, "gameDate": day+"T18:00:00Z", "status": {"abstractGameState": "Final"},
            "teams": {"home": {"team": {"id": home, "name": "Synthetic "+str(home)}, "score": 3},
                      "away": {"team": {"id": away, "name": "Synthetic "+str(away)}, "score": 2}}}
    return {"totalGames": 1, "dates": [{"date": day, "games": [game]}]}


def game_feed(game_id, lifecycle="Final", bad_row=False, no_players=False):
    n = game_id-100
    day = (date.fromisoformat(START)+timedelta(days=n)).isoformat()
    game = schedule(day)["dates"][0]["games"][0]
    pitching = ({"gamesStarted": 1, "battersFaced": 21, "numberOfPitches": 75, "outs": 15, "inningsPitched": "5.0", "strikeOuts": 5}
                if n == 0 else {"gamesStarted": 0, "battersFaced": 5, "numberOfPitches": 12, "outs": 3, "inningsPitched": "1.0", "strikeOuts": 0}
                if n == 1 else {"battersFaced": 8, "numberOfPitches": 25, "outs": 6, "inningsPitched": "2.0", "strikeOuts": 2})
    batting = {"atBats": 4, "plateAppearances": 4, "runs": 0, "rbi": 0, "homeRuns": 0}
    if n < 2:
        batting["hits"] = 0 if n == 0 else 2
    players = {"ID55": {"person": {"id": 55, "fullName": "Synthetic Pitcher"}, "stats": {"pitching": pitching}},
               "ID56": {"person": {"id": 56, "fullName": "Synthetic Batter"}, "stats": {"batting": batting}}}
    if bad_row:
        players["ID99"] = {"person": {"id": 99, "fullName": "Invalid Row"}, "stats": {"pitching": {"strikeOuts": 10, "battersFaced": 1}}}
    if no_players:
        players = {}
    return {"gamePk": game_id, "gameData": {"game": {"type": "R", "season": "2025", "gameNumber": 1},
            "datetime": {"dateTime": game["gameDate"]}, "status": {"abstractGameState": lifecycle},
            "teams": {side: game["teams"][side]["team"] for side in ("home", "away")}},
            "liveData": {"linescore": {"teams": {"home": {"runs": 3}, "away": {"runs": 2}}},
                         "boxscore": {"teams": {"home": {"team": game["teams"]["home"]["team"], "players": players},
                                                "away": {"team": game["teams"]["away"]["team"], "players": {}}}}}}


class PlayerEvidenceContracts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Ledger(Path(self.temp.name)/"synthetic.sqlite3")
        self.settings = Settings(network_enabled=True)
        self.calls = []

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def history(self, end="2025-05-03"):
        def transport(url, timeout):
            day = parse_qs(urlparse(url).query)["date"][0]
            return {"status": "ok", "error_code": None, "body": schedule(day)}
        return backfill(self.store, {"league": "MLB", "start": START, "end": end},
                        self.settings, transport, lambda: CLOCK)

    def transport(self, url, timeout):
        game_id = int(urlparse(url).path.split("/")[-3])
        self.calls.append(game_id)
        return {"status": "ok", "error_code": None, "body": game_feed(game_id)}

    def details(self, history=None, **options):
        return backfill_details(self.store, {"history_id": (history or self.history())["history_id"], **options},
                                self.settings, self.transport, lambda: CLOCK)

    def corpus(self, details=None):
        summary = build_player_evidence(self.store, {"detail_history_id": (details or self.details())["detail_history_id"]})
        return summary, self.store.get(summary["player_evidence_id"])

    def changed_record(self, record_id, kind, change):
        record = copy.deepcopy(self.store.get(record_id, kind))
        change(record)
        changed_id = "synthetic-change:"+digest(record)
        self.store.put(changed_id, kind, record)
        return changed_id, record

    def test_bounded_detail_backfill_resumes_and_pins_sources(self):
        history = self.history()
        first = self.details(history, max_games=1)
        self.assertEqual(first["status"], "incomplete")
        self.assertEqual(first["requests_attempted"], 1)
        self.assertEqual(first["counts"]["not_collected"], 2)
        second = self.details(history, max_games=2)
        self.assertEqual(second["status"], "complete")
        self.assertEqual(second["requests_attempted"], 2)
        self.assertTrue(second["entries"][0]["cached"])
        self.assertEqual(self.calls, [100, 101, 102])
        for entry in second["entries"]:
            source = self.store.get(entry["detail_id"], "game_detail")
            self.assertEqual(source["query"]["collection_id"], entry["collection_id"])
            self.assertEqual(source["event_id"], entry["event_id"])
            self.assertIsNone(source["published_at"])
        self.assertEqual(self.store.get(first["detail_history_id"])["requests_attempted"], 1)

    def test_partial_is_cached_unless_retry_explicitly_requested(self):
        history = self.history(end=START)
        calls = []
        def partial(url, timeout):
            calls.append(1)
            return {"status": "ok", "error_code": None, "body": game_feed(100, bad_row=True)}
        payload = {"history_id": history["history_id"]}
        first = backfill_details(self.store, payload, self.settings, partial, lambda: CLOCK)
        self.assertEqual(first["status"], "partial")
        second = backfill_details(self.store, payload, self.settings, partial, lambda: CLOCK)
        self.assertTrue(second["entries"][0]["cached"])
        third = backfill_details(self.store, {**payload, "retry_partial": True}, self.settings, partial, lambda: CLOCK)
        self.assertFalse(third["entries"][0]["cached"])
        self.assertEqual(len(calls), 2)
        summary, corpus = self.corpus(first)
        self.assertEqual(corpus["status"], "partial")
        self.assertEqual(corpus["partial_games"], ["mlb:game:100"])
        self.assertEqual(corpus["accepted_source_player_rows"], 2)
        self.assertEqual(corpus["rejected_source_player_rows"], 1)
        self.assertEqual(summary["status"], "partial")
        self.assertEqual(summary["partial_games"], 1)
        self.assertEqual({row["source_status"] for row in corpus["logs"]}, {"partial"})

    def test_live_detail_does_not_become_final_player_history(self):
        history = self.history(end=START)
        manifest = backfill_details(self.store, {"history_id": history["history_id"]}, self.settings,
                                   lambda *a, **k: {"status": "ok", "error_code": None, "body": game_feed(100, lifecycle="Live")}, lambda: CLOCK)
        self.assertEqual(manifest["entries"][0]["status"], "not_final_detail")
        _, corpus = self.corpus(manifest)
        self.assertEqual(corpus["logs"], [])
        self.assertEqual(corpus["excluded_games"][0]["reason"], "detail_does_not_confirm_final")

    def test_final_empty_boxscore_is_explicitly_partial(self):
        history = self.history(end=START)
        manifest = backfill_details(self.store, {"history_id": history["history_id"]}, self.settings,
                                   lambda *a, **k: {"status": "ok", "error_code": None, "body": game_feed(100, no_players=True)}, lambda: CLOCK)
        summary, corpus = self.corpus(manifest)
        self.assertEqual(corpus["logs"], [])
        self.assertEqual(corpus["status"], "partial")
        self.assertEqual(corpus["empty_player_games"], ["mlb:game:100"])
        self.assertEqual(summary["status"], "partial")

    def test_roles_trades_missing_and_zero_remain_distinct(self):
        summary, corpus = self.corpus()
        pitchers = [r for r in corpus["logs"] if r["player_id"] == "mlb:player:55"]
        self.assertEqual([r["pitching_role_observed"] for r in pitchers], ["starter", "relief", "unknown"])
        self.assertEqual(pitchers[1]["stats"]["pitching"]["strikeouts"], 0)
        self.assertEqual([r["team_id_observed_in_game"] for r in pitchers], ["mlb:team:1", "mlb:team:2", "mlb:team:1"])
        batter = next(r for r in corpus["player_summaries"] if r["player_id"] == "mlb:player:56")
        self.assertEqual(batter["descriptive_means"]["batting.hits"], {"mean": 1.0, "observations": 2})
        self.assertNotIn("pitching.strikeouts", batter["descriptive_means"])
        self.assertFalse(summary["forecast_ready"])
        self.assertFalse(corpus["production_eligible"])
        self.assertEqual(corpus["cohort"], "retrospective_exploratory")
        self.assertEqual(corpus["row_hash"], digest(corpus["logs"]))
        self.assertTrue(all(row["source_published_at"] is None for row in corpus["logs"]))

    def test_sparse_explicit_start_is_not_hidden_as_no_pitching(self):
        history = self.history(end=START)
        feed = game_feed(100)
        feed["liveData"]["boxscore"]["teams"]["home"]["players"]["ID55"]["stats"]["pitching"] = {"gamesStarted": 1, "strikeOuts": 5}
        manifest = backfill_details(self.store, {"history_id": history["history_id"]}, self.settings,
                                   lambda *a, **k: {"status": "ok", "error_code": None, "body": feed}, lambda: CLOCK)
        _, corpus = self.corpus(manifest)
        pitcher = next(r for r in corpus["logs"] if r["player_id"] == "mlb:player:55")
        self.assertEqual(pitcher["pitching_role_observed"], "starter")
        self.assertIsNone(pitcher["stats"]["pitching"]["batters_faced"])

    def test_zero_only_pitching_record_does_not_prove_relief_appearance(self):
        from ninety.player_evidence import _role
        self.assertEqual(_role({"pitching": {"games_started": 0, "outs": 0, "strikeouts": 0}}), "unknown")
        self.assertEqual(_role({"pitching": {"games_started": None, "outs": None}}), "not_observed_pitching")

    def test_v2_preserves_cutoff_and_role_context_without_forecasting(self):
        batch = self.details(self.history(end=START))
        summary, corpus = self.corpus(batch)
        row = corpus["logs"][0]
        self.assertEqual(corpus["version"], "player-evidence-v2")
        self.assertEqual(row["provider_schedule_date"], START)
        self.assertEqual(row["phase"], "regular")
        self.assertEqual(row["game_number"], 1)
        self.assertEqual(row["opponent_team_id"], "mlb:team:2")
        self.assertEqual(row["schedule_source_id"], batch["entries"][0]["collection_id"])
        self.assertEqual(row["source_requested_at"], row["source_observed_at"])
        self.assertIsNone(row["source_player_context"]["bats"])
        self.assertIsNone(row["final_period"])
        self.assertFalse(row["resumed"])
        self.assertFalse(row["schedule_changed"])
        self.assertFalse(summary["forecast_ready"])

    def test_known_resumption_flag_is_retained_instead_of_assuming_completion_day(self):
        history = self.history(end=START)
        parent_id, _ = self.changed_record(history["entries"][0]["collection_id"], "collection",
            lambda r: r["body"]["dates"][0]["games"][0].update(resumeDate="2025-05-03"))
        history_id, modified = self.changed_record(history["history_id"], "history_manifest",
            lambda r: r["entries"][0].update(collection_id=parent_id))
        _, corpus = self.corpus(self.details({"history_id": history_id, **modified}))
        self.assertTrue(all(r["resumed"] for r in corpus["logs"]))

    def test_wrong_player_side_is_not_admitted_to_history(self):
        batch = self.details()
        entry = batch["entries"][0]
        record_id, _ = self.changed_record(entry["detail_id"], "game_detail",
            lambda record: record["detail"]["players"][0].update(team_id="mlb:team:foreign"))
        manifest_id, _ = self.changed_record(batch["detail_history_id"], "detail_history_manifest",
            lambda record: record["entries"][0].update(detail_id=record_id))
        with self.assertRaisesRegex(ValueError, "player team/side mismatch"):
            build_player_evidence(self.store, {"detail_history_id": manifest_id})

    def test_original_corpus_does_not_change_after_correction(self):
        history = self.history(end=START)
        details = self.details(history)
        summary, original = self.corpus(details)
        entry = details["entries"][0]
        corrected = game_feed(100)
        corrected["liveData"]["boxscore"]["teams"]["home"]["players"]["ID55"]["stats"]["pitching"]["strikeOuts"] = 7
        collect_details(self.store, {"collection_id": entry["collection_id"], "event_id": entry["event_id"]}, self.settings,
                        lambda *a, **k: {"status": "ok", "error_code": None, "body": corrected}, lambda: "2026-10-09T12:00:00Z")
        self.assertEqual(self.store.get(summary["player_evidence_id"]), original)
        repeated, again = self.corpus(details)
        self.assertEqual(repeated["player_evidence_id"], summary["player_evidence_id"])
        self.assertEqual(again, original)

    def test_disabled_and_throttled_batches_stop_after_one(self):
        history = self.history()
        for status in ("disabled", "rate_limited"):
            with self.subTest(status=status):
                calls = []
                def transport(*a, **k):
                    calls.append(1)
                    return {"status": status, "error_code": "synthetic-limit", "body": None}
                manifest = backfill_details(self.store, {"history_id": history["history_id"]}, Settings(network_enabled=status != "disabled"), transport, lambda: CLOCK)
                self.assertEqual(manifest["requests_attempted"], 1)
                self.assertEqual(manifest["status"], "incomplete")
                self.assertEqual(len(calls), 0 if status == "disabled" else 1)

    def test_limits_and_range_are_closed_contracts(self):
        history = self.history()
        for options in ({"max_games": 0}, {"max_games": 51}, {"max_games": True}, {"retry_partial": "yes"},
                        {"start": "2025-04-30"}, {"end": "2025-05-04"}, {"untrusted_url": "https://example.invalid"}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.details(history, **options)
        self.assertEqual(self.calls, [])

    def test_future_history_manifest_is_not_a_valid_parent(self):
        history = self.history(end=START)
        changed_id, _ = self.changed_record(history["history_id"], "history_manifest", lambda r: r.update(observed_at="2026-10-09T12:00:00Z"))
        with self.assertRaisesRegex(ValueError, "future|clock|parent"):
            backfill_details(self.store, {"history_id": changed_id}, self.settings, self.transport, lambda: CLOCK)
        self.assertEqual(self.calls, [])

    def test_reversed_detail_acquisition_clock_is_rejected(self):
        manifest = self.details(self.history(end=START))
        bad_id, _ = self.changed_record(manifest["entries"][0]["detail_id"], "game_detail", lambda r: r.update(requested_at="2026-10-09T12:00:00Z"))
        changed_id, _ = self.changed_record(manifest["detail_history_id"], "detail_history_manifest", lambda r: r["entries"][0].update(detail_id=bad_id))
        with self.assertRaisesRegex(ValueError, "clock|time|future"):
            build_player_evidence(self.store, {"detail_history_id": changed_id})

    def test_wrong_detail_parent_and_entry_status_are_rejected(self):
        manifest = self.details()
        for update in ({"collection_id": manifest["entries"][1]["collection_id"]}, {"status": "partial"}):
            changed_id, _ = self.changed_record(manifest["detail_history_id"], "detail_history_manifest", lambda r: r["entries"][0].update(update))
            with self.subTest(update=update), self.assertRaisesRegex(ValueError, "identity|clock|status|manifest"):
                build_player_evidence(self.store, {"detail_history_id": changed_id})

    def test_future_detail_observation_is_rejected_by_frozen_manifest(self):
        manifest = self.details(self.history(end=START))
        bad_id, _ = self.changed_record(manifest["entries"][0]["detail_id"], "game_detail", lambda r: r.update(observed_at="2026-10-09T12:00:00Z"))
        changed_id, _ = self.changed_record(manifest["detail_history_id"], "detail_history_manifest", lambda r: r["entries"][0].update(detail_id=bad_id))
        with self.assertRaisesRegex(ValueError, "clock|time|future"):
            build_player_evidence(self.store, {"detail_history_id": changed_id})

    def test_equal_clock_detail_correction_is_selected_and_old_corpus_preserved(self):
        history = self.history(end=START)
        first = self.details(history)
        old_summary, old_corpus = self.corpus(first)
        entry = first["entries"][0]
        correction = game_feed(100)
        correction["liveData"]["boxscore"]["teams"]["home"]["players"]["ID55"]["stats"]["pitching"]["strikeOuts"] = 7
        saved = collect_details(self.store, {"collection_id": entry["collection_id"], "event_id": entry["event_id"]}, self.settings,
                                lambda *a, **k: {"status": "ok", "error_code": None, "body": correction}, lambda: CLOCK)
        second = self.details(history)
        self.assertTrue(second["entries"][0]["cached"])
        self.assertEqual(second["entries"][0]["detail_id"], saved["detail_id"])
        _, updated = self.corpus(second)
        pitcher = next(r for r in updated["logs"] if r["player_id"] == "mlb:player:55")
        self.assertEqual(pitcher["stats"]["pitching"]["strikeouts"], 7)
        self.assertEqual(self.store.get(old_summary["player_evidence_id"]), old_corpus)

    def test_nonfinal_schedule_and_postseason_are_not_requested(self):
        history = self.history()
        preview_id, _ = self.changed_record(history["entries"][0]["collection_id"], "collection", lambda r: r["events"][0].update(status="scheduled"))
        postseason_id, _ = self.changed_record(history["entries"][1]["collection_id"], "collection", lambda r: r["events"][0].update(phase="postseason"))
        def amend(record):
            record["entries"][0]["collection_id"] = preview_id
            record["entries"][1]["collection_id"] = postseason_id
        history_id, revised = self.changed_record(history["history_id"], "history_manifest", amend)
        manifest = self.details({"history_id": history_id, **revised})
        self.assertEqual(manifest["counts"]["excluded"], 2)
        self.assertEqual(self.calls, [102])
        _, corpus = self.corpus(manifest)
        self.assertEqual(len(corpus["excluded_games"]), 2)
        self.assertEqual({r["event_id"] for r in corpus["logs"]}, {"mlb:game:102"})


class BasketballPlayerEvidence(unittest.TestCase):
    def test_nested_shot_means_and_dnp_unknowns_are_explicit(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Ledger(Path(directory)/"basketball.sqlite3")
            try:
                event = {"id": "200", "date": "2025-05-01T18:00:00Z", "season": {"year": 2025, "type": 2},
                         "status": {"type": {"completed": True, "state": "post", "name": "STATUS_FINAL"}},
                         "competitions": [{"competitors": [{"homeAway": "home", "team": {"id": "10", "displayName": "Synthetic Home"}, "score": "100"},
                                                           {"homeAway": "away", "team": {"id": "20", "displayName": "Synthetic Away"}, "score": "95"}]}]}
                history = backfill(store, {"league": "NBA", "start": START, "end": START}, Settings(network_enabled=True),
                                   lambda *a, **k: {"status": "ok", "error_code": None, "body": {"leagues": [{"slug": "nba"}], "events": [event]}}, lambda: CLOCK)
                header = {**event, "league": {"slug": "nba"}}
                feed = {"header": header, "boxscore": {"players": [{"team": {"id": "10"}, "statistics": [{
                        "keys": ["minutes", "points", "rebounds", "threePointFieldGoalsMade-threePointFieldGoalsAttempted"],
                        "athletes": [{"athlete": {"id": "1", "displayName": "Synthetic Active"}, "starter": True, "didNotPlay": False, "stats": ["20", "10", "0", "1-3"]},
                                     {"athlete": {"id": "2", "displayName": "Synthetic DNP"}, "starter": False, "didNotPlay": True, "stats": []}]}]}]}}
                details = backfill_details(store, {"history_id": history["history_id"]}, Settings(network_enabled=True),
                                           lambda *a, **k: {"status": "ok", "error_code": None, "body": feed}, lambda: CLOCK)
                result = build_player_evidence(store, {"detail_history_id": details["detail_history_id"]})
                corpus = store.get(result["player_evidence_id"])
                active = next(r for r in corpus["player_summaries"] if r["player_id"] == "espn:nba:player:1")
                self.assertEqual(active["descriptive_means"]["stats.threes.made"], {"mean": 1.0, "observations": 1})
                self.assertEqual(active["descriptive_means"]["stats.threes.attempted"], {"mean": 3.0, "observations": 1})
                self.assertEqual(active["descriptive_means"]["stats.rebounds"], {"mean": 0.0, "observations": 1})
                dnp = next(r for r in corpus["player_summaries"] if r["player_id"] == "espn:nba:player:2")
                self.assertNotIn("stats.points", dnp["descriptive_means"])
                log = next(r for r in corpus["logs"] if r["player_id"] == "espn:nba:player:2")
                self.assertTrue(log["did_not_play"])
                self.assertIsNone(log["stats"]["stats"]["points"])
                self.assertFalse(result["forecast_ready"])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
