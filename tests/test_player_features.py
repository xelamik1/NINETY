"""Synthetic frozen sources exercise temporal joins without external calls."""
import copy
from datetime import date, timedelta
from pathlib import Path
import tempfile
import unittest

from ninety.contracts import canonical, digest
from ninety.history import _flags
from ninety.ledger import Ledger
from ninety.player_evidence import _role
from ninety.player_features import build_player_features


class PlayerFeatureContracts(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = Ledger(Path(self.directory.name)/"features.sqlite3")
        self.counter = 100

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def save(self, prefix, kind, payload, parents=()):
        record_id = prefix+digest(payload)
        self.store.put(record_id, kind, payload, parents)
        return record_id

    def event(self, day="2025-05-10", league="MLB", number=None, season="2025", status="final", swap=False):
        self.counter += 1
        prefix = "mlb" if league == "MLB" else "espn:"+league.lower()
        home, away = (2, 1) if swap else (1, 2)
        return {"event_id": prefix+":game:"+str(number or self.counter),
                "provider_event_id": str(number or self.counter), "league": league, "season": season,
                "phase": "regular", "game_number": 1, "scheduled_at": day+"T18:00:00+00:00",
                "home": {"id": prefix+":team:"+str(home), "name": "Synthetic Home", "score": 8},
                "away": {"id": prefix+":team:"+str(away), "name": "Synthetic Away", "score": 3},
                "status": status, "period": 4 if league != "MLB" else None}

    def collection(self, event, observed=None, query_day=None, resumed=False, neutral=False):
        day = query_day or event["scheduled_at"][:10]
        observed = observed or (date.fromisoformat(day)+timedelta(days=1)).isoformat()+"T10:00:00+00:00"
        raw = {"gamePk": event["provider_event_id"]}
        if resumed:
            raw["resumedFromDate"] = "2025-04-01"
        if neutral:
            raw["neutralSite"] = True
        body = ({"dates": [{"games": [raw]}]} if event["league"] == "MLB" else
                {"events": [{"id": event["provider_event_id"], "resumedFrom": "old" if resumed else None,
                             "competitions": [{"neutralSite": neutral}]}]})
        payload = {"query": {"league": event["league"], "date": day}, "status": "ok", "events": [event],
                   "requested_at": observed, "observed_at": observed, "published_at": None, "body": body}
        return self.save("collection:", "collection", payload), payload

    def player(self, event, player_number=5, stats=None, starter=None, dnp=None):
        prefix = "mlb" if event["league"] == "MLB" else "espn:"+event["league"].lower()
        output = {"player_id": prefix+":player:"+str(player_number), "name": "Synthetic Player",
                  "team_id": event["home"]["id"], "side": "home", "position": "P" if event["league"] == "MLB" else "G"}
        if event["league"] == "MLB":
            output.update(bats="L", throws="R", batting_order_code="100", game_status={"isCurrentBatter": False}, listed_status="Active")
            output.update(stats or {"batting": {"hits": 0, "plate_appearances": 4, "at_bats": 3, "walks": 1},
                                    "pitching": {"strikeouts": 5, "walks": 1, "hits_allowed": 2, "batters_faced": 20,
                                                 "outs": 15, "pitches": 70, "games_started": 1}})
        else:
            output.update(starter=starter, did_not_play=dnp, did_not_play_reason="coach" if dnp else None,
                          stats=stats or {"minutes_seconds": 1200, "minutes_precision": "seconds", "points": 30,
                                          "rebounds": 0, "assists": None})
        return output

    def row(self, day="2025-05-01", league="MLB", observed=None, stats=None, player_number=5,
            starter=None, dnp=None, swap=False, resumed=False, neutral=False, changed=False,
            season="2025", phase="regular", status="ok", query_day=None, number=None):
        event = self.event(day, league, number, season, swap=swap)
        event["phase"] = phase
        parent_id, parent = self.collection(event, observed, query_day, resumed, neutral)
        actual = copy.deepcopy(event)
        if changed:
            actual["scheduled_at"] = day+"T19:00:00+00:00"
        actual["schedule_changed"] = changed
        player = self.player(actual, player_number, stats, starter, dnp)
        source = {"query": {"collection_id": parent_id, "event_id": event["event_id"]},
                  "event_id": event["event_id"], "league": league, "status": status,
                  "requested_at": parent["observed_at"], "observed_at": parent["observed_at"], "published_at": None,
                  "detail": {"event": actual, "players": [player], "rejected": []}}
        source_id = self.save("game-detail:", "game_detail", source, [parent_id])
        resumed_flag, neutral_flag = _flags(parent, event)
        return {"event_id": actual["event_id"], "league": league, "season": season, "phase": phase,
                "game_number": 1, "scheduled_at": actual["scheduled_at"], "provider_schedule_date": parent["query"]["date"],
                "source_id": source_id, "source_requested_at": source["requested_at"],
                "source_observed_at": source["observed_at"], "source_published_at": None,
                "schedule_source_id": parent_id, "schedule_source_observed_at": parent["observed_at"],
                "source_status": status, "player_id": player["player_id"], "name": player["name"],
                "team_id_observed_in_game": player["team_id"], "opponent_team_id": actual["away"]["id"], "side": "home",
                "pitching_role_observed": _role(player) if league == "MLB" else None,
                "starter_observed": starter, "did_not_play": dnp, "schedule_changed": changed,
                "resumed": resumed_flag, "neutral_site": neutral_flag, "final_period": actual.get("period"),
                "source_player_context": {k: player.get(k) for k in
                                          ("bats", "throws", "batting_order_code", "game_status", "listed_status", "position", "did_not_play_reason")},
                "stats": {k: player[k] for k in ("batting", "pitching", "stats") if k in player}}

    def corpus(self, rows, status="complete", version="player-evidence-v2", row_hash=None):
        league = rows[0]["league"] if rows else "MLB"
        record = {"version": version, "league": league, "logs": rows, "status": status,
                  "row_hash": row_hash or digest(rows)}
        return self.save("player-evidence:", "player_evidence", record)

    def target(self, league="MLB", observed="2025-05-09T20:00:00+00:00", status="scheduled", number=999):
        event = self.event(league=league, status=status, number=number)
        collection_id, _ = self.collection(event, observed)
        return collection_id, event

    def build(self, rows, mode="local_asof", target=None, player_ids=None, status="complete", **options):
        league = rows[0]["league"] if rows else "MLB"
        target_id, event = target or self.target(league)
        request = {"player_evidence_id": self.corpus(rows, status), "target_collection_id": target_id,
                   "event_id": event["event_id"], "player_ids": player_ids or ["mlb:player:5" if league == "MLB" else "espn:"+league.lower()+":player:5"],
                   "cutoff": "2025-05-10T12:00:00Z", "mode": mode, **options}
        summary = build_player_features(self.store, request)
        return summary, self.store.get(summary["player_features_id"]), request

    def test_default_asof_is_frozen_deterministic_and_not_a_forecast(self):
        rows = [self.row(), self.row("2025-05-02")]
        summary, record, request = self.build(rows, player_ids=["mlb:player:5", "mlb:player:6"])
        repeated = build_player_features(self.store, {**request, "player_ids": list(reversed(request["player_ids"]))})
        self.assertEqual(summary, repeated)
        self.assertEqual(record["row_hash"], digest(record["player_features"]))
        self.assertEqual(record["status"], "partial")
        self.assertFalse(record["production_eligible"])
        self.assertFalse(record["pregame_feature_ready"])
        self.assertEqual(self.store.list("forecast"), [])
        self.assertEqual(record["player_features"][1]["status"], "insufficient_history")
        self.assertNotIn("score", canonical(record["target"]))
        self.assertNotIn("status", record["target"])

    def test_strict_late_sources_are_excluded_not_silently_reconstructed(self):
        row = self.row(observed="2026-10-09T12:00:00Z")
        summary, record, _ = self.build([row])
        self.assertEqual(summary["status"], "insufficient_history")
        self.assertEqual(record["rejection_counts"], {"source_after_cutoff": 1})
        later, reconstructed, _ = self.build([row], mode="lagged_final_reconstruction")
        self.assertEqual(later["eligible_player_game_rows"], 1)
        self.assertFalse(reconstructed["historical_availability_proven"])
        self.assertFalse(reconstructed["production_eligible"])

    def test_reconstructed_final_target_has_no_final_features(self):
        target = self.target(observed="2026-10-09T12:00:00Z", status="final")
        with self.assertRaisesRegex(ValueError, "target schedule unavailable"):
            self.build([self.row()], target=target)
        summary, record, _ = self.build([self.row()], target=target, mode="lagged_final_reconstruction")
        self.assertEqual(summary["eligible_player_game_rows"], 1)
        self.assertFalse(record["target"]["identity_available_at_cutoff"])
        self.assertNotIn("score", canonical(record["target"]))
        self.assertNotIn("status", record["target"])

    def test_own_same_day_future_and_embargo_are_rejected(self):
        target = self.target()
        rows = [self.row(number=999), self.row("2025-05-10"), self.row("2025-05-11"),
                self.row("2025-05-08"), self.row("2025-05-07")]
        summary, record, _ = self.build(rows, mode="lagged_final_reconstruction", target=target)
        self.assertEqual(summary["eligible_player_game_rows"], 1)
        self.assertEqual(record["rejection_counts"], {"calendar_embargo": 1, "future_game": 2, "target_game": 1})
        _, zero_embargo, _ = self.build([self.row("2025-05-09", query_day="2025-05-10")],
                                       mode="lagged_final_reconstruction", embargo_days=0)
        self.assertEqual(zero_embargo["rejection_counts"], {"same_schedule_day": 1})

    def test_same_utc_day_is_excluded_even_different_provider_day(self):
        # An earlier UTC start on target UTC day can belong to prior local day.
        row = self.row("2025-05-10", query_day="2025-05-09")
        source = copy.deepcopy(self.store.get(row["source_id"]))
        parent = copy.deepcopy(self.store.get(row["schedule_source_id"]))
        for payload in (source["detail"]["event"], parent["events"][0]):
            payload["scheduled_at"] = "2025-05-10T01:00:00+00:00"
        parent_id = self.save("collection:", "collection", parent)
        source["query"]["collection_id"] = parent_id
        source_id = self.save("game-detail:", "game_detail", source, [parent_id])
        row.update(source_id=source_id, schedule_source_id=parent_id, scheduled_at="2025-05-10T01:00:00+00:00")
        _, record, _ = self.build([row], mode="lagged_final_reconstruction", embargo_days=0)
        self.assertEqual(record["rejection_counts"], {"same_schedule_day": 1})

    def test_resumed_changed_neutral_and_cross_season_sources_are_excluded(self):
        rows = [self.row(resumed=True), self.row(changed=True), self.row(neutral=True),
                self.row(season="2024"), self.row(phase="postseason")]
        summary, record, _ = self.build(rows)
        self.assertEqual(summary["status"], "insufficient_history")
        self.assertEqual(record["rejection_counts"], {"changed_or_resumed_schedule": 2,
                                                       "different_league_season_phase": 2, "neutral_site_context_unmodeled": 1})

    def test_forged_context_role_and_flags_fail_source_comparison(self):
        for field, value in (("resumed", False), ("pitching_role_observed", "relief"),
                             ("source_player_context", {}), ("final_period", 99)):
            row = self.row(resumed=True)
            row[field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "flag|role|duration|context"):
                self.build([row])

    def test_impossible_cached_counts_are_quarantined_without_rewriting(self):
        bad = self.row(stats={"pitching": {"strikeouts": 5, "walks": 5, "batters_faced": 6, "games_started": 1}})
        original = copy.deepcopy(self.store.get(bad["source_id"]))
        summary, record, _ = self.build([bad])
        self.assertEqual(summary["status"], "insufficient_history")
        self.assertEqual(record["rejection_counts"], {"inconsistent_cached_counts": 1})
        self.assertEqual(self.store.get(bad["source_id"]), original)

    def test_known_hit_by_pitch_subset_cannot_exceed_bf_or_pa(self):
        for stats in ({"pitching": {"strikeouts": 2, "walks": 1, "hits_allowed": 1,
                                    "hit_by_pitch": 2, "batters_faced": 5, "games_started": 1}},
                      {"batting": {"at_bats": 4, "walks": 1, "hit_by_pitch": 1, "plate_appearances": 5}}):
            with self.subTest(stats=stats):
                summary, record, _ = self.build([self.row(stats=stats)])
                self.assertEqual(summary["eligible_player_game_rows"], 0)
                self.assertEqual(record["rejection_counts"], {"inconsistent_cached_counts": 1})

    def test_pairwise_rates_keep_zero_and_missing_denominators_distinct(self):
        rows = [self.row(stats={"batting": {"hits": 0, "plate_appearances": 4, "at_bats": 3},
                               "pitching": {"strikeouts": 0, "batters_faced": 10, "games_started": 1}}),
                self.row("2025-05-02", stats={"batting": {"hits": 2, "plate_appearances": None, "at_bats": 4},
                                               "pitching": {"strikeouts": 3, "batters_faced": None, "games_started": 1}})]
        _, record, _ = self.build(rows)
        player = record["player_features"][0]
        self.assertEqual(player["batting_rates"]["hits_per_pa"]["rate"], 0)
        self.assertEqual(player["batting_rates"]["hits_per_ab"]["rate"], 2/7)
        self.assertEqual(player["field_summaries"]["batting.plate_appearances"]["missing"], 1)
        ks = player["pitching_by_observed_role"]["starter"]["strikeouts_per_bf"]
        self.assertEqual(ks["rate"], 0)
        self.assertEqual(ks["paired_observations"], 1)
        self.assertEqual(ks["excluded_pair_counts"], {"denominator_missing": 1})

    def test_observed_roles_and_trades_never_assert_current_roster(self):
        rows = [self.row(), self.row("2025-05-02", swap=True,
                stats={"pitching": {"games_started": 0, "batters_faced": 4, "outs": 3, "pitches": 12, "strikeouts": 2}}),
                self.row("2025-05-03", stats={"pitching": {"games_started": None, "batters_faced": 8,
                                                         "outs": 6, "pitches": 20, "strikeouts": 1}})]
        _, record, _ = self.build(rows)
        player = record["player_features"][0]
        self.assertEqual(player["current_membership"], "unknown")
        self.assertEqual(player["observed_team_ids"], ["mlb:team:1", "mlb:team:2"])
        self.assertEqual(player["observed_role_counts"], {"relief": 1, "starter": 1, "unknown": 1})
        for role in ("starter", "relief", "unknown"):
            self.assertEqual(len(player["pitching_by_observed_role"][role]["empirical_workload_tuples"]), 1)

    def test_basketball_precision_dnp_and_unknowns_do_not_create_minutes_rate(self):
        for league in ("NBA", "WNBA"):
            rows = [self.row(league=league, starter=True, dnp=False),
                    self.row("2025-05-02", league=league, starter=None, dnp=False,
                             stats={"minutes_seconds": 1200, "minutes_precision": "minutes", "points": 50}),
                    self.row("2025-05-03", league=league, starter=False, dnp=True,
                             stats={"minutes_seconds": 0, "minutes_precision": "seconds", "points": 0}),
                    self.row("2025-05-04", league=league, dnp=None,
                             stats={"minutes_seconds": 0, "minutes_precision": "seconds", "points": 0})]
            _, record, _ = self.build(rows)
            player = record["player_features"][0]
            with self.subTest(league=league):
                rate = player["count_per_minute_rates"]["points"]
                self.assertEqual(rate["rate"], 1.5)
                self.assertEqual(rate["denominator_sum"], 20)
                self.assertEqual(rate["excluded_pair_counts"], {"denominator_not_seconds_precision": 1,
                                                               "did_not_play": 1, "zero_denominator": 1})
                self.assertEqual(player["participation_observations"]["dnp_unknown"], 1)
                self.assertEqual(player["duration_normalization"], "not_performed_unknown_complete_duration_and_possessions")
                self.assertEqual(player["lineage"][0]["final_period"], 4)

    def test_partial_corpus_stays_partial(self):
        summary, record, _ = self.build([self.row(status="partial")], status="partial")
        self.assertEqual(summary["status"], "partial")
        self.assertEqual(record["player_features"][0]["lineage"][0]["source_status"], "partial")

    def test_duplicate_rows_collapse_but_conflicting_revisions_are_rejected(self):
        row = self.row()
        summary, record, _ = self.build([row, copy.deepcopy(row)])
        self.assertEqual(summary["eligible_player_game_rows"], 1)
        self.assertEqual(record["rejection_counts"], {"duplicate_identical_rows_collapsed": 1})
        conflicting = copy.deepcopy(row)
        conflicting["stats"]["pitching"]["strikeouts"] = 8
        summary, record, _ = self.build([row, conflicting])
        self.assertEqual(summary["eligible_player_game_rows"], 0)
        self.assertEqual(record["rejection_counts"], {"conflicting_player_game_revisions": 1})

    def test_hash_version_source_clock_and_closed_request_guards(self):
        row = self.row()
        _, _, request = self.build([row])
        for update in ({"unknown": 1}, {"mode": "future"}, {"mode": {}}, {"embargo_days": 15}, {"embargo_days": True},
                       {"player_ids": ["espn:nba:player:5"]}, {"player_ids": []},
                       {"player_ids": ["mlb:player:5", "mlb:player:5"]}, {"cutoff": "2025-05-10T18:00:00Z"}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                build_player_features(self.store, {**request, **update})
        for corpus in (self.corpus([row], version="player-evidence-v1"), self.corpus([row], row_hash="wrong")):
            with self.assertRaisesRegex(ValueError, "v2|row hash"):
                build_player_features(self.store, {**request, "player_evidence_id": corpus})
        fake_id = "player-evidence:"+"0"*64
        self.store.put(fake_id, "player_evidence", self.store.get(request["player_evidence_id"]))
        with self.assertRaisesRegex(ValueError, "content-derived"):
            build_player_features(self.store, {**request, "player_evidence_id": fake_id})
        forged = copy.deepcopy(row)
        forged["source_observed_at"] = "2025-05-01T01:00:00Z"
        with self.assertRaisesRegex(ValueError, "clock/date"):
            self.build([forged])

    def test_verified_content_id_also_checks_sqlite_payload_checksum(self):
        row = self.row()
        target_id, target = self.target()
        corpus = {"version": "player-evidence-v2", "league": "MLB", "logs": [row], "status": "complete", "row_hash": digest([row])}
        bad_id = "player-evidence:"+digest(corpus)
        self.store.db.execute("INSERT INTO records(id,kind,payload,sha256) VALUES (?,?,?,?)",
                              (bad_id, "player_evidence", canonical(corpus), "0"*64))
        with self.assertRaisesRegex(ValueError, "payload checksum"):
            build_player_features(self.store, {"player_evidence_id": bad_id, "target_collection_id": target_id,
                "event_id": target["event_id"], "player_ids": ["mlb:player:5"], "cutoff": "2025-05-10T12:00:00Z"})


if __name__ == "__main__":
    unittest.main()
