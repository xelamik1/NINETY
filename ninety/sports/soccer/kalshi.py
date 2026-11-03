"""Kalshi soccer markets (read-only) -> `price_snapshots` (roadmap P10.7).

Ticker shapes (checked live 2026-10-19):
    KXUCLGAME-26OCT20FCPPSV-FCP     1X2: FC Porto (home) vs PSV, YES = Porto wins
    KXUCLGAME-26OCT20FCPPSV-TIE     1X2: YES = draw
    KXUCLTOTAL-26OCT21SPOASK-6      total goals: YES = over floor_strike (5.5)
    KXUCLBTTS-26OCT21SPOASK-BTTS    both teams to score: YES = both score
    KXUCLSPREAD-26OCT21SPOASK-SPO3  YES = Sporting wins by more than floor_strike (2.5)
SOCCER TICKERS ARE HOME FIRST, THEN AWAY (the NBA's are away first).
All settle after 90 minutes plus stoppage time: no extra time, no penalties.

Same rules as the NBA module: club codes resolve per competition through clubs.py (never by
name), a market is `matched` only if date, both clubs and home/away agree with one stored
game, empty book sides are null, fees null (P3.2/B4 handles Kalshi fees).
"""
from datetime import datetime
import hashlib
import json
import re
from ... import providers
from ...eastern import to_eastern
from ..nba.kalshi import MONTHS, _price, fetch_open_markets
from . import clubs
from ..prices import store_changed
from ...times import Clock

KINDS = {"GAME": "1x2", "TOTAL": "total", "BTTS": "btts", "SPREAD": "spread",
         "CORNERS": "corners_total"}     # B12: "9+ total corners", whole match INCLUDING extra time (Kalshi rules)
_EVENT = re.compile(r"^(KX[A-Z0-9]+?)(GAME|TOTAL|BTTS|SPREAD|CORNERS)-(\d{2})([A-Z]{3})(\d{2})([A-Z0-9]{4,10})$")


def series_for(competition):
    prefix = clubs.KALSHI_SERIES[competition][:-len("GAME")]
    return {kind: prefix + kind for kind in KINDS}


def parse_event(event_ticker, competition):
    m = _EVENT.match(event_ticker or "")
    if not m or m.group(4) not in MONTHS:
        return None
    _, kind, yy, mon, dd, pair = m.groups()
    try:
        day = datetime(2000 + int(yy), MONTHS[mon], int(dd)).date().isoformat()
    except ValueError:
        return None
    splits = []
    for cut in range(2, len(pair) - 1):
        home = clubs.resolve_kalshi(competition, pair[:cut])
        away = clubs.resolve_kalshi(competition, pair[cut:])
        if clubs.UNMATCHED not in (home, away) and home != away:
            splits.append((home, away))
    return {"kind": KINDS[kind], "date": day, "splits": splits}


def _game_date(game):
    return to_eastern(datetime.fromisoformat(game["scheduled_at"].replace("Z", "+00:00"))).date().isoformat()


def snapshot_row(market, competition, games, observed_at):
    ticker = market["ticker"]
    event = parse_event(market.get("event_ticker"), competition)
    suffix = ticker.rsplit("-", 1)[-1]
    status, game, selection, reason = "unmatched", None, None, None
    market_type = event["kind"] if event else None
    if event is None:
        reason = "unrecognised ticker"
    elif not event["splits"]:
        reason = "unknown club code"
    elif len(event["splits"]) > 1:
        status, reason = "ambiguous", "club codes split more than one way"
    else:
        home_id, away_id = event["splits"][0]
        fits = [g for g in games if g["home_id"] == home_id and g["away_id"] == away_id and _game_date(g) == event["date"]]
        if not fits:
            reason = "no stored game with these clubs (home first) on this date"
        elif len(fits) > 1:
            status, reason = "ambiguous", "more than one stored game fits"
        else:
            game = fits[0]
            if market_type == "1x2":
                selection = "draw" if suffix == "TIE" else clubs.resolve_kalshi(competition, suffix)
            elif market_type == "total":
                selection = "over" if market.get("strike_type") == "greater" else None
            elif market_type == "btts":
                selection = "btts_yes" if suffix == "BTTS" else None
            elif market_type == "corners_total":
                selection = "over" if market.get("strike_type") in ("greater_or_equal", "greater") else None
            elif market_type == "spread":
                selection = clubs.resolve_kalshi(competition, re.sub(r"\d+$", "", suffix))
            if selection not in ("draw", "over", "btts_yes", home_id, away_id):
                game, selection, reason = None, None, "YES side not understood"
            else:
                status = "matched"
    line = market.get("floor_strike") if market_type in ("total", "spread", "corners_total") else None
    if market_type == "corners_total" and isinstance(line, (int, float)) and market.get("strike_type") == "greater_or_equal":
        line = line - 0.5                     # "9+" = over 8.5
    yes_bid = _price(market.get("yes_bid_dollars"), market.get("yes_bid_size_fp"))
    yes_ask = _price(market.get("yes_ask_dollars"), market.get("yes_ask_size_fp"))
    content = {
        "venue": "kalshi", "instrument": ticker, "league_id": competition,
        "game_id": game["game_id"] if game else None, "match_status": status, "market_type": market_type,
        "selection": selection, "player_id": None,
        "line": float(line) if isinstance(line, (int, float)) else None,
        "yes_bid": yes_bid, "yes_ask": yes_ask,
        "no_bid": round(1 - yes_ask, 4) if yes_ask is not None else None,
        "no_ask": round(1 - yes_bid, 4) if yes_bid is not None else None,
        "depth": {"yes_bid_size": market.get("yes_bid_size_fp"), "yes_ask_size": market.get("yes_ask_size_fp"),
                  "levels": "top_of_book"},
        "fees": None,
        "rules": {"primary": market.get("rules_primary"), "settles_on": "90 minutes + stoppage time",
                  "yes_means": {"1x2": "selection wins / draw", "total": "goals > line",
                                "btts": "both teams score", "spread": "selection wins by more than line"}.get(market_type)},
        "source_time": providers.timestamp(market["updated_time"]) if market.get("updated_time") else None,
        "raw": {"event_ticker": market.get("event_ticker"), "title": market.get("title"),
                "volume": market.get("volume_fp"), "match_reason": reason,
                "event_date": event["date"] if event else None},
    }
    digest = hashlib.sha256(json.dumps([content, observed_at], sort_keys=True).encode()).hexdigest()
    return {"id": f"price:{digest[:32]}", **content, "observed_at": observed_at}


def pull(store, run, competition, day, games, fetch=providers.fetch_json, now=None):
    clock = Clock(now)              # each series is stamped when ITS response arrived (AUDIT-3 F2)
    rows = []
    for kind, series in series_for(competition).items():
        markets, error = fetch_open_markets(series, fetch)
        observed_at = clock().isoformat()
        if error:
            run.error(error)
        for market in markets:
            event = parse_event(market.get("event_ticker"), competition)
            if event is None or event["date"] != day:
                continue
            rows.append(snapshot_row(market, competition, games, observed_at))
    store_changed(store, run, rows)
    for status in ("matched", "unmatched", "ambiguous"):
        n = sum(r["match_status"] == status for r in rows)
        if n:
            run.count(f"prices_{status}", n)
    return rows
