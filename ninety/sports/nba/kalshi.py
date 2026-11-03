"""Kalshi NBA markets (read-only public data) -> `price_snapshots`.

Ticker shape (checked live 2026-10-10):
    KXNBAGAME-26OCT16DENLAL-LAL     moneyline, DEN @ LAL on 16 Oct 2026, YES = LAL wins
    KXNBATOTAL-26OCT10SASPHX-243    total, YES = over floor_strike (242.5)
    KXNBASPREAD-26OCT10SASPHX-SAS9  spread, YES = SAS wins by more than floor_strike (8.5)
    KXNBATEAMTOTAL-26OCT21ATLORL-ORL117  team total, YES = ORL scores over floor_strike (116.5)
The date is the US game date; teams are away then home.

Rules kept here:
- The YES side comes from the ticker's team code only. The rules text says
  "Los Angeles" for both LA teams, so text is never used to pick a team.
- A market is `matched` only if its date, both teams AND home/away order agree with
  one stored ESPN game. Otherwise `unmatched` (no such game / unknown code) or
  `ambiguous` (several splits or games fit). Unmatched rows are still stored, with
  no game_id, so nothing is silently dropped or forced.
- A book side with zero size has no order: its price is stored as null, not 0.
- Fees are not known from this feed and stay null (P3.2 models Kalshi fees).
"""
from datetime import date, datetime
import hashlib
import json
import re
from urllib.parse import urlencode
from ... import providers
from ...eastern import to_eastern
from . import teams
from ..prices import store_changed
from ...times import Clock

BASE = "https://external-api.kalshi.com/trade-api/v2/markets?"
SERIES = {"KXNBAGAME": "moneyline", "KXNBATOTAL": "total", "KXNBASPREAD": "spread",
          "KXNBATEAMTOTAL": "team_total"}      # team_total: YES = that team scores over floor_strike
MONTHS = {m: i for i, m in enumerate(("JAN", "FEB", "MAR", "APR", "MAY", "JUN",
                                      "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1)}
_EVENT = re.compile(r"^(KX[A-Z0-9]+)-(\d{2})([A-Z]{3})(\d{2})([A-Z]{4,8})$")
MAX_PAGES = 10


def parse_event(event_ticker):
    """'KXNBAGAME-26OCT16DENLAL' -> {series, date, splits: [(away_id, home_id), ...]} or None."""
    match = _EVENT.match(event_ticker or "")
    if not match or match.group(3) not in MONTHS:
        return None
    series, yy, mon, dd, pair = match.groups()
    try:
        day = date(2000 + int(yy), MONTHS[mon], int(dd)).isoformat()
    except ValueError:
        return None
    splits = []
    for cut in range(2, len(pair) - 1):
        away, home = teams.resolve("kalshi", pair[:cut]), teams.resolve("kalshi", pair[cut:])
        if teams.UNMATCHED not in (away, home) and away != home:
            splits.append((away, home))
    return {"series": series, "date": day, "splits": splits}


def _price(value, size):
    try:
        price, quantity = float(value), float(size) if size is not None else None
    except (TypeError, ValueError):
        return None
    if quantity is not None and quantity <= 0:
        return None
    return price if 0 <= price <= 1 else None


def _games_by_teams(games):
    index = {}
    for g in games:
        index.setdefault((g["away_id"], g["home_id"]), []).append(g)
    return index


def _game_date(game):
    return to_eastern(datetime.fromisoformat(game["scheduled_at"].replace("Z", "+00:00"))).date().isoformat()


def snapshot_row(market, games, observed_at):
    """One Kalshi market -> one price_snapshots row (always produced; match_status says how sure)."""
    ticker = market["ticker"]
    event = parse_event(market.get("event_ticker"))
    market_type = SERIES.get(event["series"]) if event else None
    suffix = ticker.rsplit("-", 1)[-1] if ticker.count("-") >= 2 else None
    status, game, selection, reason = "unmatched", None, None, None
    if event is None or market_type is None:
        reason = "unrecognised ticker"
    elif not event["splits"]:
        reason = "unknown team code"
    elif len(event["splits"]) > 1:
        status, reason = "ambiguous", "team codes split more than one way"
    else:
        away_id, home_id = event["splits"][0]
        candidates = [g for g in _games_by_teams(games).get((away_id, home_id), []) if _game_date(g) == event["date"]]
        if not candidates:
            reason = "no stored game with these teams on this date"
        elif len(candidates) > 1:
            status, reason = "ambiguous", "more than one stored game fits"
        else:
            game = candidates[0]
            if market_type == "total":
                selection = "over" if market.get("strike_type") == "greater" else None
            elif market_type == "team_total":
                team = teams.resolve("kalshi", re.sub(r"\d+$", "", suffix or ""))
                selection = (f"{team}|over" if team in (away_id, home_id) and market.get("strike_type") == "greater"
                             else None)
            else:
                code = re.sub(r"\d+$", "", suffix or "")
                selection = teams.resolve("kalshi", code)
                if selection not in (away_id, home_id):
                    selection = None
            if selection is None:
                game, reason = None, "YES side not understood"
            else:
                status = "matched"
    line = market.get("floor_strike") if market_type in ("total", "spread", "team_total") else None
    yes_bid = _price(market.get("yes_bid_dollars"), market.get("yes_bid_size_fp"))
    yes_ask = _price(market.get("yes_ask_dollars"), market.get("yes_ask_size_fp"))
    content = {
        "venue": "kalshi", "instrument": ticker, "league_id": "NBA",
        "game_id": game["game_id"] if game else None, "match_status": status,
        "market_type": market_type, "selection": selection, "player_id": None,
        "line": float(line) if isinstance(line, (int, float)) else None,
        "yes_bid": yes_bid, "yes_ask": yes_ask,
        # NO side mirrors YES: buying NO = selling YES. Null whenever the mirrored YES side is empty.
        "no_bid": round(1 - yes_ask, 4) if yes_ask is not None else None,
        "no_ask": round(1 - yes_bid, 4) if yes_bid is not None else None,
        "depth": {"yes_bid_size": market.get("yes_bid_size_fp"), "yes_ask_size": market.get("yes_ask_size_fp"),
                  "levels": "top_of_book"},
        "fees": None,
        "rules": {"primary": market.get("rules_primary"), "strike_type": market.get("strike_type"),
                  "yes_means": ("selection wins" if market_type == "moneyline" else
                                "total points > line" if market_type == "total" else
                                "selection wins by more than line" if market_type == "spread" else
                                "team points > line" if market_type == "team_total" else None),
                  "can_close_early": market.get("can_close_early")},
        "source_time": providers.timestamp(market["updated_time"]) if market.get("updated_time") else None,
        "raw": {"event_ticker": market.get("event_ticker"), "title": market.get("title"),
                "status": market.get("status"), "last_price": market.get("last_price_dollars"),
                "volume": market.get("volume_fp"), "open_interest": market.get("open_interest_fp"),
                "close_time": market.get("close_time"), "match_reason": reason,
                "event_date": event["date"] if event else None},
    }
    digest = hashlib.sha256(json.dumps([content, observed_at], sort_keys=True).encode()).hexdigest()
    return {"id": f"price:{digest[:32]}", **content, "observed_at": observed_at}


def fetch_open_markets(series, fetch):
    """All open markets in a series (cursor paging, bounded). Returns (markets, error or None)."""
    markets, cursor = [], None
    for _ in range(MAX_PAGES):
        query = {"series_ticker": series, "status": "open", "limit": 1000}
        if cursor:
            query["cursor"] = cursor
        response = fetch(BASE + urlencode(query))
        if response["status"] != "ok":
            return markets, f"{series} {response['status']} ({response['error_code']})"
        body = response["body"]
        if not isinstance(body, dict) or not isinstance(body.get("markets"), list):
            return markets, f"{series} schema invalid"
        markets.extend(m for m in body["markets"] if isinstance(m, dict) and isinstance(m.get("ticker"), str))
        cursor = body.get("cursor")
        if not cursor:
            return markets, None
    return markets, f"{series} more than {MAX_PAGES} pages; stopped"


def pull(store, run, day, games, fetch=providers.fetch_json, now=None):
    """Snapshot every open NBA game/total/spread market dated `day`. Returns stored rows."""
    clock = Clock(now)              # each series is stamped when ITS response arrived (AUDIT-3 F2)
    rows = []
    for series in SERIES:
        markets, error = fetch_open_markets(series, fetch)
        observed_at = clock().isoformat()
        if error:
            run.error(error)
        for market in markets:
            event = parse_event(market.get("event_ticker"))
            if event and event["date"] != day:
                continue
            if event is None:
                run.count("tickers_unrecognised", 1)
                continue
            rows.append(snapshot_row(market, games, observed_at))
    store_changed(store, run, rows)
    for status in ("matched", "unmatched", "ambiguous"):
        n = sum(r["match_status"] == status for r in rows)
        if n:
            run.count(f"prices_{status}", n)
    return rows
