"""Starters for every NBA game, confirmed or clearly marked as projected.

ESPN publishes starters in the game summary shortly before tip-off. `poll()` checks
each upcoming game from 90 minutes before tip and stores the starters the moment they
appear. If they change later (a late scratch), a new snapshot is stored; the old one
stays, so we always know what was known when.

A team counts as CONFIRMED only with exactly 5 starters. Fewer = not confirmed yet.

If a game reaches its cutoff (default 10 minutes before tip) without confirmed
starters, we store a PROJECTION: that team's starters from its previous game minus
anyone listed Out or Doubtful in the latest injury snapshot. It is labelled
`projected_starting` / `ninety_projection` and never mixed with confirmed rows. We
never invent a replacement: if only 4 are left, the projection says "4 of 5".
"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from ... import details, providers
from . import availability, slate, teams

WATCH_FROM = timedelta(minutes=90)
DEFAULT_CUTOFF = timedelta(minutes=10)
INJURY_EVERY = timedelta(minutes=30)
CONFIRMED = "starting"
PROJECTED = "projected_starting"
PROJECTION_SOURCE = "ninety_projection"
OUT_STATUSES = ("out", "doubtful")


def _instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _tip(game):
    return _instant(game["scheduled_at"])


def latest_starters(store, game_id, team_id, status=CONFIRMED):
    """Most recent starter snapshot for one team in one game -> (set of player_ids, observed_at) or (set(), None)."""
    rows = store.select("availability", {"game_id": game_id, "team_id": team_id, "status": status},
                        order_by="observed_at", descending=True, limit=50)
    if not rows:
        return set(), None
    newest = rows[0]["observed_at"]
    return {r["player_id"] for r in rows if r["observed_at"] == newest}, newest


def _summary_url(game):
    return details.detail_endpoint({"provider_event_id": game["game_id"].rsplit(":", 1)[-1], "league": "NBA"})[1]


EVIDENCE_DIR = Path("runtime/debug/lineups")
EVIDENCE_WINDOW = timedelta(minutes=30)


def keep_evidence(game, body, observed_at, folder, limit=4):
    """Save the raw pregame summary near tip when starters are missing (2026-10-20: none confirmed on
    opening night). Lets us see whether ESPN publishes starters pregame at all. Local only, never stored."""
    folder = Path(folder)
    gid = game["game_id"].rsplit(":", 1)[-1]
    if len(list(folder.glob(f"{gid}-*.json"))) >= limit:
        return None
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{gid}-{observed_at[:16].replace(':', '')}.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def check_game(store, run, game, fetch, observed_at, evidence_dir=None):
    """Fetch one summary; store starters per team if exactly 5 and changed. -> {team_id: 'confirmed'|'partial'|'none'}.
    evidence_dir: keep the raw summary there if starters are not all confirmed (see keep_evidence)."""
    response = fetch(_summary_url(game))
    if response["status"] != "ok":
        run.error(f"{game['game_id']}: summary {response['status']} ({response['error_code']})")
        return {}
    result = _check_body(store, run, game, response, observed_at)
    missing = [t for t in (game["home_id"], game["away_id"]) if result.get(t) != "confirmed"]
    core_info = None
    if missing and game.get("status") == "scheduled":
        players, rows, core_info = core_lineup(game, fetch, observed_at)
        for team_id, status in _store_starters(store, run, game, players, rows, missing).items():
            if status == "confirmed":                 # the second source can only add, never downgrade
                result[team_id] = status
                run.count("starters_from_core", 1)
    if evidence_dir and (not result or any(v != "confirmed" for v in result.values())):
        keep_evidence(game, {"summary": response["body"], "core": core_info}, observed_at, evidence_dir)
    return result


def _check_body(store, run, game, response, observed_at):
    try:
        players, rows = availability.parse_lineup(response["body"], game, observed_at)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        run.error(f"{game['game_id']}: lineup rejected ({exc})")
        return {}
    return _store_starters(store, run, game, players, rows)


def _store_starters(store, run, game, players, rows, teams_wanted=None):
    """Store each team's starters if exactly 5 and different from the latest stored set."""
    result = {}
    for team_id in (teams_wanted or (game["home_id"], game["away_id"])):
        team_rows = [r for r in rows if r["team_id"] == team_id]
        if len(team_rows) != 5:
            result[team_id] = "partial" if team_rows else "none"
            if team_rows:
                run.error(f"{game['game_id']}: {teams.team(team_id).abbrev} lists {len(team_rows)} starters, "
                          "not 5; not treated as confirmed")
            continue
        current, _ = latest_starters(store, game["game_id"], team_id)
        new_set = {r["player_id"] for r in team_rows}
        if new_set != current:
            availability._ensure_players(store, [p for p in players if p["last_team_id"] == team_id])
            store.insert("availability", team_rows)
            run.count("starter_snapshots", 1)
            if current:
                run.count("starter_changes", 1)
        result[team_id] = "confirmed"
    return result


CORE_URL = "https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba/events/{e}/competitions/{e}"
CORE_SOURCE = "espn_core_lineup"


def core_lineup(game, fetch, observed_at):
    """Second starters source (A3b, 2026-10-21): ESPN's core API competition rosters carry a `starter` flag
    and the competition a `lineupAvailable` switch. The site summary never showed starters before tip on
    opening week; whether this one does is what the evidence files record. -> (players, rows, info)"""
    event = game["game_id"].rsplit(":", 1)[-1]
    response = fetch(CORE_URL.format(e=int(event)))
    if response["status"] != "ok":
        return [], [], {"error": response["status"]}
    body = response["body"]
    info = {"lineupAvailable": body.get("lineupAvailable"), "rosters": {}}
    players, rows = [], []
    for c in body.get("competitors") or []:
        team_id = teams.resolve("espn_id", str(c.get("id")))
        if team_id not in (game["home_id"], game["away_id"]):
            continue
        ref = str((c.get("roster") or {}).get("$ref") or "")
        if not ref:
            info["rosters"][team_id] = "no roster link"
            continue
        ref = "https://" + ref.split("://", 1)[-1]
        if not ref.startswith("https://sports.core.api.espn.com/"):
            info["rosters"][team_id] = "unexpected roster host"
            continue
        roster = fetch(ref)
        if roster["status"] != "ok":
            info["rosters"][team_id] = roster["status"]
            continue
        entries = (roster["body"] or {}).get("entries") or []
        starters = [x for x in entries if x.get("starter") is True and str(x.get("playerId") or "").isdigit()]
        info["rosters"][team_id] = {"entries": len(entries), "starters": len(starters)}
        for x in starters:
            pid = f"espn:nba:player:{x['playerId']}"
            players.append({"player_id": pid, "league_id": "NBA", "name": str(x.get("displayName") or x["playerId"]),
                            "position": None, "provider_ids": {"espn": str(x["playerId"])}, "last_team_id": team_id,
                            "last_seen_at": None})
            rows.append(availability._row({"league_id": "NBA", "game_id": game["game_id"], "player_id": pid,
                                           "team_id": team_id, "status": "starting", "detail": None,
                                           "source": CORE_SOURCE, "source_published_at": None,
                                           "raw": {"lineup_available": body.get("lineupAvailable")}}, observed_at))
    return players, rows, info


def _previous_game(store, team_id, before):
    candidates = []
    for side in ("home_id", "away_id"):
        candidates += store.select("games", {side: team_id, "status": "final"}, order_by="scheduled_at",
                                   descending=True, limit=20)
    earlier = [g for g in candidates if _instant(g["scheduled_at"]) < before]
    return max(earlier, key=lambda g: _instant(g["scheduled_at"])) if earlier else None


def _ruled_out(store, team_id, as_of):
    """Players listed Out/Doubtful in the newest injury snapshot taken before `as_of`."""
    markers = [m for m in store.select("availability", {"team_id": team_id, "status": "team_snapshot"},
                                       order_by="observed_at", descending=True, limit=20)
               if _instant(m["observed_at"]) <= as_of]
    if not markers:
        return set(), None
    snapshot = markers[0]["observed_at"]
    rows = store.select("availability", {"team_id": team_id, "observed_at": snapshot}, limit=200)
    return {r["player_id"] for r in rows if r["status"] in OUT_STATUSES and r["player_id"]}, snapshot


def project(store, run, game, team_id, observed_at):
    """Store a labelled projection for a team without confirmed starters. Returns the row count."""
    now = _instant(observed_at)
    prev = _previous_game(store, team_id, _tip(game))
    if prev is None:
        run.error(f"{game['game_id']}: no previous game for {teams.team(team_id).abbrev}; no projection possible")
        return 0
    logs = store.select("player_game_logs", {"game_id": prev["game_id"], "team_id": team_id}, limit=100)
    last_starters = {r["player_id"] for r in logs if r["starter"] is True}
    out, snapshot = _ruled_out(store, team_id, now)
    # a starter who has since moved to another team (roster seen by now) is not projected
    known = store.get_many("players", sorted(last_starters))
    moved = sorted(pid for pid, p in known.items() if p.get("last_team_id") not in (None, team_id)
                   and p.get("last_seen_at") and _instant(p["last_seen_at"]) <= now)
    keep = sorted(last_starters - out - set(moved))
    removed = sorted(last_starters & out)
    rows = [{"id": f"avail:proj:{game['game_id']}:{team_id}:{pid}:{observed_at}", "league_id": "NBA",
             "game_id": game["game_id"], "player_id": pid, "team_id": team_id, "status": PROJECTED,
             "detail": "previous game's starters minus Out/Doubtful and players now on another team", "source": PROJECTION_SOURCE,
             "source_published_at": None, "observed_at": observed_at,
             "raw": {"based_on_game": prev["game_id"], "removed_out_or_doubtful": removed, "removed_moved_team": moved,
                     "injury_snapshot": snapshot, "count": len(keep), "complete": len(keep) == 5}}
            for pid in keep]
    if rows:
        store.insert("availability", rows)
    run.count("projections", 1)
    if len(keep) != 5:
        run.error(f"{game['game_id']}: projected {teams.team(team_id).abbrev} starters are {len(keep)} of 5 "
                  f"(last game had {len(last_starters)}, removed {len(removed)}); not filled in")
    return len(rows)


def poll(store, run, day, state, fetch=None, now=None, cutoff=DEFAULT_CUTOFF, evidence_dir=None):
    """One round over the day's games. `state` (dict) persists between rounds. Returns status per game.
    evidence_dir: where to keep raw summaries near tip when starters are missing (None = don't)."""
    fetch = fetch or providers.fetch_json
    now = now or datetime.now(timezone.utc)
    observed_at = now.isoformat()
    last_injuries = state.get("last_injuries")
    if last_injuries is None or now - last_injuries >= INJURY_EVERY:
        availability.pull_injuries(store, run, fetch=fetch, now=now)
        state["last_injuries"] = now
    games = slate.pull(store, run, day, fetch=fetch, now=now, standings=False)
    report = state.setdefault("report", {})
    for game in games:
        gid, tip = game["game_id"], _tip(game)
        entry = report.setdefault(gid, {"game": game, "teams": {}})
        entry["game"] = game
        if game["status"] != "scheduled" or now >= tip:
            entry["done"] = True
            continue
        if now < tip - WATCH_FROM:
            continue
        for team_id, status in check_game(store, run, game, fetch, observed_at,
                                          evidence_dir=evidence_dir if now >= tip - EVIDENCE_WINDOW else None).items():
            team = entry["teams"].setdefault(team_id, {})
            if status == "confirmed" and "confirmed_at" not in team:
                team["confirmed_at"] = now
            team["last"] = status
        if now >= tip - cutoff:
            for team_id in (game["home_id"], game["away_id"]):
                team = entry["teams"].setdefault(team_id, {})
                if "confirmed_at" not in team and "projected_at" not in team:
                    # confirmed starters already in the brain (an earlier run) always win over a projection
                    if latest_starters(store, gid, team_id)[0]:
                        team["confirmed_at"] = team.get("confirmed_at") or now
                        continue
                    if latest_starters(store, gid, team_id, PROJECTED)[0]:
                        team["projected_at"] = now
                        continue
                    project(store, run, game, team_id, observed_at)
                    team["projected_at"] = now
    return report


def next_wait(report, now):
    """Seconds until the next round: 2 min inside T-30 of any open game, else 5 min; None when all have tipped."""
    open_tips = [_tip(e["game"]) for e in report.values() if not e.get("done") and _tip(e["game"]) > now]
    if not open_tips:
        return None
    soonest = min(open_tips)
    if soonest - now > WATCH_FROM + timedelta(minutes=5):
        return min(1800, (soonest - WATCH_FROM - now).total_seconds())   # sleep until the watch window opens
    return 120 if soonest - now <= timedelta(minutes=30) else 300


def coverage(report):
    """Plain-text table: per game and team, confirmed (how long before tip) / projected / missing."""
    lines = []
    for entry in sorted(report.values(), key=lambda e: e["game"]["scheduled_at"]):
        g = entry["game"]
        parts = []
        for team_id in (g["away_id"], g["home_id"]):
            t = entry["teams"].get(team_id, {})
            if "confirmed_at" in t:
                mins = int((_tip(g) - t["confirmed_at"]).total_seconds() // 60)
                parts.append(f"{teams.team(team_id).abbrev} confirmed {mins} min before tip")
            elif "projected_at" in t:
                parts.append(f"{teams.team(team_id).abbrev} PROJECTED (not confirmed)")
            else:
                parts.append(f"{teams.team(team_id).abbrev} not checked yet")
        lines.append(f"  {teams.team(g['away_id']).abbrev} @ {teams.team(g['home_id']).abbrev}: " + "; ".join(parts))
    return "\n".join(lines) or "  no games"
