"""Observed game details, not historical pregame features or fitted forecasts."""
import json
import re
from .contracts import require, digest, utc, closed
from .providers import fetch_json, text, count, mlb_event, espn_event, checked_response
from .collection import now_utc, reserve_request, slate
from .settings import Settings

MLB_BATTING = {"at_bats": "atBats", "plate_appearances": "plateAppearances", "hits": "hits",
               "runs": "runs", "rbi": "rbi", "home_runs": "homeRuns", "doubles": "doubles",
               "triples": "triples", "walks": "baseOnBalls", "hit_by_pitch": "hitByPitch", "strikeouts": "strikeOuts",
               "stolen_bases": "stolenBases"}
MLB_PITCHING = {"strikeouts": "strikeOuts", "walks": "baseOnBalls", "hit_by_pitch": "hitByPitch", "hits_allowed": "hits",
                "runs_allowed": "runs", "earned_runs": "earnedRuns", "home_runs_allowed": "homeRuns",
                "batters_faced": "battersFaced", "pitches": "numberOfPitches", "outs": "outs",
                "games_started": "gamesStarted", "inherited_runners": "inheritedRunners"}
BASKETBALL = {"points": "points", "rebounds": "rebounds", "assists": "assists",
              "turnovers": "turnovers", "steals": "steals", "blocks": "blocks",
              "offensive_rebounds": "offensiveRebounds", "defensive_rebounds": "defensiveRebounds",
              "fouls": "fouls"}
SHOTS = {"field_goals": "fieldGoalsMade-fieldGoalsAttempted",
         "threes": "threePointFieldGoalsMade-threePointFieldGoalsAttempted",
         "free_throws": "freeThrowsMade-freeThrowsAttempted"}


def optional_bool(value):
    require(value is None or type(value) is bool, "invalid boolean")
    return value


def missing(value):
    return value is None or value in ("", "--", "-", "N/A")


def stat_counts(source, fields):
    require(isinstance(source, dict), "statistics must be an object")
    return {key: None if missing(source.get(field)) else count(source[field]) for key, field in fields.items()}


def bounded_count_sum(stats, components, denominator, message):
    """Known mutually exclusive outcomes are a lower bound, not missing-to-zero imputation."""
    total = stats[denominator]
    if total is not None:
        observed = (stats[field] for field in components if stats[field] is not None)
        require(sum(observed) <= total, message)


def innings_outs(value):
    if missing(value):
        return None
    require(isinstance(value, str) and re.fullmatch(r"\d+\.[012]", value) is not None, "invalid baseball innings")
    innings, outs = map(int, value.split("."))
    return 3 * innings + outs


def minutes_seconds(value):
    if missing(value):
        return None
    require(isinstance(value, str) and re.fullmatch(r"\d+(?::[0-5]\d)?", value) is not None, "invalid minutes")
    fields = value.split(":")
    # A whole-minute provider value has minute precision, not second precision.
    return int(fields[0])*60 + (int(fields[1]) if len(fields) == 2 else 0)


def pair(value):
    if missing(value):
        return {"made": None, "attempted": None}
    require(isinstance(value, str) and re.fullmatch(r"\d+-\d+", value) is not None, "invalid shooting pair")
    made, attempted = map(int, value.split("-"))
    require(made <= attempted, "made exceeds attempts")
    return {"made": made, "attempted": attempted}


def check_identity(actual, expected):
    require(actual["event_id"] == expected["event_id"] and actual["league"] == expected["league"], "wrong game")
    for side in ("home", "away"):
        require(actual[side]["id"] == expected[side]["id"], "wrong game participant or side")
    for field in ("season", "phase", "game_number"):
        if expected.get(field) not in (None, "unknown"):
            require(actual.get(field) == expected[field], "wrong game season, phase or number")
    # A changed kickoff is preserved, not silently replaced with the older schedule.
    actual["schedule_changed"] = actual["scheduled_at"] != expected["scheduled_at"]


def mlb_details(body, expected):
    require(str(body["gamePk"]) == expected["provider_event_id"], "wrong MLB game")
    game, live = body["gameData"], body["liveData"]
    box = live.get("boxscore") or {}
    score = live.get("linescore") or {}
    teams = {side: {"team": game["teams"][side], "score": score.get("teams", {}).get(side, {}).get("runs"),
                    "probablePitcher": game.get("probablePitchers", {}).get(side)} for side in ("home", "away")}
    event = mlb_event({"gamePk": body["gamePk"], "gameType": game["game"]["type"],
                       "season": game["game"]["season"], "gameNumber": game["game"].get("gameNumber"),
                       "gameDate": game["datetime"]["dateTime"], "status": game["status"], "teams": teams,
                       "venue": game.get("venue")})
    check_identity(event, expected)
    players, team_stats, orders, rejected = [], {}, {}, []
    seen = set()
    for side in ("home", "away"):
        team_box = box.get("teams", {}).get(side, {})
        if team_box:
            require(str(team_box["team"]["id"]) == str(game["teams"][side]["id"]), "boxscore team mismatch")
        stats = team_box.get("teamStats") or {}
        team_stats[side] = {"batting": stat_counts(stats.get("batting") or {}, MLB_BATTING),
                            "pitching": stat_counts(stats.get("pitching") or {}, MLB_PITCHING)}
        orders[side] = ["mlb:player:"+text(pid) for pid in team_box.get("battingOrder", [])]
        require(len(orders[side]) == len(set(orders[side])), "duplicate batting order")
        for raw in (team_box.get("players") or {}).values():
            try:
                person = raw["person"]
                player_id = "mlb:player:"+text(person["id"])
                require(player_id not in seen, "duplicate player")
                seen.add(player_id)
                game_stats = raw.get("stats") or {}
                batting = stat_counts(game_stats.get("batting") or {}, MLB_BATTING)
                for lower, upper in (("hits", "at_bats"), ("home_runs", "hits"), ("at_bats", "plate_appearances")):
                    require(batting[lower] is None or batting[upper] is None or batting[lower] <= batting[upper], "invalid batting counts")
                bounded_count_sum(batting, ("at_bats", "walks", "hit_by_pitch"), "plate_appearances",
                                  "batting outcomes exceed plate appearances")
                pitching = stat_counts(game_stats.get("pitching") or {}, MLB_PITCHING)
                require(pitching["games_started"] in (None, 0, 1), "invalid game-start indicator")
                require(pitching["strikeouts"] is None or pitching["batters_faced"] is None or
                        pitching["strikeouts"] <= pitching["batters_faced"], "strikeouts exceed batters faced")
                # Intentional walks are already part of walks; outs and pitch counts
                # are not mutually exclusive batter outcomes and must not be added.
                bounded_count_sum(pitching, ("strikeouts", "walks", "hits_allowed", "hit_by_pitch"), "batters_faced",
                                  "pitching outcomes exceed batters faced")
                ip = (game_stats.get("pitching") or {}).get("inningsPitched")
                outs = innings_outs(ip)
                require(outs is None or pitching["outs"] is None or outs == pitching["outs"], "innings and outs disagree")
                pitching["innings_pitched_display"] = ip
                pitching["innings_outs"] = outs
                metadata = game.get("players", {}).get("ID"+str(person["id"]), {})
                players.append({"player_id": player_id, "name": text(person["fullName"]),
                                "team_id": event[side]["id"], "side": side,
                                "position": raw.get("position", {}).get("abbreviation"),
                                "bats": metadata.get("batSide", {}).get("code"),
                                "throws": metadata.get("pitchHand", {}).get("code"),
                                "listed_status": raw.get("status", {}).get("description"),
                                "batting_order_code": raw.get("battingOrder"),
                                "game_status": raw.get("gameStatus") or {},
                                "batting": batting,
                                "pitching": pitching})
            except (ValueError, TypeError, KeyError, AttributeError):
                rejected.append({"side": side, "reason": "invalid_player_row"})
    return {"event": event, "players": players, "team_stats": team_stats,
            "batting_orders_observed": orders, "lineup_confirmation": "unknown",
            "weather_observed": game.get("weather") or None,
            "game_state": {k: score.get(k) for k in ("currentInning", "inningHalf", "outs", "balls", "strikes", "scheduledInnings")},
            "availability": {"status": "unknown", "reports": []}, "rejected": rejected}


def basketball_details(body, expected):
    header = body["header"]
    require(header["league"]["slug"] == expected["league"].lower(), "wrong basketball league")
    event = espn_event(header, expected["league"])
    check_identity(event, expected)
    team_sides = {event[side]["id"].split(":")[-1]: side for side in ("home", "away")}
    box = body.get("boxscore") or {}
    prefix = "espn:"+expected["league"].lower()
    players, rejected, seen, team_stats = [], [], set(), {}
    for team in box.get("teams", []):
        tid = text(team["team"]["id"])
        require(tid in team_sides, "unknown boxscore team")
        side = team_sides[tid]
        require(side not in team_stats, "duplicate team statistics")
        team_stats[side] = {text(s["name"]): s.get("displayValue") for s in team.get("statistics", [])}
    for team in box.get("players", []):
        tid = text(team["team"]["id"])
        require(tid in team_sides, "unknown player team")
        side = team_sides[tid]
        for group in team.get("statistics", []):
            keys = group.get("keys") or []
            require(isinstance(keys, list) and all(isinstance(k, str) for k in keys) and len(keys) == len(set(keys)), "bad stat columns")
            for raw in group.get("athletes", []):
                try:
                    athlete = raw["athlete"]
                    pid = prefix+":player:"+text(athlete["id"])
                    require(pid not in seen, "duplicate player")
                    seen.add(pid)
                    values = raw.get("stats") or []
                    dnp = optional_bool(raw.get("didNotPlay"))
                    require(len(values) == len(keys) or (dnp is True and not values), "stat column mismatch")
                    stats = dict(zip(keys, values))
                    output = stat_counts(stats, BASKETBALL)
                    output["minutes_seconds"] = minutes_seconds(stats.get("minutes"))
                    output["minutes_precision"] = "seconds" if ":" in str(stats.get("minutes")) else "minutes" if output["minutes_seconds"] is not None else None
                    for field, key in SHOTS.items():
                        output[field] = pair(stats.get(key))
                    fg, threes, ft = (output[k]["made"] for k in ("field_goals", "threes", "free_throws"))
                    require(fg is None or threes is None or threes <= fg, "threes exceed field goals")
                    if all(v is not None for v in (fg, threes, ft, output["points"])):
                        require(output["points"] == 2*fg+threes+ft, "shooting and points disagree")
                    if dnp:
                        require(all(v in (None, 0) for k, v in output.items() if k in BASKETBALL or k == "minutes_seconds"), "DNP has played stats")
                        require(all(v in (None, 0) for key in SHOTS for v in output[key].values()), "DNP has shooting stats")
                    players.append({"player_id": pid, "name": text(athlete["displayName"]),
                                    "team_id": event[side]["id"], "side": side,
                                    "position": athlete.get("position", {}).get("abbreviation"),
                                    "starter": optional_bool(raw.get("starter")), "did_not_play": dnp,
                                    "did_not_play_reason": raw.get("reason") if dnp else None,
                                    "stats": output})
                except (ValueError, TypeError, KeyError, AttributeError):
                    rejected.append({"side": side, "reason": "invalid_player_row"})
    # A summary's injury section is not a complete dated pregame injury report.
    return {"event": event, "players": players, "team_stats": team_stats,
            "availability": {"status": "unverified_summary" if body.get("injuries") else "unknown",
                             "reports": body.get("injuries") or []}, "rejected": rejected}


def detail_endpoint(event):
    pid = event["provider_event_id"]
    require(isinstance(pid, str) and re.fullmatch(r"\d{1,12}", pid) is not None, "invalid provider event ID")
    if event["league"] == "MLB":
        return "mlb_statsapi", "https://statsapi.mlb.com/api/v1.1/game/"+pid+"/feed/live"
    require(event["league"] in {"NBA", "WNBA"}, "unsupported league")
    return "espn_scoreboard", "https://site.api.espn.com/apis/site/v2/sports/basketball/"+event["league"].lower()+"/summary?event="+pid


def acquire_details(store, query, settings=None, transport=fetch_json, clock=now_utc):
    settings = settings or Settings.load()
    closed(query, ("collection_id", "event_id"))
    parent = store.get(query["collection_id"], "collection")
    matches = [e for e in parent["events"] if e["event_id"] == query["event_id"]]
    require(len(matches) == 1, "event must belong to saved schedule")
    expected = matches[0]
    provider, url = detail_endpoint(expected)
    started = utc(clock()).isoformat()
    require(utc(parent["observed_at"]) <= utc(started), "future schedule observation")
    result = {"provider": provider, "adapter": "game-details-v1", "query": query,
              "league": expected["league"], "event_id": expected["event_id"],
              "requested_at": started, "observed_at": None, "published_at": None,
              "availability_basis": "first_local_observation", "commercial_rights": "unverified",
              "cohort": "provider_observation", "detail": None, "forecast_ready": False,
              "pregame_feature_ready": False}
    if not settings.network_enabled:
        response = {"status": "disabled", "error_code": "network_disabled", "body": None}
    elif not reserve_request(store, provider, started, settings.requests_per_provider_day):
        response = {"status": "rate_limited", "error_code": "local_request_budget_exhausted", "body": None}
    else:
        response = checked_response(transport(url, timeout=settings.timeout_seconds))
    result.update(response)
    result["observed_at"] = utc(clock()).isoformat()
    if utc(result["observed_at"]) < utc(started):
        result.update(status="schema_invalid", error_code="collection_clock_moved_backwards")
        return result
    if response["status"] == "ok":
        try:
            parsed = mlb_details(response["body"], expected) if expected["league"] == "MLB" else basketball_details(response["body"], expected)
            result["detail"] = parsed
            result["status"] = "partial" if parsed["rejected"] or not parsed["players"] else "ok"
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
            result.update(status="schema_invalid", error_code="invalid_detail_contract")
    return result


def save_details(store, result, in_transaction=False):
    record_id = "game-detail:"+digest(result)
    def commit():
        store.put(record_id, "game_detail", result, parents=(result["query"]["collection_id"],))
        return {"detail_id": record_id, "event_id": result["event_id"], "status": result["status"],
                "error_code": result["error_code"], "observed_at": result["observed_at"],
                "player_count": len((result["detail"] or {}).get("players", [])), "forecast_ready": False}
    if in_transaction:
        return commit()
    with store.transaction():
        return commit()


def collect_details(store, query, settings=None, transport=fetch_json, clock=now_utc):
    return save_details(store, acquire_details(store, query, settings, transport, clock))


def game_view(store, event_id, as_of=None, settings=None):
    settings = settings or Settings.load()
    cutoff = utc(as_of or now_utc())
    sql = ("SELECT id,payload FROM records WHERE kind='game_detail' "
                            "AND json_extract(payload,'$.event_id')=? AND json_extract(payload,'$.observed_at')<=? "
                            )
    order = "ORDER BY json_extract(payload,'$.observed_at') DESC,rowid DESC LIMIT 1"
    params = (event_id, cutoff.isoformat())
    latest_row = store.db.execute(sql+order, params).fetchone()
    latest = json.loads(latest_row["payload"]) if latest_row else None
    usable = store.db.execute(sql+"AND json_extract(payload,'$.status') IN ('ok','partial') "+order,
                              params).fetchone() if latest_row else None
    response = {"event_id": event_id, "as_of": cutoff.isoformat(), "forecast_ready": False,
                "pregame_feature_ready": False, "detail": None}
    if usable is None:
        return {**response, "status": latest["status"] if latest else "not_collected",
                "error_code": latest["error_code"] if latest else None}
    record = json.loads(usable["payload"])
    age = max(0, (cutoff-utc(record["observed_at"])).total_seconds())
    fallback = usable["id"] != latest_row["id"]
    stale = fallback or age > settings.slate_ttl_seconds
    detail = record["detail"]
    if stale:
        detail["event"]["last_known_status"] = detail["event"]["status"]
        detail["event"]["status"] = "unknown"
    return {**response, "status": "stale" if stale else record["status"], "detail": detail,
            "detail_id": usable["id"], "observed_at": record["observed_at"], "age_seconds": age,
            "using_last_good": fallback, "latest_attempt_status": latest["status"],
            "latest_error_code": latest["error_code"], "commercial_rights": "unverified"}


def coverage(store, query, as_of=None, settings=None):
    board = slate(store, query, as_of, settings)
    rows = []
    for event in board["events"]:
        view = game_view(store, event["event_id"], board["as_of"], settings)
        detail = view["detail"] or {}
        players = detail.get("players", [])
        available = {}
        for group in ("batting", "pitching", "stats"):
            keys = set().union(*(p.get(group, {}).keys() for p in players))
            available[group] = {key: sum(p.get(group, {}).get(key) is not None for p in players)
                                for key in sorted(keys)
                                if all(not isinstance(p.get(group, {}).get(key), dict) for p in players)}
        rows.append({"event_id": event["event_id"], "home": event["home"]["name"], "away": event["away"]["name"],
                     "detail_status": view["status"], "player_rows": len(detail.get("players", [])),
                     "rejected_rows": len(detail.get("rejected", [])),
                     "observed_field_counts": available,
                     "field_counts_are_not_completeness_scores": True,
                     "availability_status": detail.get("availability", {}).get("status", "unknown"),
                     "forecast_ready": False,
                     "blockers": ["historical_features_not_built", "availability_not_verified", "exact_prices_not_matched", "model_not_fitted"]})
    return {"query": board["query"], "as_of": board["as_of"], "slate_status": board["status"],
            "events": rows, "forecast_ready": False, "commercial_rights": "unverified"}
