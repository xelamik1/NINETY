"""Read-only views for the app. Everything comes from the store; nothing is computed here
except picking the newest rows and sorting. Probabilities are the frozen model numbers."""
from datetime import datetime, timedelta, timezone
from ..eastern import to_eastern
from ..run import value
from ..store.cache import cached_rows

TEAM_MARKETS = ("moneyline", "total", "spread", "1x2", "btts")


def _instant(v):
    return datetime.fromisoformat(v.replace("Z", "+00:00"))


def _eastern_day(game):
    return to_eastern(_instant(game["scheduled_at"])).date().isoformat()


def latest_games(store, league, day):
    latest = {}
    for g in cached_rows(store, "games", {"league_id": league}):
        latest[g["game_id"]] = g
    return sorted([g for g in latest.values() if _eastern_day(g) == day], key=lambda g: g["scheduled_at"])


def team_names(store, ids):
    return {t["team_id"]: t["name"] for t in store.get_many("teams", sorted(set(ids))).values()} if ids else {}


def newest_published(store, game_id):
    latest = {}
    for f in store.select_all("forecasts", {"game_id": game_id}, order_by="made_at"):
        if (f["inputs"] or {}).get("role") == "published":
            latest[(f["market_type"], f["selection"], f["player_id"], f["line"])] = f
    return list(latest.values())


def _brief(f):
    return {"market": f["market_type"], "selection": f["selection"], "player_id": f["player_id"], "line": f["line"],
            "probability": f["probability"], "made_at": f["made_at"], "horizon": f["horizon"],
            "model_version": f["model_version"], "missing": f["missing"], "reasoning": f.get("reasoning")}


def slate(store, league, day):
    games = latest_games(store, league, day)
    names = team_names(store, [g[k] for g in games for k in ("home_id", "away_id")])
    out = []
    now = datetime.now(timezone.utc)
    for g in games:
        published = [f for f in newest_published(store, g["game_id"]) if f["market_type"] in TEAM_MARKETS]
        win = {f["selection"]: f["probability"] for f in published if f["market_type"] in ("moneyline", "1x2")}
        prices = value.latest_prices(store, g["game_id"], now)
        market = {}
        for sel in list(win):
            quotes = value.quote_for({"market_type": "1x2" if league != "NBA" else "moneyline", "selection": sel,
                                      "line": None}, prices, g)
            asks = [q["ask"] for q in quotes if q["ask"] is not None]
            if asks:
                market[sel] = min(asks)
        out.append({"game_id": g["game_id"], "scheduled_at": g["scheduled_at"], "status": g["status"],
                    "home": {"id": g["home_id"], "name": names.get(g["home_id"], g["home_id"])},
                    "away": {"id": g["away_id"], "name": names.get(g["away_id"], g["away_id"])},
                    "score": [g["home_score"], g["away_score"]] if g["home_score"] is not None else None,
                    "model_win": win, "market_ask": market, "forecast_count": len(published)})
    return {"league": league, "date": day, "games": out}


def game(store, game_id):
    rows = store.select("games", {"game_id": game_id}, order_by="observed_at", descending=True, limit=1)
    if not rows:
        return None
    g = rows[0]
    published = newest_published(store, game_id)
    names = team_names(store, [g["home_id"], g["away_id"]])
    player_ids = sorted({f["player_id"] for f in published if f["player_id"]})
    players = {pid: r["name"] for pid, r in store.get_many("players", player_ids).items()} if player_ids else {}
    team = [_brief(f) for f in published if f["market_type"] in TEAM_MARKETS]
    props = sorted([dict(_brief(f), player=players.get(f["player_id"], f["player_id"]))
                    for f in published if f["market_type"].startswith("player_")],
                   key=lambda p: -p["probability"])
    starters = {}
    for team_id in (g["home_id"], g["away_id"]):
        for status in ("starting", "projected_starting"):
            rows_s = store.select("availability", {"game_id": game_id, "team_id": team_id, "status": status},
                                  order_by="observed_at", descending=True, limit=20)
            if rows_s:
                newest = rows_s[0]["observed_at"]
                ids = [r["player_id"] for r in rows_s if r["observed_at"] == newest]
                names_s = store.get_many("players", ids)
                starters[team_id] = {"kind": "confirmed" if status == "starting" else "projected",
                                     "players": [names_s.get(i, {}).get("name", i) for i in ids]}
                break
    reviews = []
    if g["status"] == "final":
        ids = [f["forecast_id"] for f in published]
        for r in store.select_all("reviews", order_by="created_at"):
            if r["forecast_id"] in ids:
                reviews.append({"forecast_id": r["forecast_id"], "outcome": r["outcome"], "error_class": r["error_class"],
                                "log_loss": r["log_loss"], "ai_review": (r.get("ai_review") or {}).get("output")})
    return {"game_id": game_id, "league": g["league_id"], "scheduled_at": g["scheduled_at"], "status": g["status"],
            "home": {"id": g["home_id"], "name": names.get(g["home_id"], g["home_id"])},
            "away": {"id": g["away_id"], "name": names.get(g["away_id"], g["away_id"])},
            "score": [g["home_score"], g["away_score"]] if g["home_score"] is not None else None,
            "regulation_score": (g.get("raw") or {}).get("regulation_score"),
            "team_markets": team, "props": props, "starters": starters, "reviews": reviews}
