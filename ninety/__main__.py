"""`python -m ninety <command> [options]` — the NINETY command menu.

Every command except `help` runs inside a RunLog, so the brain's `runs` table shows
what ran, when, and how it ended. New commands register with @command below.
Existing research commands remain available under `python -m ninety.cli`.
"""
import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from .runlog import RunLog
from .settings import Settings
from .store import StoreError, open_store

COMMANDS = {}


@dataclass
class Context:
    settings: Settings
    store: object
    run: RunLog


def command(name, help_text, arguments=()):
    """Register a command. `arguments` = list of (flags, kwargs) for argparse."""
    def register(func):
        COMMANDS[name] = {"func": func, "help": help_text, "arguments": arguments}
        return func
    return register


# ---------------- commands ----------------

@command("store-check", "Write, update and read back one row to prove the brain is reachable.")
def store_check(ctx, args):
    row = ctx.store.get("runs", {"run_id": ctx.run.run_id})
    if not row or row["status"] != "running":
        raise StoreError("store-check could not read back its own run row")
    leagues = ctx.store.select("leagues", limit=50)
    ctx.run.count("leagues", len(leagues))
    return f"OK: {ctx.store.backend} store reachable; {len(leagues)} leagues present; run {ctx.run.run_id}"


@command("runs", "Show the most recent command runs.",
         [(("--limit",), {"type": int, "default": 10, "help": "how many runs to show (1-100)"})])
def recent_runs(ctx, args):
    limit = max(1, min(100, args.limit))
    rows = ctx.store.select("runs", order_by="started_at", descending=True, limit=limit + 1)
    rows = [r for r in rows if r["run_id"] != ctx.run.run_id][:limit]
    if not rows:
        return "No runs yet."
    lines = []
    for r in rows:
        counts = ", ".join(f"{k}={v}" for k, v in (r.get("counts") or {}).items()) or "-"
        errors = len(r.get("errors") or [])
        lines.append(f"{r['started_at'][:19]}  {r['command']:<14} {r['status']:<8} {counts}"
                     + (f"  ({errors} errors)" if errors else ""))
    return "\n".join(lines)


@command("market-history", "Judge a totals-model version against Kalshi's own past prices (a whole season in minutes).",
         [(("--fetch",), {"action": "store_true", "help": "first download Kalshi prices for finished games not yet saved (slow, resumable)"}),
          (("--limit",), {"type": int, "default": None, "help": "with --fetch: at most this many games this run"}),
          (("--version",), {"default": None, "help": "totals model version id (default: the champion)"})])
def market_history_command(ctx, args):
    from .models.games import finished_games
    from .run import market_history
    from .sports.nba import kalshi_history
    if args.limit is not None and args.limit < 1:
        raise ValueError("--limit must be at least 1")
    if args.fetch:
        got = kalshi_history.update(finished_games(ctx.store, "NBA"), limit=args.limit)
        ctx.run.count("history_games_new", got["games_new"])
        ctx.run.count("history_requests", got["requests"])
    history = kalshi_history.load()
    row = market_history.version_row(ctx.store, args.version)
    report = market_history.judge(history, market_history.replay_version(ctx.store, row))
    ctx.run.count("history_games", len(history["games"]))
    return market_history.describe(row["version_id"], report)


@command("scorecard", "Honest live judge: one forecast per game per market vs Kalshi's closing price.",
         [(("--league",), {"default": "NBA", "choices": ["NBA", "EPL", "LALIGA", "LIGUE1", "BUNDESLIGA", "MLS", "UCL", "UEL", "UECL"],
                           "help": "league"}),
          (("--days",), {"type": int, "default": 14, "help": "window in days (1-365)"})])
def scorecard_command(ctx, args):
    from .run import scorecard
    if not 1 <= args.days <= 365:
        raise ValueError("--days must be 1-365")
    memo = {}                                      # each game's rows are read once for both checks
    report = scorecard.scorecard(ctx.store, args.league, args.days, memo=memo)
    ctx.run.count("games_scored", max((r["n"] for r in report.values()), default=0))
    clv = scorecard.closing_line_value(ctx.store, args.league, args.days, memo=memo)
    return scorecard.describe(args.league, args.days, report) + "\n\n" + scorecard.describe_clv(args.league, args.days, clv)


@command("market-gate", "Re-check which markets the model trails the live market on (no picks there). Autopilot does this daily.")
def market_gate_command(ctx, args):
    from .run import gate
    result = gate.compute(ctx.store)
    gate.write(gate.path_for(ctx.settings), result)
    return gate.describe(result).replace("; ", "\n  ").replace(": ", ":\n  ", 1)


@command("storage", "How full the brain is, how fast it grows, and days left on the free plan.", [])
def storage_cmd(ctx, args):
    from .run import storage
    report = storage.check(ctx.store)
    ctx.run.count("db_mb", round(report["bytes"] / 1024 / 1024))
    return storage.describe(report)


@command("backup", "Copy the brain to runtime/backups (only new evidence rows after the first run). Autopilot does this daily.", [])
def backup_cmd(ctx, args):
    from .run import backup
    summary = backup.backup(ctx.store)
    ctx.run.count("rows_new", sum(v["new"] for v in summary.values()))
    ctx.run.count("rows_total", sum(v["rows"] for v in summary.values()))
    return backup.describe(summary)


@command("restore-drill", "Prove the backup works: load it into a fresh local brain and check every table's row count.", [])
def restore_drill_cmd(ctx, args):
    from .run import backup
    result = backup.drill()
    ctx.run.count("rows_restored", sum(got for _, got in result["tables"].values()))
    if not result["ok"]:
        raise ValueError(backup.describe_drill(result))
    return backup.describe_drill(result)


@command("restore-backup", "DISASTER ONLY: refill an EMPTY brain (new Supabase project, schema applied) from runtime/backups.",
         [(("--confirm",), {"action": "store_true", "help": "required: you are restoring into an empty brain"}),
          (("--from",), {"dest": "source", "default": "runtime/backups", "help": "backup folder"})])
def restore_backup_cmd(ctx, args):
    from .run import backup
    from .store.schema import tables
    if not args.confirm:
        raise ValueError("add --confirm: this loads the whole backup into the configured brain")
    used = [name for name in tables() if name not in ("leagues", "runs") and ctx.store.select(name, limit=1)]   # runs: this command's own row
    if used:
        raise ValueError(f"the brain is not empty ({', '.join(used[:5])} have rows); restore only into a new, empty one")
    loaded = backup.restore(ctx.store, args.source)
    ctx.run.count("rows_restored", sum(loaded.values()))
    return f"restored {sum(loaded.values()):,} rows into {ctx.store.backend}: " + \
        ", ".join(f"{k} {v:,}" for k, v in sorted(loaded.items(), key=lambda kv: -kv[1])[:6])


@command("load-rosters", "Load current NBA rosters (who plays where now, incl. players with no games yet).", [])
def load_rosters(ctx, args):
    from .sports.nba import rosters
    n = rosters.pull(ctx.store, ctx.run)
    moves = ctx.run.counts.get("roster_moves", 0)
    return f"OK: {n} NBA players from 30 rosters; {moves} changed team" + (
        f"; {len(ctx.run.errors)} problems (see `runs`)" if ctx.run.errors else "")


@command("load-teams", "Load a league's teams and their venue codes into the brain (safe to re-run).",
         [(("--league",), {"default": "NBA", "choices": ["NBA", "SOCCER"],
                           "help": "NBA, or SOCCER = all clubs of our six competitions"})])
def load_teams(ctx, args):
    if args.league == "SOCCER":
        from .sports.soccer import clubs
        rows = clubs.store_rows()
        for league in sorted({r["league_id"] for r in rows}):
            if ctx.store.get("leagues", {"league_id": league}) is None:
                raise StoreError(f"league {league} is missing from the brain")
    else:
        from .sports.nba import teams as nba_teams
        if ctx.store.get("leagues", {"league_id": nba_teams.LEAGUE_ID}) is None:
            raise StoreError(f"league {nba_teams.LEAGUE_ID} is missing from the brain")
        rows = nba_teams.store_rows()
    written = sum(ctx.store.upsert("teams", rows[i:i + 400]) for i in range(0, len(rows), 400))
    ctx.run.count("teams", written)
    return f"OK: {len(rows)} {args.league} teams loaded"


SOCCER = ["EPL", "LALIGA", "LIGUE1", "BUNDESLIGA", "MLS", "UCL", "UEL", "UECL"]
HISTORY_ONLY = ["SERIEA", "PRIMEIRA", "EREDIVISIE", "BELPRO", "SUPERLIG", "AUTBL", "SCOPREM", "GRESL", "ELITESERIEN"]


@command("pull-slate", "Pull a day's games, scores and standings from ESPN into the brain.",
         [(("--league",), {"default": "NBA", "choices": ["NBA"] + SOCCER + HISTORY_ONLY, "help": "league to pull"}),
          (("--date",), {"default": None, "help": "YYYY-MM-DD (default: today, US Eastern)"})])
def pull_slate(ctx, args):
    from datetime import date
    from .eastern import today_eastern
    from .sports.nba import slate
    day = args.date or today_eastern()
    try:
        date.fromisoformat(day)
    except ValueError:
        raise ValueError("--date must be YYYY-MM-DD") from None
    if args.league in SOCCER + HISTORY_ONLY:
        return _pull_soccer_slate(ctx, args.league, day)
    games = slate.pull(ctx.store, ctx.run, day)
    text = slate.describe(ctx.store, day, games)
    if ctx.run.errors:
        text += "\nProblems:\n" + "\n".join("  - " + e for e in ctx.run.errors)
    return text


def _pull_soccer_slate(ctx, competition, day):
    from .sports.soccer import slate as soccer_slate
    games = soccer_slate.pull(ctx.store, ctx.run, competition, day)
    names = {t["team_id"]: t["name"] for t in ctx.store.get_many(
        "teams", sorted({g[k] for g in games for k in ("home_id", "away_id")})).values()} if games else {}
    lines = [f"{competition} {day}: {len(games)} games (scores shown are final; 90-min score in brackets when it differs)."]
    for g in sorted(games, key=lambda g: g["scheduled_at"]):
        score = ""
        if g["home_score"] is not None:
            score = f"  {g['home_score']}-{g['away_score']}"
            reg = g["raw"].get("regulation_score")
            if g["raw"].get("extra_time"):
                score += f" [90 min {reg[0]}-{reg[1]}]" if reg else " [90 min unknown]"
        lines.append(f"  {names.get(g['away_id'], g['away_id'])} @ {names.get(g['home_id'], g['home_id'])}: {g['status']}{score}")
    if ctx.run.errors:
        lines.append("Problems:")
        lines.extend("  - " + e for e in ctx.run.errors[:20])
    return "\n".join(lines)


@command("pull-boxscores", "Refresh a day's slate, then store player box scores for its finished games.",
         [(("--league",), {"default": "NBA", "choices": ["NBA"], "help": "league to pull"}),
          (("--date",), {"required": True, "help": "YYYY-MM-DD (US Eastern game date)"})])
def pull_boxscores(ctx, args):
    from datetime import date
    from .sports.nba import boxscore, slate
    try:
        date.fromisoformat(args.date)
    except ValueError:
        raise ValueError("--date must be YYYY-MM-DD") from None
    games = slate.pull(ctx.store, ctx.run, args.date)
    boxscore.pull(ctx.store, ctx.run, games)
    c = ctx.run.counts
    text = (f"NBA {args.date}: {c.get('boxscores', 0)} of {c.get('games_final', 0)} finished games stored; "
            f"{c.get('logs_new', 0)} new player lines, {c.get('logs_unchanged', 0)} unchanged"
            + (f"; {c['games_not_final']} games not final yet" if c.get("games_not_final") else ""))
    if ctx.run.errors:
        text += "\nProblems:\n" + "\n".join("  - " + e for e in ctx.run.errors)
    return text


@command("backfill", "Load past seasons' games + box scores, a chunk per run (resumes where it stopped).",
         [(("--league",), {"default": "NBA", "choices": ["NBA"] + SOCCER + HISTORY_ONLY, "help": "league"}),
          (("--season",), {"required": True, "help": "2024-25 or 2025-26 (MLS, ELITESERIEN: 2025 or 2026)"}),
          (("--max-requests",), {"type": int, "default": 300, "help": "ESPN requests this run (1-1500)"}),
          (("--delay",), {"type": float, "default": 1.0, "help": "seconds between requests (0.5-10)"})])
def backfill_command(ctx, args):
    from .sports.nba import backfill
    if not 1 <= args.max_requests <= 1500:
        raise ValueError("--max-requests must be 1-1500")
    if not 0.5 <= args.delay <= 10:
        raise ValueError("--delay must be 0.5-10 seconds")
    if args.league in SOCCER + HISTORY_ONLY:
        from .sports.soccer import backfill as soccer_backfill
        result = soccer_backfill.run_season(ctx.store, ctx.run, args.league, args.season,
                                            max_requests=args.max_requests, delay=args.delay)
        result.setdefault("boxscores", 0)
    else:
        result = backfill.run_season(ctx.store, ctx.run, args.season, max_requests=args.max_requests, delay=args.delay)
    text = (f"{args.league} {args.season}: {result['days_done']}/{result['days_total']} game days done, "
            f"{result['games']} games, {result['boxscores']} box scores; {result['requests_used']} requests this run. "
            + ("Season COMPLETE." if result["complete"] else "Run again to continue."))
    if ctx.run.errors:
        text += "\nProblems:\n" + "\n".join("  - " + e for e in ctx.run.errors[:20])
    return text


@command("pull-availability", "Snapshot ESPN's injury list and any published starters for a day's games.",
         [(("--league",), {"default": "NBA", "choices": ["NBA"], "help": "league"}),
          (("--date",), {"default": None, "help": "YYYY-MM-DD (default: today, US Eastern)"})])
def pull_availability(ctx, args):
    from datetime import date
    from .eastern import today_eastern
    from .sports.nba import availability, slate
    day = args.date or today_eastern()
    try:
        date.fromisoformat(day)
    except ValueError:
        raise ValueError("--date must be YYYY-MM-DD") from None
    listed = availability.pull_injuries(ctx.store, ctx.run)
    from .sports.nba import injury_report
    official = injury_report.pull(ctx.store, ctx.run)
    games = slate.pull(ctx.store, ctx.run, day, standings=False)
    availability.pull_lineups(ctx.store, ctx.run, games)
    c = ctx.run.counts
    by_status = {}
    for row in listed:
        by_status[row["status"]] = by_status.get(row["status"], 0) + 1
    text = (f"NBA availability snapshot: {len(listed)} players listed across {c.get('teams_checked', 0)} teams "
            f"({', '.join(f'{k} {v}' for k, v in sorted(by_status.items())) or 'none'}). Source: ESPN (unofficial).\n"
            f"Starters {day}: published for {c.get('lineups', 0)} games, not yet for {c.get('lineups_not_published', 0)}.\n"
            + (f"Official NBA report: {c.get('official_rows', 0)} players stored." if official else
               "Official NBA report: none newer to store (not published yet, or already stored)."))
    if ctx.run.errors:
        text += "\nProblems:\n" + "\n".join("  - " + e for e in ctx.run.errors[:20])
    return text


@command("snapshot-prices", "Snapshot prices for a date (NBA: Kalshi + Polymarket US; soccer: Kalshi). Read-only.",
         [(("--league",), {"default": "NBA", "choices": ["NBA"] + SOCCER, "help": "league"}),
          (("--date",), {"default": None, "help": "YYYY-MM-DD (default: today, US Eastern)"}),
          (("--venue",), {"default": "all", "choices": ["all", "kalshi", "polymarket_us"], "help": "which venue"})])
def snapshot_prices(ctx, args):
    from datetime import date
    from .eastern import today_eastern
    from .sports.nba import kalshi, polymarket, slate, teams
    day = args.date or today_eastern()
    try:
        date.fromisoformat(day)
    except ValueError:
        raise ValueError("--date must be YYYY-MM-DD") from None
    if args.league in SOCCER:
        from .sports.soccer import kalshi as soccer_kalshi, slate as soccer_slate
        games = soccer_slate.pull(ctx.store, ctx.run, args.league, day, standings=False)
        rows = soccer_kalshi.pull(ctx.store, ctx.run, args.league, day, games)
        c = ctx.run.counts
        names = {t["team_id"]: t["name"] for t in ctx.store.get_many(
            "teams", sorted({g[k] for g in games for k in ("home_id", "away_id")})).values()} if games else {}
        out = [f"{args.league} prices {day}: Kalshi {len(rows)} markets (matched {c.get('prices_matched', 0)}, "
               f"unmatched {c.get('prices_unmatched', 0)}, ambiguous {c.get('prices_ambiguous', 0)}). "
               "1X2 = home / draw / away win price (bid/ask), settled on 90 minutes."]
        fmt = lambda v: "--" if v is None else f"{v:.2f}"
        for g in sorted(games, key=lambda g: g["scheduled_at"]):
            q = {r["selection"]: r for r in rows if r["game_id"] == g["game_id"] and r["market_type"] == "1x2"}
            cell = lambda sel: f"{fmt(q[sel]['yes_bid'])}/{fmt(q[sel]['yes_ask'])}" if sel in q else "-"
            out.append(f"  {names.get(g['home_id'], g['home_id'])} v {names.get(g['away_id'], g['away_id'])}: "
                       f"home {cell(g['home_id'])}  draw {cell('draw')}  away {cell(g['away_id'])}")
        if ctx.run.errors:
            out.append("Problems:")
            out.extend("  - " + e for e in ctx.run.errors[:20])
        return "\n".join(out)
    games = slate.pull(ctx.store, ctx.run, day, standings=False)
    rows = []
    if args.venue in ("all", "kalshi"):
        rows += kalshi.pull(ctx.store, ctx.run, day, games)
    if args.venue in ("all", "polymarket_us"):
        rows += polymarket.pull(ctx.store, ctx.run, games)
    c = ctx.run.counts
    lines = [f"NBA prices {day}: Kalshi {sum(r['venue'] == 'kalshi' for r in rows)} markets "
             f"(matched {c.get('prices_matched', 0)}, unmatched {c.get('prices_unmatched', 0)}, "
             f"ambiguous {c.get('prices_ambiguous', 0)}); Polymarket US {c.get('polymarket_matched', 0)} matched, "
             f"{c.get('polymarket_unmatched', 0)} unmatched, {c.get('polymarket_not_listed', 0)} games not listed.",
             "  Win price bid/ask per team:        Kalshi        Polymarket US"]
    fmt = lambda v: "--" if v is None else f"{v:.2f}"
    for g in sorted(games, key=lambda g: g["scheduled_at"]):
        def quote(team_id, venue):
            for r in rows:
                if (r["venue"], r["game_id"], r["market_type"]) == (venue, g["game_id"], "moneyline"):
                    if r["selection"] == team_id:
                        return f"{fmt(r['yes_bid'])}/{fmt(r['yes_ask'])}"
                    if r["venue"] == "polymarket_us":   # one market per game: the other team is the NO side
                        return f"{fmt(r['no_bid'])}/{fmt(r['no_ask'])}"
            return "-"
        for team_id, prefix in ((g["away_id"], "    "), (g["home_id"], "  @ ")):
            lines.append(f"{prefix}{teams.team(team_id).abbrev:<28} {quote(team_id, 'kalshi'):<13} "
                         f"{quote(team_id, 'polymarket_us')}")
    if ctx.run.errors:
        lines.append("Problems:")
        lines.extend("  - " + e for e in ctx.run.errors[:20])
    return "\n".join(lines)


@command("ratings-update", "Replay every stored NBA final through Elo and save the team ratings.",
         [(("--league",), {"default": "NBA", "choices": ["NBA"], "help": "league"}),
          (("--top",), {"type": int, "default": 30, "help": "how many teams to list (1-30)"})])
def ratings_update(ctx, args):
    from .models import ratings
    from .sports.nba import teams
    final, predictions = ratings.update(ctx.store, ctx.run)
    if not predictions:
        return "No finished games in the brain yet. Run pull-boxscores or backfill first."
    last = predictions[-1]["scheduled_at"][:10]
    seasons = sorted({p["season"] for p in predictions})
    lines = [f"Elo after {len(predictions)} games ({', '.join(seasons)}; last game {last}). "
             f"New rating rows: {ctx.run.counts.get('ratings_new', 0)}.",
             "  rank  team  rating"]
    ordered = sorted(final.items(), key=lambda kv: -kv[1])[:max(1, min(30, args.top))]
    for rank, (team_id, value) in enumerate(ordered, 1):
        lines.append(f"  {rank:>4}  {teams.team(team_id).abbrev:<4}  {value:7.1f}")
    lines.append("Note: these are end-of-data ratings. The new season's carry-over is applied at each team's first game.")
    return "\n".join(lines)


@command("watch-lineups", "On a game day, keep checking until every game's starters are confirmed (or projected).",
         [(("--league",), {"default": "NBA", "choices": ["NBA"], "help": "league"}),
          (("--date",), {"default": None, "help": "YYYY-MM-DD (default: today, US Eastern)"}),
          (("--once",), {"action": "store_true", "help": "one round only (no waiting)"}),
          (("--cutoff-minutes",), {"type": int, "default": 10, "help": "project starters this many minutes before tip (1-60)"})])
def watch_lineups(ctx, args, sleep=None, clock=None, fetch=None):
    import time
    from datetime import date, datetime, timedelta, timezone
    from .eastern import today_eastern
    from .sports.nba import lineups
    day = args.date or today_eastern()
    try:
        date.fromisoformat(day)
    except ValueError:
        raise ValueError("--date must be YYYY-MM-DD") from None
    if not 1 <= args.cutoff_minutes <= 60:
        raise ValueError("--cutoff-minutes must be 1-60")
    sleep = sleep or time.sleep
    clock = clock or (lambda: datetime.now(timezone.utc))
    state, rounds = {}, 0
    while True:
        report = lineups.poll(ctx.store, ctx.run, day, state, now=clock(), fetch=fetch,
                              cutoff=timedelta(minutes=args.cutoff_minutes))
        rounds += 1
        wait = lineups.next_wait(report, clock())
        if args.once or wait is None:
            break
        print(f"[{clock().strftime('%H:%M')} UTC] round {rounds} done; next check in {int(wait // 60)} min", flush=True)
        sleep(wait)
    ctx.run.count("rounds", rounds)
    text = f"Starters {day} after {rounds} round(s):\n" + lineups.coverage(report)
    if ctx.run.errors:
        text += "\nProblems:\n" + "\n".join("  - " + e for e in ctx.run.errors[:30])
    return text


@command("run-slate", "Freeze pregame forecasts for a day's games (never overwritten). NBA or a soccer competition.",
         [(("--league",), {"default": "NBA", "choices": ["NBA"] + SOCCER, "help": "league"}),
          (("--date",), {"default": None, "help": "YYYY-MM-DD (default: today, US Eastern)"}),
          (("--no-explain",), {"action": "store_true", "help": "skip AI/template explanations"})])
def run_slate_command(ctx, args):
    from datetime import date
    from .eastern import today_eastern
    from .run import forecast
    day = args.date or today_eastern()
    try:
        date.fromisoformat(day)
    except ValueError:
        raise ValueError("--date must be YYYY-MM-DD") from None
    if args.league in SOCCER:
        from .run import forecast_soccer
        games, rows, refused = forecast_soccer.run_slate(ctx.store, ctx.run, args.league, day, settings=ctx.settings,
                                                         explain=not getattr(args, "no_explain", False))
        c = ctx.run.counts
        names = {t["team_id"]: t["name"] for t in ctx.store.get_many(
            "teams", sorted({g[k] for g in games for k in ("home_id", "away_id")})).values()} if games else {}
        out = [f"{args.league} {day}: {c.get('games_forecast', 0)} matches forecast, {c.get('forecasts_new', 0)} new rows "
               f"({c.get('forecasts_unchanged', 0)} unchanged), {c.get('not_pregame', 0)} refused. 90-minute markets."]
        for g in games:
            p = {r["selection"]: r["probability"] for r in rows if r["game_id"] == g["game_id"] and r["market_type"] == "1x2"}
            if p:
                low = any("few matches" in m for r in rows if r["game_id"] == g["game_id"] for m in r["missing"])
                out.append(f"  {names.get(g['home_id'], '?')} v {names.get(g['away_id'], '?')}: home {p[g['home_id']]:.0%} "
                           f"draw {p['draw']:.0%} away {p[g['away_id']]:.0%}" + ("  [low data]" if low else ""))
        out.append("Baseline Poisson model (unproven; clubs outside our leagues are marked low data).")
        return "\n".join(out)
    rows, refused = forecast.run_slate(ctx.store, ctx.run, day, settings=ctx.settings, explain=not args.no_explain)
    c = ctx.run.counts
    text = (f"NBA {day}: {c.get('games_forecast', 0)} games forecast, {c.get('forecasts_new', 0)} new rows "
            f"({c.get('forecasts_unchanged', 0)} unchanged), {c.get('not_pregame', 0)} refused (already started).\n"
            + forecast.describe(rows, refused)
            + "\nPublished = one score grid (totals model). Elo = shadow (graded, not shown). Probabilities come only from models."
            + f"\nExplanations: {c.get('explanations_ai', 0)} by AI (validated), {c.get('explanations_template', 0)} template.")
    if ctx.run.errors:
        text += "\nProblems:\n" + "\n".join("  - " + e for e in ctx.run.errors[:20])
    return text


@command("value-view", "Most likely outcomes vs value against today's prices (after fees). Zero picks is fine.",
         [(("--league",), {"default": "NBA", "choices": ["NBA"] + SOCCER, "help": "league"}),
          (("--date",), {"default": None, "help": "YYYY-MM-DD (default: today, US Eastern)"}),
          (("--min-edge",), {"type": float, "default": 0.03, "help": "minimum edge after fees (0-0.5)"}),
          (("--top",), {"type": int, "default": 10, "help": "rows per list"})])
def value_view_command(ctx, args):
    from datetime import date, datetime, timezone
    from .eastern import today_eastern
    from .run import value
    from .sports.nba import slate, teams
    day = args.date or today_eastern()
    try:
        date.fromisoformat(day)
    except ValueError:
        raise ValueError("--date must be YYYY-MM-DD") from None
    if not 0 <= args.min_edge <= 0.5:
        raise ValueError("--min-edge must be 0-0.5")
    soccer = args.league != "NBA"
    if soccer:
        from .sports.soccer import slate as soccer_slate
        games = soccer_slate.pull(ctx.store, ctx.run, args.league, day, standings=False)
        names = {t["team_id"]: t.get("abbrev") or t["name"] for t in ctx.store.select_all(
            "teams", {"league_id": args.league}, order_by="team_id")}
        for g in games:                       # Champions League clubs belong to their domestic league
            for side in ("home_id", "away_id"):
                if g[side] not in names:
                    row = ctx.store.get("teams", {"team_id": g[side]})
                    names[g[side]] = (row.get("abbrev") or row["name"]) if row else g[side]
        full = {}
        for g in games:                       # same abbreviation on both sides (Celtic / Celje): use full names
            if names.get(g["home_id"]) == names.get(g["away_id"]):
                for side in ("home_id", "away_id"):
                    row = ctx.store.get("teams", {"team_id": g[side]})
                    full[g[side]] = row["name"] if row else g[side]
        names.update(full)
    else:
        from .sports.nba import kalshi_props
        games = slate.pull(ctx.store, ctx.run, day, standings=False)
        prop_quotes = kalshi_props.quotes(ctx.store, ctx.run, day, games)       # live, never stored
        player_names = {p["player_id"]: p["name"] for p in ctx.store.select_all(
            "players", {"league_id": "NBA"}, order_by="player_id")}
    from .run import gate
    market_gate = gate.read(gate.path_for(ctx.settings))      # written daily by the autopilot catch-up (C15)
    sport = "SOCCER" if soccer else "NBA"
    if market_gate:
        market_gate = {**market_gate, "markets": {k: v for k, v in market_gate["markets"].items() if k.startswith(sport + ":")}}
    likely, picks, passes = value.value_view(ctx.store, games, as_of=datetime.now(timezone.utc), min_edge=args.min_edge,
                                             prop_quotes=None if soccer else prop_quotes,
                                             behind=gate.behind_set(market_gate))
    by_id = {g["game_id"]: g for g in games}

    def label(f):
        g = by_id[f["game_id"]]
        if soccer:
            match = f"{names[g['home_id']]} v {names[g['away_id']]}"
            sel = names.get(f["selection"], f["selection"])
            line = "" if f["line"] is None else f" {f['line']:+g}" if f["market_type"] == "spread" else f" {f['line']:g}"
            return f"{match:<22} {f['market_type']:<6} {sel}{line}"
        match = f"{teams.team(g['away_id']).abbrev}@{teams.team(g['home_id']).abbrev}"
        sel = f["selection"]
        if f["market_type"].startswith("player_"):
            sel = f"{player_names.get(f['player_id'], f['player_id'])} {sel}"
        if sel.startswith("nba:team:"):
            team_part, _, direction = sel.partition("|")
            sel = teams.team(team_part).abbrev + (f" {direction}" if direction else "")
        line = "" if f["line"] is None else f" {f['line']:+g}" if f["market_type"] == "spread" else f" {f['line']:g}"
        return f"{match:<9} {f['market_type']:<9} {sel}{line}"
    out = [f"{args.league} {day} — MOST LIKELY (published model, trivial >95% hidden)"
           + (", 90 minutes:" if soccer else ":")]
    for item in likely[:args.top]:
        out.append(f"  {label(item['forecast']):<34} {item['forecast']['probability']:.1%}")
    unproven = value.unproven_markets(likely + picks + passes)
    out.append(f"VALUE vs price now (edge = model − ask − fee ≥ {args.min_edge:.0%}):")
    if unproven:
        out.append(f"  ⚠ No champion yet for: {', '.join(unproven)} (default recipe, never trained/approved).")
    out.append("  Edges show where the model DISAGREES with the market; no model has beaten the market on live games yet.")
    if not picks:
        out.append("  none — no forecast clears the bar. That is a valid answer.")
    for item in picks[:args.top]:
        b = item["best"]
        out.append(f"  {label(item['forecast']):<34} model {item['forecast']['probability']:.1%}  ask {b['ask']:.2f} "
                   f"({b['venue']})  fee {b['fee']:.2f}  edge {b['edge']:+.1%}"
                   + (f"  [{', '.join(item['reasons'])}]" if item["reasons"] else ""))
    reasons = {}
    for item in passes:
        for r in item["reasons"] or ["pass"]:
            reasons[r] = reasons.get(r, 0) + 1
    out.append("Passed: " + (", ".join(f"{k} {v}" for k, v in sorted(reasons.items())) or "none"))
    out.append(gate.describe(market_gate))
    if soccer:
        out.append("Soccer model = Poisson goals model (trained + approved; short live record: see `scorecard`); low_data clubs never get a pick.")
    out.append("Research only — not betting advice. Kalshi fee = 0.07·P·(1−P) rounded up (assumption; verify per series).")
    return "\n".join(out)


@command("settle", "After games end: store results, grade every frozen forecast, classify each error.",
         [(("--league",), {"default": "NBA", "choices": ["NBA"] + SOCCER, "help": "league"}),
          (("--date",), {"default": None, "help": "YYYY-MM-DD game date (default: yesterday, US Eastern)"})])
def settle_command(ctx, args):
    from datetime import date, timedelta
    from .eastern import today_eastern
    from .run import settle
    day = args.date or (date.fromisoformat(today_eastern()) - timedelta(days=1)).isoformat()
    try:
        date.fromisoformat(day)
    except ValueError:
        raise ValueError("--date must be YYYY-MM-DD") from None
    if args.league in SOCCER:
        games, reviews = settle.settle_soccer(ctx.store, ctx.run, args.league, day)
    else:
        games, reviews = settle.settle(ctx.store, ctx.run, day, settings=ctx.settings)
    c = ctx.run.counts
    lines = [f"{args.league} {day}: {c.get('results_new', 0)} new results, {c.get('reviews_new', 0)} new reviews "
             f"({c.get('reviews_unchanged', 0)} already graded); {c.get('games_unresolved', 0)} games not final yet."]
    for role, s in sorted(settle.summary(reviews).items()):
        scored = f"log loss {s['log_loss']:.3f}, Brier {s['brier']:.3f} (n={s['n']})" if s["n"] else "nothing scored"
        lines.append(f"  {role:<9} {scored}; outcomes {s['outcomes']}; error classes {s['classes']}")
    lines.append("One day proves nothing: judge models over many games (weekly report, P7).")
    if ctx.run.errors:
        lines.append("Problems:")
        lines.extend("  - " + e for e in ctx.run.errors[:20])
    return "\n".join(lines)


@command("ai-spend", "Show this month's AI spend against the cap (no AI call).")
def ai_spend(ctx, args):
    from .ai.client import month_spend
    cap = ctx.settings.ai_monthly_cap_usd
    spent = month_spend(ctx.store)
    state = "OFF (cap is 0)" if cap <= 0 else f"cap ${cap:.2f}, {spent / cap:.0%} used"
    return f"AI spend this month: ${spent:.4f} ({state}). Prices in ninety/ai/client.py are conservative."


@command("ai-check", "Make one tiny AI call to prove the key, JSON mode and spend logging work.")
def ai_check(ctx, args):
    from .ai.client import AIClient, month_spend
    client = AIClient(ctx.settings, ctx.store, ctx.run)
    result = client.complete_json(
        [{"role": "system", "content": "Reply with a JSON object only."},
         {"role": "user", "content": 'Return {"ok": true, "word": "ninety"}.'}],
        role="check", max_tokens=30)
    ok = result.content.get("ok") is True
    return (f"{'OK' if ok else 'UNEXPECTED REPLY'}: {result.model} answered {result.content}; "
            f"{result.tokens_in} in / {result.tokens_out} out tokens, ≈${result.cost_usd:.6f}. "
            f"Month spend now ${month_spend(ctx.store):.4f} of ${ctx.settings.ai_monthly_cap_usd:.2f}.")


@command("autopilot", "Do whatever is due right now (run by Task Scheduler every 15 minutes).",
         [(("--dry-run",), {"action": "store_true", "help": "only list what is due; change nothing"})])
def autopilot_command(ctx, args):
    from datetime import datetime, timezone
    from .run import autopilot
    report = autopilot.tick(ctx.store, ctx.run, ctx.settings, dry_run=args.dry_run)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"[{stamp}] autopilot{' (dry run)' if args.dry_run else ''}: "
             + ", ".join(f"{job} {outcome}" for job, outcome in report)]
    if ctx.run.errors:
        lines.extend("  - " + e for e in ctx.run.errors[:20])
    lines.extend("  * " + n for n in ctx.run.notes[:10])
    return "\n".join(lines)


@command("report", "How the frozen forecasts have done: scores, calibration, error classes, vs market, AI spend.",
         [(("--days",), {"type": int, "default": 7, "help": "window in days (1-365)"}),
          (("--league",), {"default": None, "help": "NBA or a soccer competition (default: all)"})])
def report_command(ctx, args):
    from .run import report
    if not 1 <= args.days <= 365:
        raise ValueError("--days must be 1-365")
    return report.describe(report.build(ctx.store, days=args.days, league=args.league))


@command("serve", "Open the local NINETY app at http://127.0.0.1:8090 (this PC only). Ctrl+C to stop.",
         [(("--port",), {"type": int, "default": 8090, "help": "port (1024-65535)"})])
def serve_command(ctx, args):
    from .run import report
    from .web import server
    if not 1024 <= args.port <= 65535:
        raise ValueError("--port must be 1024-65535")
    factory = (lambda: ctx.store) if ctx.store.backend == "supabase" else (lambda: open_store(ctx.settings))
    httpd = server.serve(factory, args.port, report_fn=lambda days: report.build(factory(), days=days))
    print(f"NINETY app: http://127.0.0.1:{args.port}  (Ctrl+C to stop)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return "Stopped."


@command("backfill-soccer-players", "Store player lines for a soccer competition-season's stored matches (resumable).",
         [(("--league",), {"required": True, "choices": SOCCER, "help": "competition"}),
          (("--season",), {"required": True, "help": "2024-25 or 2025-26 (MLS: 2025 or 2026)"}),
          (("--max-requests",), {"type": int, "default": 300, "help": "ESPN requests this run (1-3000)"}),
          (("--delay",), {"type": float, "default": 1.0, "help": "seconds between requests (0.5-10)"}),
          (("--team-stats",), {"action": "store_true", "help": "only team stats (corners, shots) for matches already done"})])
def backfill_soccer_players(ctx, args):
    from .sports.soccer import backfill as soccer_backfill
    if not 1 <= args.max_requests <= 3000 or not 0.5 <= args.delay <= 10:
        raise ValueError("--max-requests 1-3000, --delay 0.5-10")
    r = soccer_backfill.run_players(ctx.store, ctx.run, args.league, args.season,
                                    max_requests=args.max_requests, delay=args.delay, team_stats_only=args.team_stats)
    c = ctx.run.counts
    what = "team stats" if args.team_stats else "players"
    return (f"{args.league} {args.season} {what}: {r['done']}/{r['matches']} matches, "
            f"{c.get('team_stats_new' if args.team_stats else 'player_lines_new', 0)} new rows; {r['requests_used']} requests. "
            + ("COMPLETE." if r["complete"] else "Run again to continue."))


def _fmt_metrics(name, m):
    if not m or not m.get("n"):
        return f"  {name:<26} n=0"
    return (f"  {name:<26} n={m['n']:<5} log loss {m['log_loss']:.4f} (±{m['log_loss_se']:.4f})  "
            f"Brier {m['brier']:.4f}  accuracy {m['accuracy']:.1%}")


@command("train", "Fit a model's settings on past games (time-ordered) and save it as a challenger.",
         [(("--kind",), {"default": "elo", "choices": ["elo", "totals", "soccer", "props", "corners"], "help": "which model"}),
          (("--league",), {"default": "NBA", "choices": ["NBA"], "help": "league (soccer: all competitions)"}),
          (("--lineups",), {"action": "store_true",
                            "help": "soccer: keep the champion's settings, search only the starting-XI weight (C16)"}),
          (("--roles",), {"action": "store_true",
                          "help": "props: keep the champion's settings, search only role-aware minutes (C5c)"}),
          (("--around",), {"default": None, "help": "soccer --lineups: start from this version instead of the champion"}),
          (("--luck",), {"action": "store_true",
                         "help": "totals / props: keep the champion's settings, search only the three-point luck weight (C19)"}),
          (("--opponent",), {"action": "store_true",
                             "help": "props: keep the champion's settings, search only the opponent weight (C20)"}),
          (("--early",), {"action": "store_true",
                          "help": "totals: keep the champion's settings, search only the early-season boost (C18)"}),
          (("--b2b",), {"action": "store_true",
                        "help": "totals: keep the champion's settings, search only the back-to-back margin cost (C21)"})])
def train_command(ctx, args):
    from .models import trainer
    if args.kind == "totals":
        return _train_totals(ctx, early=args.early, luck=args.luck, b2b=args.b2b)
    if args.kind == "soccer":
        return _train_soccer(ctx, lineups=args.lineups, around=args.around)
    if args.kind == "props":
        return _train_props(ctx, roles=args.roles, luck=args.luck, opponent=args.opponent)
    if args.kind == "corners":
        return _train_corners(ctx)
    version_id, r = trainer.run_training(ctx.store, ctx.run)
    b = r["blocks"]
    lines = [f"Trained {args.kind} on {r['games']} games ({r['first_game'][:10]} to {r['last_game'][:10]}); "
             f"{r['grid_size']} settings tried.",
             f"Blocks: warm-up {b['warmup']}, dev {b['dev']} ({len(b['dev_months'])} months), "
             f"locked {b['locked']} (never used for choosing).",
             f"Chosen settings: {r['params']}",
             _fmt_metrics("dev (chosen on these)", r["dev"]),
             _fmt_metrics("rolling origin (honest)", r["rolling_origin"]),
             _fmt_metrics("LOCKED: this model", r["locked"]),
             _fmt_metrics("LOCKED: default Elo", r["baselines"]["default_elo_locked"]),
             _fmt_metrics(f"LOCKED: home {r['baselines']['home_rate']:.0%} always", r["baselines"]["home_rate_locked"]),
             "Calibration on LOCKED (band: predicted -> happened, n):"]
    for c in r["locked"].get("calibration", []):
        lines.append(f"    {c['band']}: {c['mean_p']:.2f} -> {c['observed']:.2f}  (n={c['n']})")

    def _paired(label, d):
        if not d or not d.get("n"):
            return f"  {label}: n=0"
        return (f"  {label}: difference {d['mean_difference']:+.4f} (±{d['se']:.4f}, n={d['n']}) -> "
                + {"A better": "this model is better", "B better": "this model is WORSE",
                   "not distinguishable": "not distinguishable yet"}[d["verdict"]])
    lines.append("Paired on the same locked games (log loss; negative = this model better):")
    lines.append(_paired("vs default Elo", r["paired"]["vs_default_elo"]))
    lines.append(_paired("vs home-rate baseline", r["paired"]["vs_home_rate"]))
    lines.append(f"Locked block looked at {r.get('locked_looks', '?')} time(s) for elo"
                 + (" - WARNING: it is getting less 'unseen'; judge on live frozen forecasts instead." if (r.get("locked_looks") or 0) > 5 else "."))
    if r.get("edge_of_grid"):
        lines.append(f"Warning: chosen {', '.join(r['edge_of_grid'])} at the edge of the search range; "
                     "the best value may lie beyond it (widen GRID in ninety/models/trainer.py).")
    lines.append(f"Saved as challenger {version_id}. To make it champion: "
                 f"python -m ninety promote --version {version_id} --approved-by Alex --confirm")
    return "\n".join(lines)


def _train_totals(ctx, early=False, luck=False, b2b=False):
    from .models import trainer
    version_id, r = trainer.run_totals_training(ctx.store, ctx.run, early=early, luck=luck, b2b=b2b)
    b = r["blocks"]

    def row(name, m):
        if not m.get("n"):
            return f"  {name:<30} n=0"
        return (f"  {name:<30} n={m['n']:<5} CRPS {m['crps']:.2f} (±{m['crps_se']:.2f})  MAE {m['mae']:.2f}  "
                f"bias {m['bias']:+.2f}")
    lines = [f"Trained totals on {r['games']} games ({r['first_game'][:10]} to {r['last_game'][:10]}); "
             f"{r['grid_size']} settings tried; real possessions for {r['possessions_known_share']:.0%} of games.",
             f"Blocks: warm-up {b['warmup']}, dev {b['dev']}, locked {b['locked']} (never used for choosing).",
             f"Chosen settings: {r['params']}; spread (sd) total {r['sigma_total']:.1f}, margin {r['sigma_margin']:.1f} points",
             "All numbers in points; lower CRPS/MAE = better; bias = forecast minus actual.",
             row("dev total", r["dev"]["total"]), row("LOCKED total: this model", r["locked"]["total"]),
             row("LOCKED total: baseline", r["baselines"]["locked"]["total"]),
             row("dev margin", r["dev"]["margin"]), row("LOCKED margin: this model", r["locked"]["margin"]),
             row("LOCKED margin: baseline", r["baselines"]["locked"]["margin"]),
             f"Baseline = {r['baselines']['description']}."]

    def _paired(label, d):
        if not d or not d.get("n"):
            return f"  {label}: n=0"
        return (f"  {label}: difference {d['mean_difference']:+.4f} (±{d['se']:.4f}, n={d['n']}) -> "
                + {"A better": "this model is better", "B better": "this model is WORSE",
                   "not distinguishable": "not distinguishable yet"}[d["verdict"]])
    lines.append("Paired on the same locked games (CRPS in points; negative = this model better):")
    lines.append(_paired("totals vs baseline", r["paired"]["total_crps_vs_baseline"]))
    lines.append(_paired("margins vs baseline", r["paired"]["margin_crps_vs_baseline"]))
    vc = r.get("vs_champion") or {}
    if vc:
        lines.append(f"vs current champion {vc.get('version_id', '?')} on the same locked games:")
        lines.append(row("LOCKED total: champion", vc["locked"]["total"]))
        lines.append(row("LOCKED margin: champion", vc["locked"]["margin"]))
        lines.append(_paired("totals vs champion", vc["total"]))
        lines.append(_paired("margins vs champion", vc["margin"]))
    sc = r.get("season_changes") or {}
    if sc:
        lines.append(f"Summer roster changes measured for {sc['teams']} team-seasons; largest: "
                     + ", ".join(f"{t.rsplit(':', 1)[-1]} {d:+.1f}" for t, d in sc["largest"])
                     + f" (roster_weight chosen: {r['params'].get('roster_weight', 0)}).")
    lines.append(f"Games with a known missing rotation player: {r.get('absences_known', 0)} team-games "
                 f"(injury_weight chosen: {r['params'].get('injury_weight', 0)}).")
    lines.append(f"Locked block looked at {r.get('locked_looks', '?')} time(s) for totals.")
    if r.get("edge_of_grid"):
        lines.append(f"Warning: chosen {', '.join(r['edge_of_grid'])} at the edge of the search range.")
    lines.append(f"Saved as challenger {version_id}.")
    return "\n".join(lines)


def _train_corners(ctx):
    from .models import corners_trainer
    versions, r = corners_trainer.run_training(ctx.store, ctx.run)
    fmt = lambda name, m: (f"  {name:<28} n={m['n']:<5} log loss {m['log_loss']:.4f}  "
                           f"mean expected {m['mean_expected']:.2f} vs actual {m['mean_actual']:.2f} total corners")
    verdict = lambda d: {"A better": "this model is better", "B better": "this model is WORSE",
                         "not distinguishable": "not distinguishable yet"}.get(d.get("verdict"), "n/a")
    pv, pb = r["paired"]["vs_default"], r["paired"]["vs_baseline"]
    lines = [f"Trained corners on {r['matches_with_corners']} matches with corner counts ({r['grid_size']} settings tried).",
             f"Chosen settings: {r['params']}",
             fmt("dev (chosen on these)", r["dev"]), fmt("LOCKED: this model", r["locked"]),
             fmt(f"LOCKED: {r.get('compared_with', 'default settings')[:26]}", r["default_locked"]), fmt("LOCKED: league average", r["baseline_locked"]),
             f"  paired vs default: {pv.get('mean_difference', 0):+.4f} (±{pv.get('se', 0):.4f}) -> {verdict(pv)}",
             f"  paired vs league average: {pb.get('mean_difference', 0):+.4f} (±{pb.get('se', 0):.4f}) -> {verdict(pb)}"]
    if r["edge_of_grid"]:
        lines.append(f"Warning: chosen {', '.join(r['edge_of_grid'])} at the edge of the search range.")
    lines.append(f"Saved {len(versions)} challengers (one per competition). Alex decides; promote all with:")
    lines.append(f"  python -m ninety promote --version {','.join(versions)} --approved-by Alex --confirm")
    return "\n".join(lines)


def _train_props(ctx, roles=False, luck=False, opponent=False):
    from .models import props_trainer
    version_id, r = props_trainer.run_training(ctx.store, ctx.run, roles=roles, luck=luck, opponent=opponent)
    d = r["paired_vs_default"]
    verdict = {"A better": "this model is better", "B better": "this model is WORSE",
               "not distinguishable": "not distinguishable yet"}.get(d.get("verdict"), "n/a")
    fmt = lambda name, m: (f"  {name:<26} n={m['n']:<6} log score {m['log_score']:.4f}  "
                           + "  ".join(f"{k} {v:.3f}" for k, v in m["per_stat"].items() if v is not None))
    lines = [f"Trained props on {r['cases']} player-games (sampled; {r['grid_size']} settings tried).",
             f"Chosen settings: {r['params']}",
             "Score = how surprised the model was by each real stat line (lower = better).",
             fmt("dev (chosen on these)", r["dev"]), fmt("LOCKED: this model", r["locked"]),
             fmt("LOCKED: default settings", r["default_locked"]),
             f"  paired vs that (current champion) on the same locked player-games: {d.get('mean_difference', 0):+.4f} "
             f"(±{d.get('se', 0):.4f}, n={d.get('n', 0)}) -> {verdict}",
             f"Locked block looked at {r['locked_looks']} time(s) for props."]
    if r["edge_of_grid"]:
        lines.append(f"Warning: chosen {', '.join(r['edge_of_grid'])} at the edge of the search range.")
    lines.append(f"Saved as challenger {version_id}. Alex decides (promote = props can give value picks).")
    return "\n".join(lines)


def _train_soccer(ctx, lineups=False, around=None):
    from .models import soccer_trainer
    versions, r = soccer_trainer.run_training(ctx.store, ctx.run, lineups=lineups, around=around)
    b = r["blocks"]

    def fmt(label, m):
        if not m.get("n"):
            return f"  {label:<34} n=0"
        return (f"  {label:<34} n={m['n']:<5} 1X2 log loss {m['log_loss_1x2']:.4f} (±{m['se']:.4f})  "
                f"BTTS {m['btts_log_loss']:.4f}  over 2.5 {m['over25_log_loss']:.4f}  goals bias {m['goals_bias']:+.2f}")

    def paired(label, d):
        if not d.get("n"):
            return f"  {label}: n=0"
        return (f"  {label}: difference {d['mean_difference']:+.4f} (±{d['se']:.4f}, n={d['n']}) -> "
                + {"A better": "this model is better", "B better": "this model is WORSE",
                   "not distinguishable": "not distinguishable yet"}[d["verdict"]])
    lines = [f"Trained soccer on {r['games']} matches ({r['grid_size']} settings tried); 90-minute scores.",
             f"Blocks: warm-up {b['warmup']}, dev {b['dev']}, locked {b['locked']} (never used for choosing), "
             f"history-only leagues {b['history']} (update ratings, never scored).",
             f"Chosen settings: {r['params']}",
             "Lower = better. 1X2 log loss of a coin-flip-between-three is 1.0986.",
             fmt("dev (chosen on these)", r["dev"]),
             fmt("LOCKED: this model", r["locked"]),
             fmt("LOCKED: default settings", r["baselines"]["default_settings_locked"]),
             f"  {'LOCKED: base rates ' + '/'.join(f'{x:.0%}' for x in r['baselines']['base_rates']):<34} "
             f"n={r['baselines']['base_rates_locked']['n']:<5} 1X2 log loss "
             f"{r['baselines']['base_rates_locked']['log_loss_1x2']:.4f} (1X2 only)",
             f"  BTTS on locked: happened {r['locked']['btts_rate']:.0%}, predicted {r['locked']['btts_predicted']:.0%}",
             "Paired on the same locked matches (negative = this model better):",
             paired("vs default settings", r["paired"]["vs_default_settings"]),
             paired("vs base rates", r["paired"]["vs_base_rates"])]
    if r.get("vs_same_without_lineups"):
        lines.append(paired("vs same settings WITHOUT the starting-XI term", r["vs_same_without_lineups"]))
    lines.append("Locked by competition:")
    for comp, m in r["per_competition_locked"].items():
        lines.append(fmt(comp, m))
    lines.append(f"Chosen on exact-score log loss. LOCKED exact-score log loss: this model {r['score_loss']['chosen']:.4f}, "
                 f"default {r['score_loss']['default']:.4f} (lower = better)")
    ex = r.get("extreme_goal_lines_locked") or {}
    for label in ("chosen", "default"):
        e = ex.get(label) or {}
        if e.get("n"):
            lines.append(f"Goal lines rated 85%+ on locked ({label}): n={e['n']} predicted {e['predicted']:.1%} happened {e['happened']:.1%}")
    lines.append(f"Expected goals per team on locked matches (predicted -> actual); max {r['max_xg_locked']}:")
    for c in r["xg_calibration_locked"]:
        lines.append(f"    {c['band']:<8} n={c['n']:<5} {c['predicted']:.2f} -> {c['actual']:.2f}")
    lines.append(f"Locked block looked at {r['locked_looks']} time(s) for soccer.")
    if r["edge_of_grid"]:
        lines.append(f"Warning: chosen {', '.join(r['edge_of_grid'])} at the edge of the search range.")
    lines.append(f"Saved {len(versions)} challengers (same settings, one per competition). Alex decides; to promote all:")
    lines.append(f"  python -m ninety promote --version {','.join(versions)} --approved-by Alex --confirm")
    return "\n".join(lines)


@command("promote","Make a challenger the champion model (needs Alex's explicit approval).",
         [(("--version",), {"required": True, "help": "model version id (several: comma-separated, e.g. all soccer)"}),
          (("--approved-by",), {"required": True, "help": "who approved (e.g. Alex)"}),
          (("--confirm",), {"action": "store_true", "help": "required: confirms the approval is real"})])
def promote_command(ctx, args):
    from .models import trainer
    if not args.confirm:
        raise ValueError("promotion changes which model makes forecasts; re-run with --confirm once Alex approves")
    versions = [v.strip() for v in args.version.split(",") if v.strip()]
    for version in versions:                       # check all first: never half-promote a set
        if ctx.store.get("model_versions", {"version_id": version}) is None:
            raise ValueError(f"no model version {version}")
    retired = []
    for version in versions:
        retired += trainer.promote(ctx.store, version, args.approved_by)
    ctx.run.count("retired", len(retired))
    return f"OK: {', '.join(versions)} now champion (approved by {args.approved_by})." + (
        f" Retired: {', '.join(retired)}." if retired else "")


@command("models", "List model versions and their status.",
         [(("--kind",), {"default": None, "help": "filter by kind, e.g. elo"})])
def models_command(ctx, args):
    where = {"kind": args.kind} if args.kind else {}
    rows = ctx.store.select_all("model_versions", where, order_by="created_at")
    if not rows:
        return "No model versions yet."
    out = []
    for r in rows:
        locked = (r.get("metrics") or {}).get("locked") or {}
        if locked.get("n") and "log_loss_1x2" in locked:
            score = f"locked 1X2 log loss {locked['log_loss_1x2']:.4f} n={locked['n']} (all competitions)"
        elif locked.get("n") and "log_score" in locked:
            score = f"locked props log score {locked['log_score']:.4f} n={locked['n']}"
        elif locked.get("n"):
            score = f"locked log loss {locked['log_loss']:.4f} n={locked['n']}"
        elif (locked.get("total") or {}).get("n"):
            score = (f"locked total CRPS {locked['total']['crps']:.2f}, margin CRPS {locked['margin']['crps']:.2f} "
                     f"n={locked['total']['n']}")
        else:
            score = "not evaluated"
        out.append(f"  {r['status']:<10} {r['version_id']:<40} {score}"
                   + (f"  approved by {r['approved_by']}" if r.get("approved_by") else ""))
    return "\n".join(out)


# ---------------- runner ----------------

def build_parser():
    parser = argparse.ArgumentParser(prog="python -m ninety", description="NINETY command menu")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("help", help="List commands.")
    for name, spec in sorted(COMMANDS.items()):
        p = sub.add_parser(name, help=spec["help"], description=spec["help"])
        for flags, kwargs in spec["arguments"]:
            p.add_argument(*flags, **kwargs)
    return parser


def menu():
    width = max(len(n) for n in COMMANDS)
    return "NINETY commands:\n" + "\n".join(f"  {n:<{width}}  {s['help']}" for n, s in sorted(COMMANDS.items())) \
        + "\n\nRun `python -m ninety <command> --help` for options."


def main(argv=None, settings=None, store=None):
    argv = sys.argv[1:] if argv is None else argv
    try:  # Windows consoles default to cp1252, which can't print "−" or "⚠" and used to fail the command
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in (None, "help"):
        print(menu())
        return 0 if args.command == "help" else 2
    own_store = store is None
    try:
        settings = settings or Settings.load()
        store = store or open_store(settings)
    except (StoreError, ValueError) as exc:
        print("FAILED: " + str(exc))
        return 1
    secrets = list(settings.secrets.values())
    run_args = {k: v for k, v in vars(args).items() if k != "command"}
    try:
        with RunLog(store, args.command, run_args, secrets=secrets) as run:
            output = COMMANDS[args.command]["func"](Context(settings, store, run), args)
        if output:
            print(output)
        return 0 if run.status != "failed" else 1
    except (StoreError, ValueError) as exc:
        message = str(exc)
        for secret in secrets:
            if isinstance(secret, str) and len(secret) >= 8:
                message = message.replace(secret, "***")
        print("FAILED: " + message[:300])
        return 1
    finally:
        _log_egress(settings, store, args.command)
        if own_store:
            store.close()


def _log_egress(settings, store, command):
    """Append this command's Supabase download bytes per table to runtime/egress.log (free plan: 5 GB/month)."""
    tally = getattr(store, "egress", None)
    if not tally:
        return
    try:
        path = Path(settings.local_db).parent / "egress.log"
        line = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "command": command,
                "bytes": sum(b for _, b in tally.values()),
                "tables": {t: v for t, v in sorted(tally.items(), key=lambda kv: -kv[1][1])}}
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError:
        pass


if __name__ == "__main__":
    raise SystemExit(main())
