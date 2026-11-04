"""Resumable soccer history backfill (roadmap P10.4). Same engine and rules as the NBA backfill:
request budget, polite pause, progress file per store backend, a day is done only when its
scoreboard was read and every game on it is final or void (an empty day counts as done).

No box scores yet (soccer player props come later), so a day costs one request.
Calendars: league calendars list each match day; the Champions League lists stages with date
ranges, which are expanded into every day of each stage.
"""
from datetime import date, datetime, timedelta, timezone
import time
from ... import providers
from ..nba.backfill import Budget, load_progress, progress_path, save_progress
from . import slate

# competition -> season label -> a date inside that season (to read its calendar)
# 2026-27: live collection only began 2026-10-18, so August to mid-October came from this backfill
SEASONS = {comp: {"2024-25": "2025-01-15", "2025-26": "2026-01-15", "2026-27": "2026-10-01"}
           for comp in ("EPL", "LALIGA", "LIGUE1", "BUNDESLIGA", "UCL", "UEL", "UECL")}
SEASONS["MLS"] = {"2025": "2025-06-01", "2026": "2026-06-01"}
for _comp in ("SERIEA", "PRIMEIRA", "EREDIVISIE", "BELPRO", "SUPERLIG", "AUTBL", "SCOPREM", "GRESL"):
    SEASONS[_comp] = {"2024-25": "2025-01-15", "2025-26": "2026-01-15", "2026-27": "2026-10-01"}
SEASONS["ELITESERIEN"] = {"2025": "2025-06-15", "2026": "2026-06-15"}
VOID = {"postponed", "cancelled"}
STUCK = {"delayed", "unknown"}       # e.g. an abandoned match ESPN never finalises
STUCK_AFTER_DAYS = 7
DAY_RESERVE = 2


def _day(iso):
    return iso[:10]


def calendar_days(body):
    league = ((body or {}).get("leagues") or [{}])[0]
    cal = league.get("calendar")
    if not isinstance(cal, list) or not cal:
        raise ValueError("ESPN calendar missing")
    if all(isinstance(d, str) for d in cal):
        return sorted({_day(d) for d in cal})
    days = set()
    for block in cal:
        for entry in (block.get("entries") or []) if isinstance(block, dict) else []:
            start, end = date.fromisoformat(_day(entry["startDate"])), date.fromisoformat(_day(entry["endDate"]))
            while start <= end:
                days.add(start.isoformat())
                start += timedelta(days=1)
    if not days:
        raise ValueError("ESPN calendar has no days")
    return sorted(days)


def run_season(store, run, competition, season, root="runtime", max_requests=300, delay=1.0,
               fetch=providers.fetch_json, sleep=time.sleep, now=None):
    if competition not in SEASONS or season not in SEASONS[competition]:
        raise ValueError(f"unknown {competition} season {season}; known: {sorted(SEASONS.get(competition, {}))}")
    path = progress_path(root, store.backend, season).with_name(f"{competition}-{season}.json")
    progress = load_progress(path)
    budget = Budget(fetch, max_requests, delay, sleep)
    if progress["calendar"] is None:
        response = budget(slate.scoreboard_url(competition, SEASONS[competition][season]))
        if response["status"] != "ok":
            run.error(f"{competition} calendar {response['status']} ({response['error_code']})")
            return summary(progress, budget)
        progress["calendar"] = calendar_days(response["body"])
        save_progress(path, progress)
    today = (now or datetime.now(timezone.utc)).date()
    for day in progress["calendar"]:
        if day in progress["done"] or date.fromisoformat(day) >= today:
            continue                           # a season in progress: today and later can't be final yet
        if budget.left < DAY_RESERVE:
            break
        outcome = {}
        games = slate.pull(store, run, competition, day, fetch=budget, now=now, standings=False, outcome=outcome)
        finished = all(g["status"] == "final" or g["status"] in VOID for g in games)
        stuck = [g for g in games if g["status"] in STUCK]
        old_day = (today - date.fromisoformat(day)).days > STUCK_AFTER_DAYS
        skipped = outcome.get("skipped", 0)
        if skipped and not old_day:
            finished = False                   # F24: a partially parsed day is retried, never closed as complete
        if outcome.get("scoreboard_ok") and (finished or (old_day and all(
                g["status"] == "final" or g["status"] in VOID or g["status"] in STUCK for g in games))):
            entry = {"games": len(games)}
            if stuck and not finished:
                entry["unresolved_games"] = [g["game_id"] for g in stuck]     # e.g. abandoned: never graded as a result
                run.error(f"{competition} {day}: {len(stuck)} game(s) still {stuck[0]['status']} after "
                          f"{STUCK_AFTER_DAYS} days; day closed, game(s) left unresolved")
            if skipped:
                entry["skipped_events"] = skipped
                run.error(f"{competition} {day}: {skipped} event(s) unreadable or unmatched after "
                          f"{STUCK_AFTER_DAYS} days; day closed without them")
            progress["done"][day] = entry
            save_progress(path, progress)
            run.count("days_done", 1)
        else:
            run.count("days_retry_later", 1)
    return summary(progress, budget)


def summary(progress, budget):
    calendar = progress["calendar"] or []
    done = progress["done"]
    return {"days_total": len(calendar), "days_done": len(done), "games": sum(d["games"] for d in done.values()),
            "requests_used": budget.used, "complete": bool(calendar) and len(done) == len(calendar)}


def run_players(store, run, competition, season, root="runtime", max_requests=300, delay=1.0,
                fetch=providers.fetch_json, sleep=time.sleep, now=None, team_stats_only=False):
    """Player lines for a competition-season's STORED final matches (run the match backfill first).
    One summary request per match; progress file remembers finished matches, so it resumes."""
    from . import boxscore
    if competition not in SEASONS or season not in SEASONS[competition]:
        raise ValueError(f"unknown {competition} season {season}")
    what = "teamstats" if team_stats_only else "players"           # B12: corners etc. have their own progress
    path = progress_path(root, store.backend, season).with_name(f"{competition}-{season}-{what}.json")
    progress = load_progress(path)
    latest = {}
    for g in store.select_all("games", {"league_id": competition}, order_by="observed_at"):
        latest[g["game_id"]] = g
    label = slate.season_label(competition, int(season[:4])) if competition in ("MLS", "ELITESERIEN") else season
    finals = sorted([g for g in latest.values() if g["season"] == label and g["status"] == "final"],
                    key=lambda g: g["scheduled_at"])
    budget = Budget(fetch, max_requests, delay, sleep)
    cache = {}
    for game in finals:
        if game["game_id"] in progress["done"]:
            continue
        if budget.left < 1:
            break
        outcome = (boxscore.pull_team_stats(store, run, competition, [game], fetch=budget, now=now) if team_stats_only
                   else boxscore.pull(store, run, competition, [game], fetch=budget, now=now, cache=cache))
        if outcome["stored"]:
            progress["done"][game["game_id"]] = {"games": 1}
            save_progress(path, progress)
    done = sum(1 for g in finals if g["game_id"] in progress["done"])
    return {"matches": len(finals), "done": done, "requests_used": budget.used, "complete": done == len(finals)}
