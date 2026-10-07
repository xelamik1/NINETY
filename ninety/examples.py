"""Artificial, timeless contract fixtures. Never real teams/games/picks."""
from .contracts import digest


def fixture(league="MLB", game_number=1):
    event_id = f"fixture:{league}:doubleheader:{game_number}"
    event = {"event_id": event_id, "league": league,
             "home_id": "fixture:home", "away_id": "fixture:away",
             "scheduled_at": f"2099-07-01T{18 if game_number == 1 else 22}:00:00Z",
             "game_number": game_number, "rules_id": f"fixture:{league}:rules",
             "phase": "regular", "provider_ids": {"fixture": f"official-{game_number}"}}
    fact = {"evidence_id": f"fixture:fact:{league}:{game_number}", "entity_id": "fixture:home",
            "field": "lineup_confirmed", "value": True, "unit": "boolean", "status": "ok",
            "source_id": "synthetic-fixture", "published_at": "2099-07-01T16:00:00Z",
            "observed_at": "2099-07-01T16:01:00Z", "effective_at": event["scheduled_at"],
            "max_age_seconds": 7200, "observations": 1, "critical": True}
    markets = [{"market_id": event_id+":ml", "event_id": event_id, "family": "moneyline",
                "selection": event["home_id"], "line": None, "player_id": None,
                "period": "full_game", "rules_id": event["rules_id"]},
               {"market_id": event_id+":total", "event_id": event_id, "family": "total",
                "selection": "over", "line": 7 if league == "MLB" else 160,
                "player_id": None, "period": "full_game", "rules_id": event["rules_id"]}]
    if league == "MLB":
        markets.append({"market_id": event_id+":ks", "event_id": event_id, "family": "pitcher_ks",
                        "selection": "over", "line": 1.5, "player_id": "fixture:pitcher",
                        "period": "full_game", "rules_id": event["rules_id"]})
    quote = {"quote_id": "fixture:quote:"+league+str(game_number),
             "contract_hash": digest(markets[0]), "venue": "kalshi", "region": "US-NJ",
             "observed_at": "2099-07-01T17:00:30Z", "max_age_seconds": 60,
             "decimal": 1.5, "fee_per_unit": 0.01, "stake": 10,
             "available_stake": 15, "rules_verified": True}
    return {"event": event, "cutoff": "2099-07-01T17:00:00Z", "completed_at": "2099-07-01T17:01:00Z",
            "facts": [fact], "required_fields": ["lineup_confirmed"],
            "artifact": {"numerical_id": "fixture-distribution-v1", "feature_id": "fixture-features-v1",
                         "calibration_id": "identity-unvalidated", "policy_id": "research-only-v1",
                         "kind": "synthetic_fixture"},
            "scores": [{"home": 4 if league == "MLB" else 88, "away": 3 if league == "MLB" else 80, "probability": .55},
                       {"home": 2 if league == "MLB" else 75, "away": 5 if league == "MLB" else 85, "probability": .25},
                       {"home": 5 if league == "MLB" else 90, "away": 4 if league == "MLB" else 87, "probability": .2}],
            "workload": {"workload_id": "fixture:one-inning-opener", "player_id": "fixture:pitcher",
                         "role": "opener", "scenarios": [
                             {"probability": .5, "batters_faced": 3, "outs": 3, "pitches": 12},
                             {"probability": .5, "batters_faced": 6, "outs": 3, "pitches": 25}]} if league == "MLB" else None,
            "strikeout_rate": .25 if league == "MLB" else None,
            "markets": markets, "quotes": {markets[0]["market_id"]: quote}}


def final_result(packet, winner="home", revision="official-fixture-1"):
    return {"event_id": packet["event"]["event_id"], "revision_id": revision,
            "source_id": "synthetic-fixture", "observed_at": "2099-07-02T00:00:00Z",
            "status": "final", "home": 5 if winner == "home" else 2,
            "away": 2 if winner == "home" else 5,
            "player_counts": {"fixture:pitcher": {"pitcher_ks": 2}}}
