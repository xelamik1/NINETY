"""Live mode + search for the app (roadmap B10 part 2).

live(): current score/clock (and NBA live box) straight from ESPN. DISPLAY ONLY: it reads the
store to find the game, never writes, and never touches the frozen forecasts.
search(): teams, players and nearby games by name (accent- and case-insensitive).
"""
from datetime import datetime, timezone
import unicodedata
from .. import providers
from ..store.cache import cached_rows


def _instant(v):
    return datetime.fromisoformat(v.replace("Z", "+00:00"))


def summary_url(league, game_id):
    espn_id = game_id.rsplit(":", 1)[-1]
    if not espn_id.isdigit():
        return None
    if league == "NBA":
        return f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event={espn_id}"
    from ..sports.soccer import clubs
    code = clubs.ESPN_CODES.get(league)
    return f"https://site.api.espn.com/apis/site/v2/sports/soccer/{code}/summary?event={espn_id}" if code else None


def live(store, game_id, fetch=None):
    rows = store.select("games", {"game_id": game_id}, order_by="observed_at", descending=True, limit=1)
    if not rows:
        return None
    url = summary_url(rows[0]["league_id"], game_id)
    if url is None:
        return {"game_id": game_id, "available": False}
    response = (fetch or providers.fetch_json)(url)
    if response["status"] != "ok":
        return {"game_id": game_id, "available": False, "reason": response["status"]}
    body = response["body"] or {}
    try:
        comp = body["header"]["competitions"][0]
        status = comp["status"]
        sides = {c["homeAway"]: c for c in comp["competitors"]}
    except (KeyError, IndexError, TypeError):
        return {"game_id": game_id, "available": False, "reason": "unreadable"}
    kind = status.get("type") or {}
    out = {"game_id": game_id, "available": True, "state": kind.get("state"), "detail": kind.get("shortDetail"),
           "clock": status.get("displayClock"), "period": status.get("period"),
           "score": [sides.get("home", {}).get("score"), sides.get("away", {}).get("score")], "players": []}
    for team in (body.get("boxscore") or {}).get("players") or []:            # NBA live box
        for group in team.get("statistics") or []:
            keys = group.get("keys") or []
            for a in group.get("athletes") or []:
                stats = dict(zip(keys, a.get("stats") or []))
                if stats.get("minutes") not in (None, "", "0", "--"):
                    out["players"].append({"name": (a.get("athlete") or {}).get("displayName"),
                                           "min": stats.get("minutes"), "pts": stats.get("points"),
                                           "reb": stats.get("rebounds"), "ast": stats.get("assists")})
    return out


def fold(text):
    return unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()


def search(store, q, limit=30, now=None):
    needle = fold(q).strip()
    if len(needle) < 2:
        return {"query": q, "results": [], "note": "type at least 2 letters"}
    results = []
    teams = store.select_all("teams", order_by="team_id")
    names = {t["team_id"]: t["name"] for t in teams}
    for t in teams:
        if needle in fold(t["name"]) or needle == fold(t.get("abbrev")):
            results.append({"kind": "team", "id": t["team_id"], "name": t["name"], "league": t["league_id"]})
    for p in store.select_all("players", order_by="player_id"):
        if needle in fold(p["name"]):
            results.append({"kind": "player", "id": p["player_id"], "name": p["name"], "league": p["league_id"],
                            "team": names.get(p.get("last_team_id"))})
    team_hits = {r["id"] for r in results if r["kind"] == "team"}
    if team_hits:
        now = now or datetime.now(timezone.utc)
        latest = {}
        for g in cached_rows(store, "games", {}):
            if g["home_id"] in team_hits or g["away_id"] in team_hits:
                latest[g["game_id"]] = g
        near = sorted([g for g in latest.values() if abs((_instant(g["scheduled_at"]) - now).days) <= 7],
                      key=lambda g: g["scheduled_at"])
        for g in near:
            results.append({"kind": "game", "id": g["game_id"], "league": g["league_id"], "status": g["status"],
                            "name": f"{names.get(g['away_id'], g['away_id'])} @ {names.get(g['home_id'], g['home_id'])}",
                            "scheduled_at": g["scheduled_at"]})
    return {"query": q, "results": results[:limit]}
