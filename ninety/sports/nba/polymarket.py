"""Polymarket US NBA game-winner markets (read-only public data) -> `price_snapshots`.

Polymarket US lists one moneyline market per NBA game, found by slug
(checked live 2026-10-10):  aec-nba-<away>-<home>-<YYYY-MM-DD US game date>
e.g. aec-nba-lac-tor-2026-10-10. Team codes are Polymarket's own (Phoenix = `pho`).

Rules kept here:
- We build the slug from a stored ESPN game, then CHECK the market we get back:
  both teams, home/away ordering and start time (within 3 hours) must agree,
  otherwise the row is stored as `unmatched` with no game_id.
- YES = the market side marked `long`; its team must be one of the game's teams.
- Book prices: best bid/offer with quantity > 0. An empty side is null, not 0.
- 404 = this game is not listed on Polymarket US. Counted, nothing stored.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from ... import providers
from ...eastern import to_eastern
from . import teams
from ..prices import store_changed

BASE = "https://gateway.polymarket.us/v1/"
MAX_START_GAP = timedelta(hours=3)
DEPTH_LEVELS = 5


def _instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def slug_for(game):
    day = to_eastern(_instant(game["scheduled_at"])).date().isoformat()
    away, home = teams.code_for(game["away_id"], "polymarket_us"), teams.code_for(game["home_id"], "polymarket_us")
    return f"aec-nba-{away}-{home}-{day}"


def _levels(side):
    out = []
    for level in side or []:
        try:
            price, qty = float(level["px"]["value"]), float(level["qty"])
        except (KeyError, TypeError, ValueError):
            continue
        if qty > 0 and 0 <= price <= 1:
            out.append({"price": price, "qty": qty})
    return out


def snapshot_row(market, book, game, observed_at):
    sides = market.get("marketSides") or []
    teams_seen = {}
    for side in sides:
        team = side.get("team") or {}
        teams_seen[side.get("long")] = (teams.resolve("polymarket_us", str(team.get("abbreviation"))),
                                        team.get("ordering"))
    reason = None
    long_team, long_order = teams_seen.get(True, (None, None))
    short_team, short_order = teams_seen.get(False, (None, None))
    expected = {game["away_id"]: "away", game["home_id"]: "home"}
    start = market.get("gameStartTime")
    if market.get("marketType") != "moneyline" or len(sides) != 2:
        reason = "not a two-sided moneyline market"
    elif {long_team, short_team} != set(expected):
        reason = "market teams differ from the stored game"
    elif expected[long_team] != long_order or expected[short_team] != short_order:
        reason = "home/away order differs from the stored game"
    elif not start or abs(_instant(start) - _instant(game["scheduled_at"])) > MAX_START_GAP:
        reason = "start time differs from the stored game by more than 3 hours"
    matched = reason is None
    market_data = (book or {}).get("marketData") or {}
    bids, offers = _levels(market_data.get("bids")), _levels(market_data.get("offers"))
    best_bid = max((l["price"] for l in bids), default=None)
    best_ask = min((l["price"] for l in offers), default=None)
    content = {
        "venue": "polymarket_us", "instrument": market.get("slug"), "league_id": "NBA",
        "game_id": game["game_id"] if matched else None,
        "match_status": "matched" if matched else "unmatched",
        "market_type": "moneyline", "selection": long_team if matched else None, "player_id": None, "line": None,
        "yes_bid": best_bid, "yes_ask": best_ask,
        "no_bid": round(1 - best_ask, 4) if best_ask is not None else None,
        "no_ask": round(1 - best_bid, 4) if best_bid is not None else None,
        "depth": {"bids": sorted(bids, key=lambda l: -l["price"])[:DEPTH_LEVELS],
                  "offers": sorted(offers, key=lambda l: l["price"])[:DEPTH_LEVELS]},
        "fees": None,
        "rules": {"description": market.get("description"), "yes_means": "selection wins",
                  "sports_market_type": market.get("sportsMarketType")},
        "source_time": providers.timestamp(market["updatedAt"]) if market.get("updatedAt") else None,
        "raw": {"market_id": market.get("id"), "question": market.get("question"),
                "game_start": start, "book_state": market_data.get("state"),
                "book_time": market_data.get("transactTime"), "match_reason": reason,
                "active": market.get("active"), "closed": market.get("closed")},
    }
    digest = hashlib.sha256(json.dumps([content, observed_at], sort_keys=True).encode()).hexdigest()
    return {"id": f"price:{digest[:32]}", **content, "observed_at": observed_at}


def pull(store, run, games, fetch=providers.fetch_json, now=None):
    """Snapshot the Polymarket US game market for each stored scheduled/live game."""
    observed_at = (now or datetime.now(timezone.utc)).isoformat()
    rows = []
    for game in [g for g in games if g["status"] in ("scheduled", "live", "delayed")]:
        slug = slug_for(game)
        response = fetch(BASE + "market/slug/" + slug)
        if response["status"] == "not_found":
            run.count("polymarket_not_listed", 1)
            continue
        if response["status"] != "ok" or not isinstance((response["body"] or {}).get("market"), dict):
            run.error(f"polymarket {slug}: {response['status']} ({response['error_code']})")
            continue
        book = fetch(BASE + "markets/" + slug + "/book")
        if book["status"] != "ok":
            run.error(f"polymarket {slug} book: {book['status']} ({book['error_code']})")
            continue
        try:
            rows.append(snapshot_row(response["body"]["market"], book["body"], game, observed_at))
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            run.error(f"polymarket {slug}: rejected ({exc})")
    if rows:
        store_changed(store, run, rows)
    for status in ("matched", "unmatched"):
        n = sum(r["match_status"] == status for r in rows)
        if n:
            run.count(f"polymarket_{status}", n)
    return rows
