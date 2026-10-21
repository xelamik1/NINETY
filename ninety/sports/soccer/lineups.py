"""Soccer starting XIs from the ESPN match summary (roadmap A5).

ESPN fills `rosters` (with `starter` flags and the formation) about an hour before kickoff. From
LINEUP_FROM before kickoff the autopilot checks each match; a club counts as CONFIRMED only with
exactly 11 starters, and a new snapshot is stored only when its XI changes. Never projected or
filled in: soccer models don't use starters yet, so a missing XI is simply "not published".
Rows go to `availability` (status "starting"), like NBA starters.
"""
from datetime import datetime, timedelta, timezone
from ... import providers
from ..nba.availability import _ensure_players, _row
from . import clubs, slate

LINEUP_FROM = timedelta(minutes=75)
STARTING = "starting"
SOURCE = "espn_summary_lineup"
XI = 11


def parse(summary, game, observed_at):
    """-> (players, {team_id: [availability rows]}) for clubs listing exactly 11 starters."""
    comp = summary["header"]["competitions"][0]
    sides = {c["homeAway"]: clubs.resolve_espn(c["team"]["id"]) for c in comp["competitors"]}
    if sides.get("home") != game["home_id"] or sides.get("away") != game["away_id"]:
        raise ValueError("summary is a different match")
    players, by_team = [], {}
    for roster in summary.get("rosters") or []:
        team_id = clubs.resolve_espn((roster.get("team") or {}).get("id"))
        if team_id not in (game["home_id"], game["away_id"]):
            continue
        rows = []
        for entry in roster.get("roster") or []:
            athlete = entry.get("athlete") or {}
            aid = str(athlete.get("id") or "")
            if not entry.get("starter") or not aid.isdigit():
                continue
            player_id = f"espn:soc:player:{aid}"
            players.append({"player_id": player_id, "league_id": game["league_id"],
                            "name": str(athlete.get("displayName") or aid),
                            "position": (entry.get("position") or {}).get("abbreviation"),
                            "provider_ids": {"espn": aid}, "last_team_id": team_id, "last_seen_at": None})
            rows.append(_row({"league_id": game["league_id"], "game_id": game["game_id"], "player_id": player_id,
                              "team_id": team_id, "status": STARTING, "detail": "starting XI",
                              "source": SOURCE, "source_published_at": None,
                              "raw": {"formation": roster.get("formation"),
                                      "formation_place": entry.get("formationPlace"),
                                      "position": (entry.get("position") or {}).get("abbreviation")}}, observed_at))
        if len(rows) == XI:
            by_team[team_id] = rows
        elif rows:
            by_team[team_id] = None                     # partial list: not confirmed
    return players, by_team


def latest_xi(store, game_id, team_id):
    rows = store.select("availability", {"game_id": game_id, "team_id": team_id, "status": STARTING},
                        order_by="observed_at", descending=True, limit=60)
    if not rows:
        return set()
    newest = rows[0]["observed_at"]
    return {r["player_id"] for r in rows if r["observed_at"] == newest}


def poll(store, run, games, fetch=providers.fetch_json, now=None):
    """Check every scheduled match within LINEUP_FROM of kickoff. -> {game_id: {team_id: status}}."""
    now = now or datetime.now(timezone.utc)
    observed_at = now.isoformat()
    report = {}
    for game in games:
        kickoff = datetime.fromisoformat(game["scheduled_at"].replace("Z", "+00:00"))
        if game.get("status") != "scheduled" or not (kickoff - LINEUP_FROM <= now < kickoff):
            continue
        response = fetch(slate.summary_url(game["league_id"], game["game_id"].rsplit(":", 1)[-1]))
        if response["status"] != "ok":
            run.error(f"{game['game_id']}: summary {response['status']} ({response['error_code']})")
            continue
        try:
            players, by_team = parse(response["body"], game, observed_at)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
            run.error(f"{game['game_id']}: lineup rejected ({exc})")
            continue
        status = {}
        for team_id in (game["home_id"], game["away_id"]):
            rows = by_team.get(team_id)
            if rows is None:
                status[team_id] = "partial" if team_id in by_team else "not published"
                continue
            status[team_id] = "confirmed"
            if {r["player_id"] for r in rows} != latest_xi(store, game["game_id"], team_id):
                _ensure_players(store, [p for p in players if p["last_team_id"] == team_id])
                store.insert("availability", rows)
                run.count("soccer_xi_snapshots", 1)
        report[game["game_id"]] = status
    return report
