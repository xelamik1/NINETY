"""Value view: "most likely" is not the same as "good value".

For each published forecast we find the price you could actually have paid (the ask)
at a chosen time, subtract the venue's fee, and compare:

    edge = model probability - ask - fee per contract

A forecast is a value CANDIDATE only if the edge clears a threshold AND the market is
real (an ask exists, the book isn't empty, bid/ask gap not too wide). Everything else
gets plain-language pass reasons. Zero candidates is a normal, valid answer.

Prices are taken as of a moment (default: when the forecast was made), so the view is
honest about what was buyable then, not what the price became later.

Fees:
- Kalshi taker fee: 0.07 x P x (1 - P) per contract, rounded up to the cent
  (Kalshi's published general formula; ASSUMPTION to re-check per series).
- Polymarket US: fee not known here -> edge shown before fees and flagged.
"""
from datetime import datetime, timedelta, timezone
import math
from .gate import sport_of
from ..times import instant as _instant

KALSHI_RATE = 0.07
MAX_GAP = 0.10
MAX_QUOTE_AGE = timedelta(hours=2)   # AUDIT-3 F8: an older stored price is not a price you can trade now
IMPLAUSIBLE_EDGE = 0.15     # 2026-10-22: props showed +25-35% 'edges' on stars (model error, not value)
TRIVIAL = 0.95


def kalshi_fee(price, contracts=1):
    """Fee per contract in dollars for buying `contracts` at `price`."""
    raw = KALSHI_RATE * contracts * price * (1 - price)
    return math.ceil(round(raw * 100, 9)) / 100 / contracts


def game_prices(store, game_id, **where):
    """EVERY stored price row of one game (paged, oldest first). A single read stops at 1,000 rows and
    returned the OLDEST ones: busy games (opening night: 1,950 rows) silently lost their newest prices."""
    return store.select_all("price_snapshots", {"game_id": game_id, **where}, order_by="observed_at")


def latest_prices(store, game_id, as_of):
    """Newest snapshot per instrument observed at or before `as_of`."""
    rows = game_prices(store, game_id, match_status="matched")
    best = {}
    for r in rows:
        if _instant(r["observed_at"]) <= as_of:
            best[(r["venue"], r["instrument"])] = r
    return list(best.values())


def _whole(line):
    """A whole-number line: NO on "more than N" also wins at exactly N, but our "under N" excludes the push, so the
    two are different bets and never matched (AUDIT-3 F6). Lines like 224.5 have no push: NO == under."""
    return line is not None and float(line).is_integer()


def quote_for(forecast, prices, game):
    """-> list of {venue, ask, bid, snapshot} that buy exactly this forecast's outcome."""
    out = []
    market, selection, line = forecast["market_type"], forecast["selection"], forecast["line"]
    for p in prices:
        if p["market_type"] != market:
            continue
        yes = (p["yes_ask"], p["yes_bid"])
        no = (p["no_ask"], p["no_bid"])
        side = None
        if market == "moneyline":
            if p["selection"] == selection:
                side = yes
            elif p["venue"] == "polymarket_us" and selection in (game["home_id"], game["away_id"]):
                side = no                      # one market per game: the other team is the NO side
        elif market == "1x2":
            side = yes if p["selection"] == selection else None       # home / away / draw each have their own market
        elif market == "btts":
            side = yes if selection == "btts_yes" else no if selection == "btts_no" else None
        elif market in ("total", "corners_total") and p["line"] == line:
            side = yes if selection == "over" else no if selection == "under" and not _whole(line) else None
        elif market == "team_total" and p["line"] == line and "|" in selection                 and p["selection"] == selection.split("|")[0] + "|over":
            side = yes if selection.endswith("|over") else no if selection.endswith("|under") and not _whole(line) else None
        elif market == "spread" and p["selection"] == selection and p["line"] is not None \
                and line is not None and abs(-p["line"] - line) < 1e-9:
            side = yes                         # "team wins by more than X" == team at handicap -X
        if side is not None:
            out.append({"venue": p["venue"], "ask": side[0], "bid": side[1], "snapshot": p["id"],
                        "instrument": p["instrument"], "observed_at": p.get("observed_at")})
    return out


def assess(forecast, quotes, min_edge, behind=frozenset(), now=None):
    """-> dict with best quote, fee, edge, decision and reasons. now: when the price is judged (stale check).
    behind: {(sport, market_type)} where the live scorecard shows the model trailing the market (run/gate.py)."""
    reasons = []
    if (sport_of(forecast.get("league_id")), forecast["market_type"]) in behind:
        reasons.append("behind_market")       # C15: live record says the price knows more here: never a pick
    if any("starters" in m for m in forecast.get("missing") or []):
        reasons.append("starters_unconfirmed")
    if any("few matches known" in m for m in forecast.get("missing") or []):
        reasons.append("low_data")            # a club the model barely knows: never a value pick
    if (forecast.get("inputs") or {}).get("model_status") not in (None, "champion"):
        reasons.append("unproven_model")      # never trained + approved by Alex: numbers shown, never a pick
    if any("early season" in m for m in forecast.get("missing") or []):
        reasons.append("early_season")        # ratings / player rates still last season's: never a value pick
    usable = [q for q in quotes if q["ask"] is not None]
    if not quotes:
        return {"decision": "pass", "reasons": ["no_price"] + reasons}
    if not usable:
        return {"decision": "pass", "reasons": ["empty_book"] + reasons}
    scored = []
    for q in usable:
        fee = kalshi_fee(q["ask"]) if q["venue"] == "kalshi" else 0.0
        scored.append({**q, "fee": fee, "fee_known": q["venue"] == "kalshi",
                       "edge": forecast["probability"] - q["ask"] - fee})
    best = max(scored, key=lambda q: q["edge"])
    if best["bid"] is not None and best["ask"] - best["bid"] > MAX_GAP:
        reasons.append("wide_spread")
    if best["bid"] is None:
        reasons.append("one_sided_book")      # an ask with no bid is no real two-sided market (AUDIT-3 F8)
    if now is not None and best.get("observed_at") and now - _instant(best["observed_at"]) > MAX_QUOTE_AGE:
        reasons.append("stale_price")
    if best["edge"] < min_edge:
        reasons.append("edge_below_threshold")
    if not best["fee_known"]:
        reasons.append("fee_unknown")
    if best["edge"] > IMPLAUSIBLE_EDGE:
        reasons.append("implausible_edge")    # a liquid market is almost never this wrong: model error is likelier
    # AUDIT-3 F7: unconfirmed starters and an unknown fee were warnings only; they now block a pick too
    blocking = {"wide_spread", "edge_below_threshold", "low_data", "early_season", "unproven_model", "implausible_edge",
                "behind_market", "starters_unconfirmed", "fee_unknown", "one_sided_book", "stale_price"}
    decision = "value_candidate" if not (blocking & set(reasons)) else "pass"
    return {"decision": decision, "reasons": reasons, "best": best}


def latest_published(store, game_ids, as_of=None):
    """Newest published forecast per (game, market, selection, line), from the game's NEWEST forecast batch
    only: a line that the latest run no longer forecasts (other model, other Kalshi lines) must not show
    an older probability next to newer ones. Team markets of one run share an inputs_hash per model;
    props are per player (their own hash), so they keep newest-per-player."""
    latest = {}
    for game_id in game_ids:
        rows = [r for r in store.select_all("forecasts", {"game_id": game_id}, order_by="made_at")
                if (r["inputs"] or {}).get("role") == "published"
                and (as_of is None or _instant(r["made_at"]) <= as_of)]      # AUDIT-3 F4: never a later forecast
        newest = {}                                   # model kind (by version prefix) -> newest team-market batch
        for r in rows:
            if not r["market_type"].startswith("player_"):
                newest[r["model_version"].split("-v")[0]] = r["inputs_hash"]     # e.g. totals-nba, soccer-corners
        current = set(newest.values())
        for r in rows:
            if not r["market_type"].startswith("player_") and r["inputs_hash"] not in current:
                continue
            latest[(r["game_id"], r["market_type"], r.get("player_id"), r["selection"], r["line"])] = r
    return list(latest.values())


def main_lines(items):
    """'Most likely' per game: the moneyline favourite, and our side at the MAIN total line and the
    MAIN spread (the line our own model makes closest to 50/50). Sorted most likely first."""
    groups = {}
    for item in items:
        f = item["forecast"]
        if f["market_type"] not in ("moneyline", "1x2", "btts", "total", "spread"):
            continue                 # props / team totals: not in the 'most likely' list
        groups.setdefault((f["game_id"], f["market_type"]), []).append(item)
    out = []
    for (_, market), group in groups.items():
        if market in ("moneyline", "1x2", "btts"):
            pick = max(group, key=lambda i: i["forecast"]["probability"])
        else:
            by_line = {}
            for i in group:
                by_line.setdefault(i["forecast"]["line"], []).append(i)
            def balance(line):
                return min(abs(i["forecast"]["probability"] - 0.5) for i in by_line[line])
            main = min(by_line, key=lambda line: (balance(line), line))
            pick = max(by_line[main], key=lambda i: i["forecast"]["probability"])
        if pick["forecast"]["probability"] <= TRIVIAL:
            out.append(pick)
    out.sort(key=lambda i: -i["forecast"]["probability"])
    return out


def unproven_markets(items):
    """Market groups whose published model has no approved champion (default recipe) -> sorted names."""
    return sorted({"player props" if i["forecast"]["market_type"].startswith("player_") else i["forecast"]["market_type"]
                   for i in items if i["forecast"]["inputs"].get("model_status") != "champion"})


def early_season_games(store, games, as_of):
    """{game_id} where a team has fewer than EARLY_SEASON_GAMES finished games this season before `as_of`.
    Checked at view time too, so forecasts frozen before the flag existed are covered (C4a)."""
    from ..features.nba import EARLY_SEASON_GAMES
    from ..store.cache import cached_rows
    leagues = {g["league_id"] for g in games if g.get("league_id") == "NBA"}
    if not leagues:
        return set()
    latest = {}
    for row in cached_rows(store, "games", {"league_id": "NBA"}):
        latest[row["game_id"]] = row
    early = set()
    for g in games:
        for team_id in (g["home_id"], g["away_id"]):
            played = sum(1 for x in latest.values() if x["status"] == "final" and x.get("season") == g.get("season")
                         and team_id in (x["home_id"], x["away_id"]) and _instant(x["scheduled_at"]) < as_of)
            if played < EARLY_SEASON_GAMES:
                early.add(g["game_id"])
    return early


def prop_items(forecasts, prop_quotes):
    """Live Kalshi prop quotes (sports/nba/kalshi_props) x stored prop forecasts -> (forecast-like, quotes)
    pairs at the QUOTE's line: over = YES, under = NO. The probability comes from the stored pmf."""
    from ..sports.nba.kalshi_props import prob_over
    newest = {}
    for f in forecasts:
        if f["market_type"].startswith("player_"):
            newest[(f["game_id"], f["market_type"], f["player_id"])] = f      # made_at order: newest wins
    out = []
    for q in prop_quotes or []:
        f = newest.get((q["game_id"], q["market_type"], q["player_id"]))
        p = prob_over(f, q["line"]) if f else None
        if p is None:
            continue
        for selection, prob, ask, bid in (("over", p, q["yes_ask"], q["yes_bid"]), ("under", 1 - p, q["no_ask"], q["no_bid"])):
            item = {**f, "selection": selection, "line": q["line"], "probability": prob}
            out.append((item, [{"venue": "kalshi", "ask": ask, "bid": bid, "snapshot": None,
                                "instrument": q["instrument"]}]))
    return out


def value_view(store, games, as_of=None, min_edge=0.03, prop_quotes=None, behind=frozenset()):
    """-> (most_likely, candidates, passes). Each item: forecast + assessment.
    prop_quotes: live Kalshi prop prices (never stored); props are priced at each quoted line."""
    by_id = {g["game_id"]: g for g in games}
    most_likely, candidates, passes = [], [], []
    now = as_of or datetime.now(timezone.utc)
    early = early_season_games(store, games, now)
    # A started game's latest price is IN-PLAY (it knows the score); a pre-game forecast can't be compared to it.
    # (as_of=None prices each forecast at its own made_at, which is always pre-game, so nothing to block)
    started = set() if as_of is None else {
        g["game_id"] for g in games
        if g.get("status") not in (None, "scheduled", "delayed")
        or (g.get("scheduled_at") and _instant(g["scheduled_at"]) <= as_of)}
    published = latest_published(store, list(by_id), as_of)
    started_passes = [{"forecast": f, "decision": "pass", "reasons": ["game_started"]}
                      for f in published if f["game_id"] in started]
    published = [f for f in published if f["game_id"] not in started]
    price_cache = {}
    for f, quotes in prop_items(published, prop_quotes):
        if f["game_id"] in early:
            f = {**f, "missing": list(f.get("missing") or []) + ["early season (checked at view time)"]}
        result = assess(f, quotes, min_edge, behind)
        item = {"forecast": f, **result}
        (candidates if result["decision"] == "value_candidate" else passes).append(item)
    for f in published:
        if prop_quotes is not None and f["market_type"].startswith("player_"):
            continue                          # priced above at Kalshi's own lines
        game = by_id[f["game_id"]]
        moment = as_of or _instant(f["made_at"])
        if f["game_id"] in early and not any("early season" in m for m in f.get("missing") or []):
            f = {**f, "missing": list(f.get("missing") or []) + ["early season (checked at view time)"]}
        key = (f["game_id"], moment)
        if key not in price_cache:                     # one read per game (and moment), not per forecast
            price_cache[key] = latest_prices(store, f["game_id"], moment)
        result = assess(f, quote_for(f, price_cache[key], game), min_edge, behind, now=moment)
        item = {"forecast": f, **result}
        (candidates if result["decision"] == "value_candidate" else passes).append(item)
    most_likely = main_lines(candidates + passes)
    # Several lines of the same bet (e.g. under 224.5 / 226.5 / 228.5) are ONE idea: keep the best one,
    # the rest are listed as passes so nothing is hidden.
    best_per_bet = {}
    for item in sorted(candidates, key=lambda i: -i["best"]["edge"]):
        f = item["forecast"]
        key = (f["game_id"], f["market_type"], f.get("player_id"), f["selection"])
        if key in best_per_bet:
            passes.append({**item, "decision": "pass", "reasons": item["reasons"] + ["same_bet_other_line"]})
        else:
            best_per_bet[key] = item
    candidates = list(best_per_bet.values())
    return most_likely, candidates, passes + started_passes
