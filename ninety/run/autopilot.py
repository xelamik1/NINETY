"""Autopilot: run by Windows Task Scheduler every 15 minutes; each tick does only what is due.

Schedule (US Eastern):
- Daily windows 09:00, 12:00, 15:00, 18:00 — once each per day:
  NBA slate + standings, injury snapshot, Kalshi/Polymarket prices, run-slate (frozen forecasts);
  soccer slates for all six competitions.
- Every NBA game, from 90 minutes before tip until tip: lineup poll each tick (starters are
  stored the moment ESPN publishes them; at the tick inside 15 minutes a labelled projection
  is stored for any team still unconfirmed).
- Every NBA game: re-forecast once inside 75 minutes before tip and once inside 20 minutes,
  so the latest injuries and starters are frozen before tip-off.
- After 06:00: settle yesterday's NBA games, once per day.
- After 07:00: small history catch-up (current MLS season, any unfinished days), once per day.

Safety:
- Everything it calls is idempotent (unchanged data writes nothing, forecasts never overwritten),
  so a repeated or late tick is harmless.
- A lock file stops two ticks overlapping; a lock older than 30 minutes is treated as stale.
- Each task runs on its own: one failure is logged and the others still run.
- State (which once-a-day jobs are done) lives in runtime/autopilot/<backend>-state.json.
"""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import uuid
from ..eastern import to_eastern
from ..times import Clock, instant as _instant

WINDOWS = (9, 12, 15, 18)
LINEUP_FROM = timedelta(minutes=90)
REFORECAST = (("t60", timedelta(minutes=75)), ("t15", timedelta(minutes=20)))
PROJECT_INSIDE = timedelta(minutes=15)
SETTLE_AFTER, CATCHUP_AFTER = 6, 7
PROPS_CLOSE_FROM = timedelta(minutes=20)       # C17: after the T-20 re-forecast (confirmed starters)
SOCCER_LINEUP_FROM = timedelta(minutes=75)    # = sports/soccer/lineups.LINEUP_FROM
LOCK_STALE = timedelta(minutes=30)
MAX_TRIES = 3                                 # a window whose pull keeps logging errors closes after 3 tries
SOCCER = ("EPL", "LALIGA", "LIGUE1", "BUNDESLIGA", "MLS", "UCL", "UEL", "UECL")
CATCHUP = (("MLS", "2026"), ("LIGUE1", "2025-26"), ("ELITESERIEN", "2026"))
HISTORY_ONLY = ("SERIEA", "PRIMEIRA", "EREDIVISIE", "BELPRO", "SUPERLIG", "AUTBL", "SCOPREM", "GRESL", "ELITESERIEN")


class Lock:
    """One autopilot at a time. The file holds two lines, time and token: the time is a lease the holder refreshes before
    every job, the token proves ownership, so a run never deletes a lock that a later run took over (AUDIT-3 F25)."""

    def __init__(self, path, now):
        self.path, self.now, self.held = Path(path), now, False
        self.token = uuid.uuid4().hex

    def _started(self):
        try:
            text = self.path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not text:            # created but not written yet: as old as the file itself, never instantly stale
            try:
                return datetime.fromtimestamp(self.path.stat().st_mtime, timezone.utc)
            except OSError:
                return None
        try:
            return datetime.fromisoformat(text.splitlines()[0])
        except ValueError:
            return self.now - LOCK_STALE - timedelta(seconds=1)

    def _owner(self):
        try:
            lines = self.path.read_text(encoding="utf-8").strip().splitlines()
        except OSError:
            return None
        return lines[1] if len(lines) > 1 else None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                # create-only: of two ticks starting at the same instant exactly one gets the lock
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                started = self._started()
                if started is not None and self.now - started < LOCK_STALE:
                    return self
                try:
                    self.path.unlink()              # stale (a crashed run): remove and try once more
                except FileNotFoundError:
                    pass
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(f"{self.now.isoformat()}\n{self.token}")
            self.held = True
            return self
        return self

    def refresh(self, now):
        """Renew the lease (called before each job), so a long tick is never mistaken for a crashed one."""
        if self.held and self._owner() == self.token:
            self.path.write_text(f"{now.isoformat()}\n{self.token}", encoding="utf-8")

    def __exit__(self, *exc):
        if self.held and self._owner() == self.token:     # only OUR lock: never a replacement owner's
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass


def default_actions(settings):
    """The real jobs. Tests replace these with stand-ins."""
    from ..sports.nba import availability, injury_report, kalshi, lineups, polymarket, rosters, slate
    from ..sports.soccer import backfill as soccer_backfill, slate as soccer_slate
    from . import forecast, forecast_soccer, settle

    def nba_window(store, run, day, now):
        games = slate.pull(store, run, day, now=now)
        availability.pull_injuries(store, run, now=now)
        injury_report.pull(store, run, now=now)
        kalshi.pull(store, run, day, games, now=now)
        polymarket.pull(store, run, games, now=now)
        forecast.run_slate(store, run, day, now=now, settings=settings)
        return games

    def soccer_window(store, run, day, now):
        from ..sports.soccer import kalshi as soccer_kalshi
        for comp in HISTORY_ONLY:              # keep their results current (ratings only; no prices or forecasts)
            soccer_slate.pull(store, run, comp, (to_eastern(now).date() - timedelta(days=1)).isoformat(),
                              now=now, standings=False)
        for comp in SOCCER:
            games = soccer_slate.pull(store, run, comp, day, now=now, standings=False)
            if games:
                soccer_kalshi.pull(store, run, comp, day, games, now=now)
                forecast_soccer.run_slate(store, run, comp, day, now=now, settings=settings)

    def lineup_poll(store, run, day, now, state):
        lineups.poll(store, run, day, state, now=now, cutoff=PROJECT_INSIDE,
                     evidence_dir=lineups.EVIDENCE_DIR if store.backend == "supabase" else None)

    def reforecast(store, run, day, now):
        availability.pull_injuries(store, run, now=now)
        injury_report.pull(store, run, now=now)
        forecast.run_slate(store, run, day, now=now, settings=settings)

    def settle_day(store, run, day, now):
        settle.settle(store, run, day, now=now, settings=settings)
        for comp in SOCCER:
            settle.settle_soccer(store, run, comp, day, now=now)

    def catchup(store, run, day, now):
        rosters.pull(store, run, now=now)            # trades / signings / new players, once a day
        from . import scorecard, storage
        card = scorecard.scorecard(store, "NBA", days=14, now=now)   # daily live judge in the log (C6a)
        ml = card.get("moneyline") or {}
        vm = ml.get("vs_market") or {}
        if vm.get("n"):
            run.count("scorecard_games", vm["n"])
            run.note(f"scorecard NBA 14d: moneyline model {vm['model']:.3f} vs market {vm['market']:.3f} "
                      f"({vm['mean_difference']:+.3f} ± {vm['se']:.3f}, n={vm['n']})")
        from . import gate                                # C15: markets where the model trails the market
        market_gate = gate.compute(store, now=now)
        gate.write(gate.path_for(settings), market_gate)
        run.note(gate.describe(market_gate))
        from ..features import soccer_lineup             # C16: past XI shares for soccer forecast replays
        from ..features.soccer import all_observations
        from ..models.soccer_trainer import finished
        games = finished(all_observations(store))
        clubs = {t for g in games if g["league_id"] in SOCCER for t in (g["home_id"], g["away_id"])}
        shares, _ = soccer_lineup.history_shares(games, soccer_lineup.team_logs(store, clubs))
        soccer_lineup.write_history(soccer_lineup.history_path(settings), shares, now)
        run.count("soccer_xi_history", len(shares))
        report = storage.check(store, now=now)          # storage watch (C11), once a day
        if report["warn"]:
            run.note(storage.describe(report).replace("\n", " "))
        if store.backend == "supabase":                   # A9: daily backup (the free plan keeps none)
            from . import backup
            try:
                summary = backup.backup(store, now=now)
                run.count("backup_rows_new", sum(v["new"] for v in summary.values()))
            except Exception as exc:                      # never blocks the rest of catch-up; retried tomorrow
                run.note(f"backup FAILED: {type(exc).__name__}: {str(exc)[:200]}")
        for comp, season in CATCHUP:
            soccer_backfill.run_season(store, run, comp, season, max_requests=40, delay=1.0)

    def todays_soccer(store, day):
        """Today's soccer matches from the local copy (the soccer windows keep them fresh; no extra pulls)."""
        from ..store.cache import cached_rows
        out = []
        for comp in SOCCER:
            latest = {}
            for g in cached_rows(store, "games", {"league_id": comp}):
                latest[g["game_id"]] = g
            out += [g for g in latest.values()
                    if to_eastern(datetime.fromisoformat(g["scheduled_at"].replace("Z", "+00:00"))).date().isoformat() == day]
        return out

    def todays_games(store, run, day, now):
        return slate.pull(store, run, day, now=now, standings=False) + todays_soccer(store, day)

    def soccer_lineups(store, run, day, now):
        from ..sports.soccer import lineups as soccer_lineups_mod
        todays = todays_soccer(store, day)
        report = soccer_lineups_mod.poll(store, run, todays, now=now)
        # C16: once an XI is out, re-forecast with it - only for versions that read XIs; unchanged inputs
        # store nothing, so re-checking every poll is safe
        confirmed = {gid for gid, status in (report or {}).items() if "confirmed" in status.values()}
        due = [g for g in todays if g["game_id"] in confirmed and forecast_soccer.uses_lineups(store, g["league_id"])]
        if due:
            forecast_soccer.forecast_games(store, run, due, now, settings=settings)

    def props_close(store, run, day, now):
        from ..sports.nba import kalshi_props
        from ..store.cache import cached_rows
        latest = {}
        for g in cached_rows(store, "games", {"league_id": "NBA"}):
            latest[g["game_id"]] = g
        due = [g for g in latest.values() if g["status"] == "scheduled"
               and _instant(g["scheduled_at"]) - PROPS_CLOSE_FROM <= now < _instant(g["scheduled_at"])]
        kalshi_props.store_closing(store, run, day, due, now=now)

    return {"nba_window": nba_window, "soccer_window": soccer_window, "lineup_poll": lineup_poll,
            "props_close": props_close,
            "reforecast": reforecast, "settle": settle_day, "catchup": catchup, "todays_games": todays_games,
            "soccer_lineups": soccer_lineups}


def plan(now, games, done):
    """Pure: what is due at `now`. -> list of (job, key, extra)."""
    et = to_eastern(now)
    day = et.date().isoformat()
    due = []
    current = [h for h in WINDOWS if et.hour >= h]
    if current:
        key = f"{day}:window:{current[-1]:02d}"
        if key not in done:                        # each sport retries on its own key (AUDIT-3 F23)
            due.append(("nba_window", key, {}))
        if key + ":soccer" not in done:
            due.append(("soccer_window", key + ":soccer", {}))
    for g in games:
        if g.get("status") != "scheduled":
            continue
        tip = _instant(g["scheduled_at"])
        if g.get("league_id", "NBA") != "NBA":                  # soccer: starting XIs only (A5)
            if tip - SOCCER_LINEUP_FROM <= now < tip:
                due.append(("soccer_lineups", None, {}))
            continue
        if tip - LINEUP_FROM <= now < tip:
            due.append(("lineup_poll", None, {"game_id": g["game_id"]}))
        if tip - PROPS_CLOSE_FROM <= now < tip:
            due.append(("props_close", None, {}))
        for label, before in REFORECAST:
            key = f"{g['game_id']}:{label}"
            if tip - before <= now < tip and key not in done:
                due.append(("reforecast", key, {"game_id": g["game_id"]}))
    if et.hour >= SETTLE_AFTER and f"{day}:settle" not in done:
        due.append(("settle", f"{day}:settle", {"day": (et.date() - timedelta(days=1)).isoformat()}))
    if et.hour >= CATCHUP_AFTER and f"{day}:catchup" not in done:
        due.append(("catchup", f"{day}:catchup", {}))
    return due


def load_state(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {"done": {}, "lineups": {}}


def save_state(path, state, now=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=14)).isoformat()   # the tick's clock, not the wall
    state["done"] = {k: v for k, v in state["done"].items() if v >= cutoff}      # keep two weeks
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True, default=str), encoding="utf-8")
    os.replace(tmp, path)


def tick(store, run, settings, now=None, root="runtime", actions=None, dry_run=False):
    """One autopilot run. Returns a list of (job, outcome) for the report."""
    now = now or datetime.now(timezone.utc)
    actions = actions or default_actions(settings)
    folder = Path(root) / "autopilot"
    state_path = folder / f"{store.backend}-state.json"
    report = []
    clock = Clock(now)
    with Lock(folder / f"{store.backend}.lock", now) as lock:
        if not lock.held:
            return [("tick", "skipped: another autopilot run is still going")]
        state = load_state(state_path)
        day = to_eastern(now).date().isoformat()
        try:
            games = actions["todays_games"](store, run, day, now) or []
        except Exception as exc:                       # noqa: BLE001 — one failure must not stop the tick
            run.error(f"autopilot: today's games failed ({type(exc).__name__}: {str(exc)[:120]})")
            games = []
        due = plan(now, games, state["done"])
        polled = set()
        for job, key, extra in due:
            if job in ("lineup_poll", "soccer_lineups", "props_close"):
                if job in polled:
                    continue                           # one poll covers every game of the day
                polled.add(job)
            if dry_run:
                report.append((job, "due"))
                continue
            lock.refresh(clock())
            errors_before = len(run.errors)
            try:
                if job == "lineup_poll":
                    saved = state.setdefault("lineups", {}).setdefault(day, {})
                    lineup_state = {}
                    if saved.get("last_injuries"):
                        lineup_state["last_injuries"] = datetime.fromisoformat(saved["last_injuries"])
                    actions[job](store, run, day, now, lineup_state)
                    state["lineups"][day] = _jsonable(lineup_state)
                elif job == "settle":
                    actions[job](store, run, extra["day"], now)
                else:
                    actions[job](store, run, day, now)
                # a pull that logged errors (provider down, rejected payload) returns normally: retry it on the
                # next ticks instead of closing the window, at most MAX_TRIES times (AUDIT-3 F22)
                tries = state.setdefault("tries", {})
                if key and len(run.errors) > errors_before and tries.get(key, 0) + 1 < MAX_TRIES:
                    tries[key] = tries.get(key, 0) + 1
                    report.append((job, "partial: will retry"))
                    continue
                if key:
                    state["done"][key] = now.isoformat()
                    tries.pop(key, None)
                run.count(f"autopilot_{job}", 1)
                report.append((job, "ok" if len(run.errors) == errors_before else "partial"))
            except Exception as exc:                   # noqa: BLE001
                run.error(f"autopilot {job} failed ({type(exc).__name__}: {str(exc)[:160]})")
                report.append((job, "failed"))
        if not dry_run:
            state["lineups"] = {d: v for d, v in state.get("lineups", {}).items() if d >= day}
            state["tries"] = {k: v for k, v in state.get("tries", {}).items() if k[:10] >= day}
            save_state(state_path, state, now)
    return report or [("tick", "nothing due")]


def _jsonable(lineup_state):
    """lineups.poll keeps datetimes and game dicts in its state; keep only what's needed between ticks."""
    out = {}
    if lineup_state.get("last_injuries"):
        value = lineup_state["last_injuries"]
        out["last_injuries"] = value.isoformat() if hasattr(value, "isoformat") else value
    return out
