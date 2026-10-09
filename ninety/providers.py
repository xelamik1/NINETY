"""Bounded public schedule adapters. Availability is not a commercial data license."""
from datetime import date, datetime, timedelta, timezone
import json
import math
import socket
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, HTTPRedirectHandler, build_opener
from .contracts import require, utc
from .http_transport import fetch_public_bytes

PROVIDERS = {
    "mlb_statsapi": {"leagues": ["MLB"], "adapter": "schedule-v1", "authentication": "public_read",
                     "capabilities": ["schedule", "scores", "probable_pitchers", "game_boxscore", "game_roster_observation"],
                     "commercial_rights": "unverified", "history": "current_revision_only"},
    "espn_scoreboard": {"leagues": ["NBA", "WNBA"], "adapter": "scoreboard-v1", "authentication": "public_read",
                        "capabilities": ["schedule", "scores", "game_boxscore", "game_roster_observation"],
                        "commercial_rights": "unverified", "history": "current_revision_only"},
}


def validate_query(league, day):
    require(league in {"MLB", "NBA", "WNBA"}, "unsupported league")
    require(isinstance(day, str) and date.fromisoformat(day).isoformat() == day, "date must be YYYY-MM-DD")
    return {"league": league, "date": day}


def endpoint(league, day):
    validate_query(league, day)
    if league == "MLB":
        return "mlb_statsapi", "https://statsapi.mlb.com/api/v1/schedule?" + urlencode({
            "sportId": 1, "date": day, "hydrate": "probablePitcher"})
    return "espn_scoreboard", "https://site.api.espn.com/apis/site/v2/sports/basketball/" + league.lower() + "/scoreboard?" + urlencode({"dates": day.replace("-", ""), "limit": 1000})


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def reject_constant(value):
    raise ValueError("non-finite JSON number")


def finite_float(value):
    result = float(value)
    require(math.isfinite(result), "non-finite JSON number")
    return result


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def validate_json_body(body):
    """Bound nesting before canonicalization and reject hidden nonfinite values."""
    require(isinstance(body, dict), "provider object required")
    pending = [(body, 0)]
    while pending:
        value, depth = pending.pop()
        require(depth <= 64, "provider nesting limit exceeded")
        if isinstance(value, dict):
            require(all(isinstance(k, str) for k in value), "invalid JSON key")
            pending.extend((v, depth + 1) for v in value.values())
        elif isinstance(value, list):
            pending.extend((v, depth + 1) for v in value)
        elif type(value) is float:
            require(math.isfinite(value), "non-finite JSON number")
        else:
            require(value is None or type(value) in (bool, int, str), "invalid JSON value")
    return body


def checked_response(response):
    """Alternative transports must satisfy the same archive-safe JSON boundary."""
    if response["status"] == "ok":
        try:
            validate_json_body(response["body"])
        except (ValueError, TypeError, RecursionError, OverflowError):
            return {"status": "schema_invalid", "error_code": "invalid_json", "body": None}
    return response


def decode_json(data):
    """Decode an object without duplicate keys, nonfinite numbers or deep trees."""
    try:
        body = json.loads(data, parse_constant=reject_constant, parse_float=finite_float,
                          object_pairs_hook=unique_object)
        return validate_json_body(body)
    except (RecursionError, OverflowError):
        raise ValueError("invalid JSON structure") from None


def fetch_json(url, timeout=10, opener=None):
    """Callers supply an endpoint constructed above; redirects and retries are disabled."""
    if opener is None:
        response = fetch_public_bytes(url, timeout)
        if response["status"] != "ok":
            return response
        try:
            return {"status": "ok", "error_code": None, "body": decode_json(response["body"])}
        except (ValueError, UnicodeError, TypeError, RecursionError, OverflowError):
            return {"status": "schema_invalid", "error_code": "invalid_json", "body": None}
    # Explicit injected openers are retained for deterministic boundary tests.
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "NINETY-research/0.2"})
    try:
        with opener.open(request, timeout=timeout) as response:
            data = response.read(2_000_001)
            if len(data) > 2_000_000:
                return {"status": "schema_invalid", "error_code": "response_too_large", "body": None}
            body = decode_json(data)
            return {"status": "ok", "error_code": None, "body": body}
    except HTTPError as exc:
        status = "rate_limited" if exc.code == 429 else "not_found" if exc.code == 404 else "unavailable"
        return {"status": status, "error_code": "http_"+str(exc.code), "body": None}
    except (URLError, TimeoutError, socket.timeout, OSError):
        return {"status": "unavailable", "error_code": "network_failure", "body": None}
    except (ValueError, UnicodeError, TypeError, RecursionError, OverflowError):
        return {"status": "schema_invalid", "error_code": "invalid_json", "body": None}


def text(value):
    require(isinstance(value, (str, int)) and not isinstance(value, bool), "text identity missing")
    value = str(value)
    require(0 < len(value.strip()) <= 256 and not any(ord(c) < 32 for c in value), "invalid text")
    return value


def count(value):
    if value is None or value == "":
        return None
    if isinstance(value, dict):
        value = value.get("value")
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    require(type(value) in (int, float) and int(value) == value and 0 <= value <= 10000, "invalid count")
    return int(value)


def timestamp(value):
    return utc(value).isoformat()


def participant(team, prefix, score):
    return {"id": prefix+":team:"+text(team["id"]),
            "name": text(team.get("displayName") or team.get("name")), "score": count(score)}


def mlb_event(game):
    require(game.get("gameType") in {"S", "E", "R", "F", "D", "L", "W", "A"}, "unknown game type")
    game_type = game["gameType"]
    phase = "regular" if game_type == "R" else "preseason" if game_type in {"S", "E"} else "all_star" if game_type == "A" else "postseason"
    status = game["status"]
    detailed = str(status.get("detailedState", "")).lower()
    if "postpon" in detailed:
        lifecycle = "postponed"
    elif "cancel" in detailed:
        lifecycle = "cancelled"
    elif "suspend" in detailed or "delay" in detailed:
        lifecycle = "delayed"
    else:
        lifecycle = {"Preview": "scheduled", "Live": "live", "Final": "final"}.get(status.get("abstractGameState"), "unknown")
    teams = game["teams"]
    number = count(game.get("gameNumber"))
    require(number is None or number > 0, "invalid game number")
    pitchers = {}
    for side in ("home", "away"):
        pitcher = teams[side].get("probablePitcher")
        pitchers[side] = ({"id": "mlb:player:"+text(pitcher["id"]), "name": text(pitcher["fullName"]),
                           "certainty": "probable"} if pitcher else None)
    venue = game.get("venue") or {}
    return {"event_id": "mlb:game:"+text(game["gamePk"]), "provider_event_id": text(game["gamePk"]),
            "league": "MLB", "season": text(game["season"]), "phase": phase,
            "scheduled_at": timestamp(game["gameDate"]), "game_number": number,
            "home": participant(teams["home"]["team"], "mlb", teams["home"].get("score")),
            "away": participant(teams["away"]["team"], "mlb", teams["away"].get("score")),
            "status": lifecycle, "venue": {"id": str(venue["id"]) if venue.get("id") else None,
                                              "name": venue.get("name")},
            "probable_pitchers": pitchers, "lineup_confirmation": "unknown",
            "missing": ["lineups", "bullpen_workload", "injuries", "quotes"] + ([] if number else ["game_number"]),
            "forecast_ready": False}


def espn_event(event, league):
    competitions = event["competitions"]
    require(isinstance(competitions, list) and len(competitions) == 1, "ambiguous competition")
    game = competitions[0]
    competitors = game["competitors"]
    require(isinstance(competitors, list) and len(competitors) == 2, "two participants required")
    sides = {c["homeAway"]: c for c in competitors}
    require(set(sides) == {"home", "away"}, "ambiguous home away")
    status = game.get("status") or event["status"]
    kind = status["type"]
    name = str(kind.get("name", "")).lower()
    lifecycle = "postponed" if "postpon" in name else "cancelled" if "cancel" in name else "delayed" if ("delay" in name or "suspend" in name) else "final" if kind.get("completed") is True else {"pre": "scheduled", "in": "live"}.get(kind.get("state"), "unknown")
    season = event.get("season") or {}
    venue = game.get("venue") or {}
    prefix = "espn:"+league.lower()
    return {"event_id": prefix+":game:"+text(event["id"]), "provider_event_id": text(event["id"]),
            "league": league, "season": str(season["year"]) if season.get("year") else None,
            "phase": {1: "preseason", 2: "regular", 3: "postseason"}.get(season.get("type"), "unknown"),
            "scheduled_at": timestamp(game.get("date") or event["date"]), "game_number": 1,
            "home": participant(sides["home"]["team"], prefix, sides["home"].get("score")),
            "away": participant(sides["away"]["team"], prefix, sides["away"].get("score")),
            "status": lifecycle, "period": count(status.get("period")), "clock": status.get("displayClock"),
            "venue": {"id": str(venue["id"]) if venue.get("id") else None, "name": venue.get("fullName")},
            "missing": ["roster_availability", "rotation_minutes", "player_form", "quotes"],
            "forecast_ready": False}


def normalize(body, league, expected_date=None):
    """Preserve a partial response as partial. Empty wrappers are schema failures."""
    require(isinstance(body, dict), "provider object required")
    if expected_date is not None:
        validate_query(league, expected_date)
    if league == "MLB":
        require(isinstance(body.get("dates"), list) and type(body.get("totalGames")) is int,
                "MLB schedule schema missing")
        rows = []
        for day in body["dates"]:
            require(isinstance(day, dict) and isinstance(day.get("games"), list), "MLB games missing")
            if expected_date is not None and day.get("date") is not None:
                require(day["date"] == expected_date, "wrong provider schedule date")
            rows.extend(day["games"])
        require(len(rows) == body["totalGames"], "incomplete MLB schedule")
    else:
        require(isinstance(body.get("events"), list) and isinstance(body.get("leagues"), list)
                and body["leagues"], "basketball scoreboard schema missing")
        expected_slug = league.lower()
        require(any(row.get("slug") == expected_slug for row in body["leagues"]), "wrong scoreboard league")
        if expected_date is not None and body.get("day") is not None:
            require(isinstance(body["day"], dict), "invalid provider calendar day")
            if body["day"].get("date") is not None:
                require(body["day"]["date"] == expected_date, "wrong provider schedule date")
        rows = body["events"]
    require(len(rows) <= 1000, "provider event limit exceeded")
    events, rejected, seen = [], [], set()
    for index, row in enumerate(rows):
        try:
            if expected_date is not None and league == "MLB" and row.get("officialDate") is not None:
                require(row["officialDate"] == expected_date, "wrong official game date")
            event = mlb_event(row) if league == "MLB" else espn_event(row, league)
            if expected_date is not None and league != "MLB":
                # Provider schedule dates are local calendar dates, not UTC dates.
                # Support overnight/global fixtures while rejecting distant slates.
                day_start = datetime.combine(date.fromisoformat(expected_date), datetime.min.time(), timezone.utc)
                scheduled = utc(event["scheduled_at"])
                require(day_start-timedelta(hours=14) <= scheduled < day_start+timedelta(hours=38),
                        "event outside provider calendar day bounds")
            require(event["home"]["id"] != event["away"]["id"], "duplicate participant")
            require(event["event_id"] not in seen, "duplicate event")
            seen.add(event["event_id"])
            events.append(event)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            rejected.append({"row": index, "reason": "invalid_event_contract"})
    events.sort(key=lambda event: (event["scheduled_at"], event["event_id"]))
    return {"events": events, "rejected": rejected,
            "status": "partial" if rejected and events else "schema_invalid" if rejected else "ok" if events else "empty"}
