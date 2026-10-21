"""Current NBA rosters from ESPN -> players (fix 2026-10-20).

Box scores only tell us where a player LAST played. After trades and signings that is stale
(Brandon Ingram: last box score TOR, now LAC), and players who have not played yet (rookies,
two-way signings) have no players row at all, so injury lists can't be matched to them.
A roster is a fresh observation: each listed player gets last_team_id = that team, stamped with
the pull time. A later box score (newer last_seen_at) still wins, as before.
Other provider ids already stored for a player are kept.
"""
from collections import Counter
from datetime import datetime, timezone
from ... import providers
from .boxscore import _upsert_players
from . import teams

URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{espn_id}/roster"


def parse(body, team):
    """One roster response -> players rows (without last_seen_at)."""
    if str((body.get("team") or {}).get("id")) != team.espn_id:
        raise ValueError(f"roster is for team {(body.get('team') or {}).get('id')}, expected {team.espn_id}")
    rows = []
    for athlete in body.get("athletes") or []:
        espn_id = providers.text(athlete.get("id")) if athlete.get("id") is not None else ""
        name = str(athlete.get("displayName") or athlete.get("fullName") or "").strip()
        if not espn_id.isdigit() or not name:
            continue                                   # never invent an id or a name
        rows.append({"player_id": f"espn:nba:player:{espn_id}", "league_id": "NBA", "name": name,
                     "position": (athlete.get("position") or {}).get("abbreviation"),
                     "provider_ids": {"espn": espn_id}, "last_team_id": team.team_id})
    return rows


def pull(store, run, fetch=None, now=None):
    """Every team's roster -> players. Returns the number of players written or confirmed."""
    fetch = fetch or providers.fetch_json
    now = now or datetime.now(timezone.utc)
    rows = []
    for team in teams.TEAMS:
        response = fetch(URL.format(espn_id=team.espn_id))
        if response["status"] != "ok":
            run.error(f"roster {team.abbrev}: {response['status']} ({response['error_code']})")
            continue
        try:
            found = parse(response["body"], team)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            run.error(f"roster {team.abbrev} rejected ({exc})")
            continue
        if not 8 <= len(found) <= 25:
            run.error(f"roster {team.abbrev}: {len(found)} players looks wrong; skipped")
            continue
        rows += found
    counts = Counter(r["player_id"] for r in rows)
    for pid in sorted(p for p, n in counts.items() if n > 1):   # on two rosters at once = data glitch
        run.error(f"{pid} listed on two rosters; left unchanged")
    unique = [r for r in rows if counts[r["player_id"]] == 1]
    existing = store.get_many("players", [r["player_id"] for r in unique])
    stamp = now.isoformat()
    final = []
    for row in unique:
        old = existing.get(row["player_id"]) or {}
        moved = old.get("last_team_id") and old["last_team_id"] != row["last_team_id"]
        if moved:
            run.count("roster_moves", 1)
        final.append({**row, "provider_ids": {**(old.get("provider_ids") or {}), **row["provider_ids"]},
                      "position": row["position"] or old.get("position"), "last_seen_at": stamp})
    for i in range(0, len(final), 400):               # the store takes at most 500 rows per call
        _upsert_players(store, final[i:i + 400])
    run.count("roster_players", len(final))
    return len(final)
