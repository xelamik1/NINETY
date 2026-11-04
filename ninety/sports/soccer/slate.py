"""Soccer slate: ESPN scoreboard -> `games`, ESPN standings -> `team_records` (roadmap P10.3).

Soccer rules kept here:
- Draws exist: a level score is a real result, not "unknown".
- ESPN's headline score INCLUDES extra time. Markets normally settle on the 90-minute score,
  so finals after extra time / penalties read the game summary, whose per-period goals give
  the 90-minute score (periods 1-2). If that can't be read, the 90-minute score is stored as
  unknown (null), never assumed equal to the final.
- ESPN's `winner` flag means "advanced on aggregate" in two-legged ties, so it is ignored.
- Clubs resolve through clubs.py (one id per club across competitions); unknown clubs are
  skipped and reported, never guessed.
- Same append-only + "only write what changed" rules as the NBA slate.
"""
from datetime import date, datetime, timedelta, timezone
from ... import providers
from ..nba.slate import _insert_changed, _row_id
from . import clubs

BASE = "https://site.api.espn.com/apis/site/v2/sports/soccer/"
STANDINGS = "https://site.api.espn.com/apis/v2/sports/soccer/"
FINAL = {"STATUS_FULL_TIME", "STATUS_FINAL", "STATUS_FINAL_AET", "STATUS_FINAL_PEN", "STATUS_FINAL_ET"}
EXTRA = {"STATUS_FINAL_AET", "STATUS_FINAL_PEN", "STATUS_FINAL_ET"}
LIVE_WORDS = ("HALF", "IN_PROGRESS", "EXTRA_TIME", "SHOOTOUT", "OVERTIME")
GAME_FIELDS = ("game_id", "league_id", "season", "phase", "scheduled_at", "home_id", "away_id", "status",
               "home_score", "away_score", "period", "clock", "venue", "neutral_site", "game_number",
               "source", "source_published_at", "raw")
RECORD_FIELDS = ("team_id", "season", "wins", "losses", "ties", "home_wins", "home_losses", "away_wins",
                 "away_losses", "conference_rank", "league_rank", "extra", "source")


def scoreboard_url(competition, day):
    return f"{BASE}{clubs.ESPN_CODES[competition]}/scoreboard?dates={day.replace('-', '')}"


def summary_url(competition, event_id):
    return f"{BASE}{clubs.ESPN_CODES[competition]}/summary?event={int(event_id)}"


def standings_url(competition):
    return f"{STANDINGS}{clubs.ESPN_CODES[competition]}/standings"


def season_label(competition, year):
    return str(year) if competition in clubs.CALENDAR_YEAR else f"{year}-{(year + 1) % 100:02d}"


def lifecycle(name):
    if name in FINAL:
        return "final"
    if "POSTPONED" in name:
        return "postponed"
    if "CANCEL" in name:
        return "cancelled"
    if "DELAY" in name or "SUSPEND" in name or "ABANDON" in name:
        return "delayed"
    if name == "STATUS_SCHEDULED":
        return "scheduled"
    if any(word in name for word in LIVE_WORDS):
        return "live"
    return "unknown"


def _count(value):
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def regulation_score(summary):
    """90-minute score from a summary's per-period goals -> (home, away) or None."""
    try:
        comp = summary["header"]["competitions"][0]
        sides = {t["homeAway"]: t for t in comp["competitors"]}
        out = []
        for side in ("home", "away"):
            lines = sides[side].get("linescores") or []
            if len(lines) < 2:
                return None
            out.append(sum(int(float(l.get("displayValue", l.get("value")))) for l in lines[:2]))
        return tuple(out)
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def game_rows(body, competition, day, observed_at, fetch):
    """Scoreboard JSON -> (rows, unmatched, problems)."""
    if not isinstance(body, dict) or not isinstance(body.get("events"), list):
        raise ValueError("soccer scoreboard schema missing")
    league = (body.get("leagues") or [{}])[0]
    year = (league.get("season") or {}).get("year")
    rows, unmatched, problems, new_clubs = [], [], [], []
    day_start = datetime.combine(date.fromisoformat(day), datetime.min.time(), timezone.utc)
    for event in body["events"]:
        try:
            comp = event["competitions"][0]
            sides = {t["homeAway"]: t for t in comp["competitors"]}
            home_id = clubs.resolve_espn(sides["home"]["team"]["id"])
            away_id = clubs.resolve_espn(sides["away"]["team"]["id"])
            scheduled = providers.timestamp(comp.get("date") or event["date"])
        except (KeyError, IndexError, TypeError, ValueError):
            problems.append(f"event {event.get('id')}: unreadable")
            continue
        if not (day_start - timedelta(hours=14) <= datetime.fromisoformat(scheduled) < day_start + timedelta(hours=38)):
            problems.append(f"event {event.get('id')}: outside the requested day")
            continue
        if clubs.UNMATCHED in (home_id, away_id):
            unmatched.append(f"{sides['away']['team'].get('displayName')} @ {sides['home']['team'].get('displayName')}")
            continue
        for side in ("home", "away"):
            t = sides[side]["team"]
            if str(t["id"]) not in clubs.CLUBS:
                new_clubs.append(clubs.club_row(t["id"], t.get("displayName"), t.get("abbreviation"), competition))
        status_type = (comp.get("status") or event.get("status") or {}).get("type") or {}
        name = str(status_type.get("name", ""))
        status = lifecycle(name)
        scored = status in ("final", "live")
        regulation, shootout = None, None
        if status == "final" and name not in EXTRA:
            regulation = [_count(sides["home"].get("score")), _count(sides["away"].get("score"))]
        elif status == "final":
            response = fetch(summary_url(competition, event["id"]))
            reg = regulation_score(response["body"]) if response["status"] == "ok" else None
            regulation = list(reg) if reg else None
            if regulation is None:
                problems.append(f"espn:soc:game:{event['id']}: 90-minute score unknown (extra-time game)")
            shootout = [_count(sides["home"].get("shootoutScore")), _count(sides["away"].get("shootoutScore"))] \
                if name == "STATUS_FINAL_PEN" else None
        season = event.get("season") or {}
        venue = comp.get("venue") or {}
        content = {
            "game_id": f"espn:soc:game:{event['id']}", "league_id": competition,
            "season": season_label(competition, season.get("year") or year),
            "phase": season.get("slug") or "unknown", "scheduled_at": scheduled,
            "home_id": home_id, "away_id": away_id, "status": status,
            "home_score": _count(sides["home"].get("score")) if scored else None,
            "away_score": _count(sides["away"].get("score")) if scored else None,
            "period": (comp.get("status") or {}).get("period") if scored else None,
            "clock": (comp.get("status") or {}).get("displayClock") if scored else None,
            "venue": {"id": venue.get("id"), "name": venue.get("fullName")},
            "neutral_site": comp.get("neutralSite") if isinstance(comp.get("neutralSite"), bool) else None,
            "game_number": None, "source": "espn_scoreboard", "source_published_at": None,
            "raw": {"espn_status": name, "regulation_score": regulation, "extra_time": name in EXTRA,
                    "shootout": shootout, "detail": status_type.get("shortDetail")}}
        rows.append({"id": _row_id("game", content, observed_at), **content, "observed_at": observed_at})
    return rows, unmatched, problems, new_clubs


def record_rows(body, competition, observed_at):
    if not isinstance(body, dict):
        raise ValueError("standings schema missing")
    groups = body.get("children") or ([body] if body.get("standings") else [])
    year = (body.get("season") or {}).get("year")
    rows, unmatched = [], []
    for group in groups:
        for entry in (group.get("standings") or {}).get("entries") or []:
            team_id = clubs.resolve_espn((entry.get("team") or {}).get("id"))
            if team_id == clubs.UNMATCHED:
                unmatched.append(str((entry.get("team") or {}).get("displayName")))
                continue
            stats = {s.get("name") or s.get("type"): s.get("value") for s in entry.get("stats") or []}
            num = lambda key: int(stats[key]) if isinstance(stats.get(key), (int, float)) else None
            rank = num("rank")
            label = season_label(competition, year) if year else "unknown"
            # a club has a league table AND a Champions League table in the same season: keep them apart
            content = {"team_id": team_id, "season": f"{label} {competition}" if competition in ("UCL", "UEL", "UECL") else label,
                       "wins": num("wins"), "losses": num("losses"), "ties": num("ties"),
                       "home_wins": None, "home_losses": None, "away_wins": None, "away_losses": None,
                       "conference_rank": rank if rank and rank >= 1 else None, "league_rank": None,
                       "extra": {"competition": competition, "group": group.get("name"), "points": num("points"),
                                 "goal_difference": num("pointDifferential"), "played": num("gamesPlayed")},
                       "source": "espn_standings"}
            rows.append({"id": _row_id("record", content, observed_at), **content, "observed_at": observed_at})
    return rows, unmatched


def pull(store, run, competition, day, fetch=providers.fetch_json, now=None, standings=True, outcome=None):
    """`outcome` (dict, optional) gets scoreboard_ok = True/False, so a backfill can tell an empty
    day from a failed request."""
    observed_at = (now or datetime.now(timezone.utc)).isoformat()
    games = []
    response = fetch(scoreboard_url(competition, day))
    if outcome is not None:
        outcome["scoreboard_ok"] = False
    if response["status"] != "ok":
        run.error(f"{competition} scoreboard {response['status']} ({response['error_code']})")
    else:
        try:
            games, unmatched, problems, new_clubs = game_rows(response["body"], competition, day, observed_at, fetch)
        except ValueError as exc:
            run.error(f"{competition} scoreboard rejected: {exc}")
        else:
            known = store.get_many("teams", [c["team_id"] for c in new_clubs]) if new_clubs else {}
            fresh = list({c["team_id"]: c for c in new_clubs if c["team_id"] not in known}.values())
            if fresh:
                store.upsert("teams", fresh)
                run.count("clubs_added", len(fresh))
            new, same = _insert_changed(store, "games", games, ("game_id",), GAME_FIELDS)
            run.count("games_new", new)
            run.count("games_unchanged", same)
            if outcome is not None:
                outcome["scoreboard_ok"] = True
                # F24: events we could not read or match are missing from `games`, so the day is only partial
                outcome["skipped"] = len(unmatched) + sum(1 for p in problems if p.endswith(": unreadable"))
            for item in unmatched:
                run.error(f"unmatched club: {item}")
            for item in problems:
                run.error(item)
    if standings:
        response = fetch(standings_url(competition))
        if response["status"] != "ok":
            run.error(f"{competition} standings {response['status']} ({response['error_code']})")
        else:
            try:
                records, unmatched = record_rows(response["body"], competition, observed_at)
            except ValueError as exc:
                run.error(f"{competition} standings rejected: {exc}")
            else:
                new, same = _insert_changed(store, "team_records", records, ("team_id", "season"), RECORD_FIELDS)
                run.count("records_new", new)
                run.count("records_unchanged", same)
                for item in unmatched:
                    run.error(f"unmatched club in standings: {item}")
    return games
