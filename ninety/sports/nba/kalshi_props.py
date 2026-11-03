"""Kalshi NBA player-prop prices, read live for value-view (roadmap P1.7c).

Kalshi lists ~5,500 prop markets on a full night (5 stats x ~25 players x several lines). Storing every
snapshot would cost ~6 MB a day on the free plan, so props are priced on demand instead. The one
exception (C17): just before tip-off the autopilot stores each player x stat's MAIN line (YES mid
nearest 50%) once, so the scorecard can judge the props model against the closing market (~1 MB/day).

    KXNBAPTS-26OCT21SACLAC-SACPACHIUWA9-15   "Precious Achiuwa: 15+ points"   YES = 15 or more (floor_strike 14.5)

The player comes from the title's name, matched ONLY against the team's current roster (players
last seen on that team): exactly one match, or the market is skipped. The team comes from the ticker
suffix and must be one of the two teams in the event.
"""
from datetime import datetime, timezone
import hashlib
import json
import re
from ...providers import fetch_json
from .injury_report import _norm
from .kalshi import _price, fetch_open_markets, parse_event
from . import teams

SERIES = {"KXNBAPTS": "player_points", "KXNBAREB": "player_rebounds", "KXNBAAST": "player_assists",
          "KXNBA3PT": "player_threes", "KXNBAPRA": "player_pra"}
_TITLE = re.compile(r"^(?P<name>.+?):\s*(?P<count>\d+)\+")
_SUFFIXES = re.compile(r"(jr|sr|ii|iii|iv)$")


def _key(name):
    return _SUFFIXES.sub("", _norm(name))


def _team_in(suffix, pair):
    for cut in (3, 2, 4):
        team = teams.resolve("kalshi", suffix[:cut])
        if team in pair:
            return team
    return None


def quotes(store, run, day, games, fetch=fetch_json):
    """-> list of {game_id, market_type, player_id, line, yes_bid, yes_ask, no_bid, no_ask, instrument}."""
    by_pair = {}
    for g in games:
        by_pair.setdefault((g["away_id"], g["home_id"]), []).append(g)
    roster = {}
    for p in store.select_all("players", {"league_id": "NBA"}, order_by="player_id"):
        if p.get("last_team_id"):
            roster.setdefault((p["last_team_id"], _key(p["name"])), []).append(p["player_id"])
    out = []
    for series, market_type in SERIES.items():
        markets, error = fetch_open_markets(series, fetch)
        if error:
            run.error(error)
        for m in markets:
            event = parse_event(m.get("event_ticker"))
            if not event or event["date"] != day or len(event["splits"]) != 1:
                continue
            pair = event["splits"][0]
            candidates = by_pair.get(pair) or []
            title = _TITLE.match(str(m.get("title") or ""))
            suffix = m["ticker"].rsplit("-", 2)[-2] if m["ticker"].count("-") >= 3 else ""
            team = _team_in(suffix, pair)
            if len(candidates) != 1 or not title or team is None or m.get("strike_type") not in (None, "greater"):
                run.count("props_unmatched", 1)
                continue
            ids = roster.get((team, _key(title.group("name")))) or []
            if len(ids) != 1:
                run.count("props_player_unmatched", 1)
                continue
            line = m.get("floor_strike")
            if not isinstance(line, (int, float)):
                line = int(title.group("count")) - 0.5
            yes_bid = _price(m.get("yes_bid_dollars"), m.get("yes_bid_size_fp"))
            yes_ask = _price(m.get("yes_ask_dollars"), m.get("yes_ask_size_fp"))
            out.append({"game_id": candidates[0]["game_id"], "market_type": market_type, "player_id": ids[0],
                        "line": float(line), "instrument": m["ticker"], "venue": "kalshi",
                        "yes_bid": yes_bid, "yes_ask": yes_ask,
                        "no_bid": round(1 - yes_ask, 4) if yes_ask is not None else None,
                        "no_ask": round(1 - yes_bid, 4) if yes_bid is not None else None})
    run.count("props_quotes", len(out))
    return out


def prob_over(forecast, line):
    """P(count > line | he plays) from a stored prop forecast. Kalshi's rules (checked 2026-10-21):
    "If a player is inactive, or active but never takes the court, the market settles to a fair price",
    so a DNP is not a loss and the pmf's "if he plays" probability is the right one. None if no pmf."""
    d = forecast.get("distribution") or {}
    if "probs" not in d:
        return None
    start, probs = d["start"], d["probs"]
    from ...models.props import MAX_COUNT
    last = start + len(probs) - 1
    if last >= MAX_COUNT.get(d.get("stat"), float("inf")) and line >= last:
        return None         # the model's top bucket holds "cap or more" (tail folded in): above it we can't tell (F21)
    over = sum(p for i, p in enumerate(probs) if start + i > line)
    total = sum(probs) or 1.0
    return over / total


MAX_CLOSE_GAP = 0.10        # a main line only counts with a real two-sided book


def closing_rows(quotes, now):
    """Live quotes -> price_snapshots rows: per (game, prop market, player) the line whose YES mid is nearest 50%."""
    best = {}
    for q in quotes:
        if q["yes_bid"] is None or q["yes_ask"] is None or q["yes_ask"] - q["yes_bid"] > MAX_CLOSE_GAP:
            continue
        key = (q["game_id"], q["market_type"], q["player_id"])
        mid = (q["yes_bid"] + q["yes_ask"]) / 2
        if key not in best or (abs(mid - 0.5), q["line"]) < (abs(best[key][0] - 0.5), best[key][1]["line"]):
            best[key] = (mid, q)
    observed_at = now.isoformat()
    rows = []
    for _, q in sorted(best.values(), key=lambda mq: mq[1]["instrument"]):
        content = {"venue": "kalshi", "instrument": q["instrument"], "league_id": "NBA", "game_id": q["game_id"],
                   "match_status": "matched", "market_type": q["market_type"], "selection": "over",
                   "player_id": q["player_id"], "line": q["line"], "yes_bid": q["yes_bid"], "yes_ask": q["yes_ask"],
                   "no_bid": q["no_bid"], "no_ask": q["no_ask"], "depth": None, "fees": None,
                   "rules": {"yes_means": "player count > line", "dnp": "settles to a fair price"},
                   "source_time": None, "raw": {"role": "props_close"}}
        digest = hashlib.sha256(json.dumps([content, observed_at], sort_keys=True).encode()).hexdigest()
        rows.append({"id": f"price:{digest[:32]}", **content, "observed_at": observed_at})
    return rows


def store_closing(store, run, day, games, now=None, fetch=fetch_json):
    """C17: store the main prop line per player x stat for `games` (those about to tip). Change-only."""
    from ..prices import store_changed
    if not games:
        return []
    now = now or datetime.now(timezone.utc)
    stored = store_changed(store, run, closing_rows(quotes(store, run, day, games, fetch=fetch), now))
    run.count("props_close_rows", len(stored))
    return stored
