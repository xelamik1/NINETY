"""Kalshi's own price history for finished NBA games (public /historical API, read-only) -> a local file (roadmap H1).

Why: the live scorecard needs weeks of games; Kalshi keeps every settled market with hourly candles, so a whole
season of closing prices is available for free. Any model version can then be judged against the market on
~1,200 games in minutes (`python -m ninety market-history`). This replaces the paid odds history idea (C9).

Per finished game we keep, from hourly candles (yes bid / ask at the candle close):
- moneyline: the HOME team's market (YES = home wins) at the last candle before tip ("close") and the last
  candle at least 8 hours before tip ("morning");
- game total: the MAIN_LINES most traded lines (by Kalshi's volume, so the choice does not depend on any model),
  closing quote each. The scorer grades the one closest to 50%, like the live scorecard.

Stored in runtime/history/ (not the brain: the free plan has no room, and this can always be fetched again).
Resumable: games already in the file are skipped. Paced under Kalshi's public rate limit.
"""
import gzip
import json
import time
from pathlib import Path
from urllib.parse import urlencode
from ... import providers
from ...eastern import to_eastern
from ...times import instant
from . import teams
from .kalshi import parse_event

API = "https://external-api.kalshi.com/trade-api/v2/historical"
PATH = Path("runtime/history/kalshi-nba.json.gz")
VERSION = 1
MAIN_LINES = 5
MORNING_HOURS = 8
MAX_PAGES = 60
PACE = 0.15                        # seconds between requests (~6/s; the public limit throttles bursts)


def load(path=PATH):
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {"version": VERSION, "games": {}}
    return data if data.get("version") == VERSION else {"version": VERSION, "games": {}}


def save(data, path=PATH):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"))
    tmp.replace(path)


class Fetcher:
    """GET with pacing and a few retries on rate limits / network blips. -> body or None."""
    def __init__(self, fetch=providers.fetch_json, pace=PACE, sleep=time.sleep):
        self.fetch, self.pace, self.sleep, self.requests = fetch, pace, sleep, 0

    def __call__(self, path, **query):
        url = f"{API}{path}?{urlencode(query)}"
        for attempt in range(5):
            self.sleep(self.pace)
            self.requests += 1
            response = self.fetch(url)
            if response["status"] == "ok":
                return response["body"]
            if response["status"] == "not_found":
                return None
            self.sleep(2.0 * (attempt + 1))
        return None


def markets(get, series):
    """Every historical market of a series (cursor paging, bounded)."""
    out, cursor = [], None
    for _ in range(MAX_PAGES):
        query = {"series_ticker": series, "limit": 1000}
        if cursor:
            query["cursor"] = cursor
        body = get("/markets", **query)
        if not isinstance(body, dict) or not isinstance(body.get("markets"), list):
            break
        out.extend(m for m in body["markets"] if isinstance(m, dict) and isinstance(m.get("ticker"), str))
        cursor = body.get("cursor")
        if not cursor or not body["markets"]:
            break
    return out


def quote_at(get, ticker, tip_ts, before_hours=0):
    """Yes bid/ask at the close of the last hourly candle ending at or before tip - before_hours. -> dict or None."""
    until = tip_ts - before_hours * 3600
    body = get(f"/markets/{ticker}/candlesticks", start_ts=until - 6 * 3600, end_ts=until, period_interval=60)
    best = None
    for c in (body or {}).get("candlesticks") or []:
        bid, ask = (c.get("yes_bid") or {}).get("close"), (c.get("yes_ask") or {}).get("close")
        if c.get("end_period_ts", until + 1) <= until and bid is not None and ask is not None:
            best = {"at": c["end_period_ts"], "bid": float(bid), "ask": float(ask)}
    return best


def _game_index(games):
    """(away_id, home_id, US Eastern date) -> game, for finished games."""
    out = {}
    for g in games:
        day = to_eastern(instant(g["scheduled_at"])).date().isoformat()
        out[(g["away_id"], g["home_id"], day)] = g
    return out


def _match(index, market):
    event = parse_event(market.get("event_ticker"))
    if not event:
        return None
    hits = [index[(a, h, event["date"])] for a, h in event["splits"] if (a, h, event["date"]) in index]
    return hits[0] if len(hits) == 1 else None


def update(games, path=PATH, get=None, limit=None, log=print):
    """Fetch prices for finished `games` not yet in the file. -> {"games_new", "requests", "total_games"}."""
    get = get or Fetcher()
    data = load(path)
    have = data["games"]
    index = _game_index([g for g in games if g["game_id"] not in have])
    if not index:
        return {"games_new": 0, "requests": getattr(get, "requests", 0), "total_games": len(have)}
    moneyline, totals = {}, {}
    for m in markets(get, "KXNBAGAME"):
        g = _match(index, m)
        suffix = m["ticker"].rsplit("-", 1)[-1]
        if g and teams.resolve("kalshi", suffix) == g["home_id"]:
            moneyline[g["game_id"]] = m["ticker"]          # YES = the home team wins
    for m in markets(get, "KXNBATOTAL"):
        g = _match(index, m)
        if g and isinstance(m.get("floor_strike"), (int, float)):
            volume = float(m.get("volume_fp") or m.get("volume") or 0)
            totals.setdefault(g["game_id"], []).append((volume, float(m["floor_strike"]), m["ticker"]))
    by_id = {g["game_id"]: g for g in index.values()}
    todo = sorted(set(moneyline) | set(totals), key=lambda gid: by_id[gid]["scheduled_at"])
    new = 0
    for gid in todo[:limit]:
        tip = int(instant(by_id[gid]["scheduled_at"]).timestamp())
        row = {"tip": tip}
        if gid in moneyline:
            row["moneyline"] = {"ticker": moneyline[gid], "close": quote_at(get, moneyline[gid], tip),
                                "morning": quote_at(get, moneyline[gid], tip, MORNING_HOURS)}
        lines = sorted(totals.get(gid, []), reverse=True)[:MAIN_LINES]
        if lines:
            row["total"] = [{"line": line, "ticker": t, "close": quote_at(get, t, tip)} for _, line, t in sorted(lines, key=lambda x: x[1])]
        have[gid] = row
        new += 1
        if new % 50 == 0:
            save(data, path)
            log(f"  {new} games fetched")
    save(data, path)
    return {"games_new": new, "requests": getattr(get, "requests", 0), "total_games": len(have)}
