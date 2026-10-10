"""Resumable NBA history backfill: past regular seasons -> games + player box scores.

How it stays safe and polite:
- A request budget per run (default 300) and a pause between requests (default 1 s).
  A season is about 1,400 requests, so it takes a few runs; each run picks up where
  the last one stopped.
- Progress lives in runtime/backfill/<store backend>/NBA-<season>.json (never in Git).
  A day is marked done only when every game that day is final (or postponed/cancelled)
  and every final game has a stored box score. Anything else is retried next run.
- Writes are idempotent (unchanged rows are skipped), so retrying a day is harmless.
- These are results collected today about the past. They are history for training and
  ratings, never "what we knew before the game" (no forecast is made from them).
"""
import json
import os
from pathlib import Path
import time
from ... import providers
from . import boxscore, slate, teams

SEASONS = {   # official regular-season dates
    "2024-25": ("2024-10-22", "2025-04-13"),
    "2025-26": ("2025-10-21", "2026-04-12"),
}
VOID = {"postponed", "cancelled"}
DAY_RESERVE = 20          # don't start a day unless this many requests are left (1 scoreboard + ~15 games)


class Budget:
    """Wraps fetch: counts requests, pauses between them, refuses once the budget is spent."""

    def __init__(self, fetch, limit, delay, sleep=time.sleep):
        self.fetch, self.limit, self.delay, self.sleep = fetch, limit, delay, sleep
        self.used = 0

    @property
    def left(self):
        return self.limit - self.used

    def __call__(self, url):
        if self.used >= self.limit:
            return {"status": "budget_exhausted", "error_code": "budget", "body": None}
        if self.used and self.delay:
            self.sleep(self.delay)
        self.used += 1
        return self.fetch(url)


def progress_path(root, backend, season):
    return Path(root) / "backfill" / backend / f"NBA-{season}.json"


def load_progress(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"calendar": None, "done": {}}


def save_progress(path, progress):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(progress, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)     # never leaves a half-written file


def game_days(body, season):
    """ESPN calendar (one ISO string per game day) -> our season's regular-season dates."""
    start, end = SEASONS[season]
    calendar = ((body.get("leagues") or [{}])[0]).get("calendar")
    if not isinstance(calendar, list) or not all(isinstance(d, str) for d in calendar):
        raise ValueError("ESPN calendar missing")
    days = sorted({d[:10] for d in calendar if start <= d[:10] <= end})
    if not days:
        raise ValueError("ESPN calendar has no regular-season days")
    return days


def run_season(store, run, season, root="runtime", max_requests=300, delay=1.0,
               fetch=providers.fetch_json, sleep=time.sleep, now=None):
    """Advance one season's backfill. Returns a summary dict."""
    if season not in SEASONS:
        raise ValueError(f"unknown season {season}; known: {sorted(SEASONS)}")
    path = progress_path(root, store.backend, season)
    progress = load_progress(path)
    budget = Budget(fetch, max_requests, delay, sleep)
    store.upsert("teams", teams.store_rows())
    cache = {}
    if progress["calendar"] is None:
        response = budget(slate.scoreboard_url(SEASONS[season][0]))
        if response["status"] != "ok":
            run.error(f"calendar {response['status']} ({response['error_code']})")
            return summary(progress, budget)
        progress["calendar"] = game_days(response["body"], season)
        save_progress(path, progress)
    for day in progress["calendar"]:
        if day in progress["done"]:
            continue
        if budget.left < DAY_RESERVE:
            break
        # A failed scoreboard returns no games and is retried. A day whose only games involve
        # non-NBA teams (All-Star Game) also returns no games, but its scoreboard WAS read:
        # the unmatched counter moves, so that day is done rather than retried forever.
        unmatched_before = run.counts.get("games_unmatched", 0)
        games = slate.pull(store, run, day, fetch=budget, now=now, standings=False, load_teams=False)
        only_non_nba = not games and run.counts.get("games_unmatched", 0) > unmatched_before
        outcome = boxscore.pull(store, run, games, fetch=budget, now=now, cache=cache)
        finished = all(g["status"] == "final" or g["status"] in VOID for g in games)
        if (games or only_non_nba) and finished and outcome["failed"] == 0:
            progress["done"][day] = {"games": len(games), "boxscores": outcome["stored"]}
            save_progress(path, progress)
            run.count("days_done", 1)
        else:
            run.count("days_retry_later", 1)
    return summary(progress, budget)


def summary(progress, budget):
    calendar = progress["calendar"] or []
    done = progress["done"]
    return {"days_total": len(calendar), "days_done": len(done),
            "games": sum(d["games"] for d in done.values()),
            "boxscores": sum(d["boxscores"] for d in done.values()),
            "requests_used": budget.used,
            "complete": bool(calendar) and len(done) == len(calendar)}
