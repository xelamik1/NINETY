"""Kalshi NBA player-prop prices, read live for value-view (roadmap P1.7c). Never stored.

Kalshi lists ~5,500 prop markets on a full night (5 stats x ~25 players x several lines). Storing every
snapshot would cost ~6 MB a day on the free plan, so props are priced on demand instead.

    KXNBAPTS-26OCT21SACLAC-SACPACHIUWA9-15   "Precious Achiuwa: 15+ points"   YES = 15 or more (floor_strike 14.5)

The player comes from the title's name, matched ONLY against the team's current roster (players
last seen on that team): exactly one match, or the market is skipped. The team comes from the ticker
suffix and must be one of the two teams in the event.
"""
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
    """P(count > line) from a stored prop forecast, times p_play (a player who doesn't play = NO,
    the conservative reading until Kalshi's DNP rule is checked). None if the pmf is missing."""
    d = forecast.get("distribution") or {}
    if "probs" not in d:
        return None
    start, probs = d["start"], d["probs"]
    over = sum(p for i, p in enumerate(probs) if start + i > line)
    total = sum(probs) or 1.0
    p_play = (forecast.get("inputs") or {}).get("p_play")
    return (over / total) * (p_play if isinstance(p_play, (int, float)) else 1.0)
