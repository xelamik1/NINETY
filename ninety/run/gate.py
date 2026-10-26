"""Market gate (C15): no value picks in a market where the live scorecard shows the model BEHIND the market.

Why: a value pick is a bet that the model knows better than the price. Where the frozen live record says
it doesn't (2026-10-25: soccer 1X2 model 1.017 vs Kalshi close 0.962 log loss over 91 games), every
"edge" there is more likely model error than market error. The gate re-checks daily, so it opens again by
itself once the model catches up.

Rule: per sport + market, paired log loss (model minus closing market, same games) over the window;
behind = at least MIN_GAMES games and mean difference > 1 standard error. One soccer model serves every
competition, so soccer pools all of them. The file is written by the autopilot's daily catch-up and read
by value-view (no scorecard reads at view time). A missing or stale file blocks nothing (the other safety
rules still apply) and value-view says so.
"""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from ..models import metrics

MIN_GAMES = 30
MAX_AGE = timedelta(days=3)
SOCCER = ("EPL", "LALIGA", "LIGUE1", "BUNDESLIGA", "MLS", "UCL", "UEL", "UECL")
WINDOWS = {"NBA": 30, "SOCCER": 60}
# scorecard market -> forecast market_type it judges
MARKET_TYPES = {"NBA": {"moneyline": "moneyline", "total": "total", "props": "props"},
                "SOCCER": {"match_result": "1x2", "total": "total", "btts": "btts"}}


# markets with no scorecard of their own follow the market that judges the same ingredient
# (a spread is a bet on who is stronger, like the result; a team total is a share of the game total)
FOLLOWS = {"SOCCER": {"spread": "1x2"}, "NBA": {"spread": "moneyline", "team_total": "total",
                                                 "player_points": "props", "player_rebounds": "props",
                                                 "player_assists": "props", "player_threes": "props", "player_pra": "props"}}


def sport_of(league_id):
    return "NBA" if league_id == "NBA" else "SOCCER"


def compute(store, now=None):
    """-> {"computed_at", "markets": {"SPORT:market_type": {"n", "mean_difference", "se", "behind"}}}"""
    from . import scorecard
    now = now or datetime.now(timezone.utc)
    markets = {}
    for sport, leagues in (("NBA", ("NBA",)), ("SOCCER", SOCCER)):
        pooled = {}
        for league in leagues:
            for market, items in scorecard.graded(store, league, days=WINDOWS[sport], now=now).items():
                pooled.setdefault(market, []).extend(items)
        for market, market_type in MARKET_TYPES[sport].items():
            both = [s for s in pooled.get(market, []) if s["market"] is not None]
            diff = metrics.paired_difference([s["model"] for s in both], [s["market"] for s in both])
            if not diff.get("n"):
                continue
            behind = diff["n"] >= MIN_GAMES and diff["mean_difference"] > diff["se"]
            markets[f"{sport}:{market_type}"] = {"n": diff["n"], "mean_difference": diff["mean_difference"],
                                                 "se": diff["se"], "behind": behind, "days": WINDOWS[sport]}
    return {"computed_at": now.isoformat(), "markets": markets}


def path_for(settings):
    return Path(settings.local_db).parent / "market-gate.json"


def write(path, gate):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(gate, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def read(path, now=None):
    """-> gate dict, or None when missing, unreadable or older than MAX_AGE."""
    now = now or datetime.now(timezone.utc)
    try:
        gate = json.loads(Path(path).read_text(encoding="utf-8"))
        if now - datetime.fromisoformat(gate["computed_at"]) > MAX_AGE:
            return None
        return gate
    except (OSError, ValueError, KeyError, TypeError):
        return None


def behind_set(gate):
    """-> {(sport, market_type)} the model is currently behind the market on."""
    out = set()
    for key, m in ((gate or {}).get("markets") or {}).items():
        if m.get("behind"):
            sport, market_type = key.split(":", 1)
            out.add((sport, market_type))
    for sport, follows in FOLLOWS.items():
        out |= {(sport, derived) for derived, judge in follows.items() if (sport, judge) in out}
    return out


def describe(gate):
    if not gate:
        return "market gate: no recent check (autopilot catch-up writes it daily) - not applied"
    parts = []
    for key, m in sorted(gate["markets"].items()):
        state = "BEHIND market -> no picks" if m["behind"] else "ok"
        parts.append(f"{key} {m['mean_difference']:+.3f}±{m['se']:.3f} n={m['n']} {state}")
    if not parts:
        return "market gate: no live games graded against the market yet - not applied"
    return "market gate (model minus market log loss, live): " + "; ".join(parts)
