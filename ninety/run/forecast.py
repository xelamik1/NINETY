"""run-slate: freeze pregame forecasts (the BEFORE slot) for every upcoming game.

Rules kept here:
- Only before tip-off. A started (or past) game is refused as `not_pregame`.
- Published numbers come from ONE score grid (the champion totals plug-in, or its default
  recipe), so moneyline, totals and spreads always agree. Elo's moneyline is frozen too,
  marked role = "shadow": graded later, never shown as the forecast. That is how any
  challenger model gets a fair live test.
- Lines: Kalshi's own total/spread lines when we've stored them for the game, else
  standard lines around the expectation.
- A forecast row is never changed. Re-running with the same inputs writes nothing;
  new inputs (an injury update, confirmed starters) add new rows with a new made_at.
- `inputs` records exactly what the model saw (compact: history size + fingerprint,
  availability, rest, model version), and `missing` lists what it didn't know.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from ..features.nba import game_packet
from ..models import plugins
from ..models.boxsums import league_log_rows
from ..models.joint import grid_from
from ..sports.nba import slate, teams
from ..store.cache import cached_rows
from ..times import Clock, instant as _instant

HORIZONS = ((timedelta(minutes=20), "pregame_t15"), (timedelta(minutes=75), "pregame_t60"),
            (timedelta(hours=4), "pregame_t180"))


def horizon_for(minutes_to_tip):
    for limit, name in HORIZONS:
        if minutes_to_tip <= limit:
            return name
    return "pregame_early"


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def ensure_registered(store, chosen, league_id="NBA"):
    """forecasts.model_version must point at a model_versions row; register default recipes once."""
    if store.get("model_versions", {"version_id": chosen["version_id"]}) is not None:
        return
    params = chosen["params"]
    store.insert("model_versions", {
        "version_id": chosen["version_id"], "league_id": league_id, "kind": chosen["plugin"].kind,
        "params": params.as_dict(), "training": {"note": "default recipe, not fitted (registered by run-slate)"},
        "metrics": {}, "status": "challenger"})


# C13: a SHADOW forecast = half the published model, half Kalshi's price at the same moment. Never shown
# or used for picks; graded in the scorecard so we learn how much weight the model deserves next to the market.
# C25: a second shadow leans on the market (20% model / 80% Kalshi) - the "start from the price" test.
BLEND_WEIGHT = 0.5
BLEND = {"version_id": "market-blend-nba-v1-w50", "status": "shadow", "weight": BLEND_WEIGHT}
BLEND20 = {"version_id": "market-blend-nba-v1-w20", "status": "shadow", "weight": 0.2}
BLENDS = (BLEND, BLEND20)


def market_blend(store, game, now, p_home, blend=BLEND):
    """-> (blended P(home wins), detail) from Kalshi mids at `now` (both sides, tight books), else None."""
    from . import value
    mids = {}
    for p in value.latest_prices(store, game["game_id"], now):
        if (p["venue"] == "kalshi" and p["market_type"] == "moneyline" and p["yes_bid"] is not None
                and p["yes_ask"] is not None and p["yes_ask"] - p["yes_bid"] <= 0.10):
            mids[p["selection"]] = (p["yes_bid"] + p["yes_ask"]) / 2
    if game["home_id"] not in mids or game["away_id"] not in mids or mids[game["home_id"]] + mids[game["away_id"]] <= 0:
        return None                                  # no usable two-sided book (both mids 0 can't be normalised)
    market = mids[game["home_id"]] / (mids[game["home_id"]] + mids[game["away_id"]])
    w = blend["weight"]
    if store.get("model_versions", {"version_id": blend["version_id"]}) is None:
        store.insert("model_versions", {"version_id": blend["version_id"], "league_id": game["league_id"],
                                        "kind": "market_blend", "params": {"weight_model": w},
                                        "training": {"note": f"fixed blend: {w:.0%} published model + {1 - w:.0%} Kalshi mid (C13/C25 shadow)"},
                                        "metrics": {}, "status": "challenger"})
    p = w * p_home + (1 - w) * market
    return p, {"model_p_home": round(p_home, 4), "market_p_home": round(market, 4), "weight_model": w}


TEAM_TOTAL_LINES = 5
MAIN_LINES = 7


def market_lines(store, game):
    """Kalshi lines stored for this game -> {"total": [...], "spread": [(team_id, line)], "team_total": [(team_id, line)]}."""
    from .value import game_prices
    rows = game_prices(store, game["game_id"], venue="kalshi", match_status="matched")
    totals = sorted({r["line"] for r in rows if r["market_type"] == "total" and r["line"] is not None})
    spreads = sorted({(r["selection"], r["line"]) for r in rows if r["market_type"] == "spread" and r["line"]})
    team_totals = sorted({(r["selection"].split("|")[0], r["line"]) for r in rows
                          if r["market_type"] == "team_total" and r["line"] is not None and "|" in r["selection"]})
    return {"total": totals, "spread": spreads, "team_total": team_totals}


def nearest_lines(lines, dist, game, keep=None):
    """Keep the `keep` total lines nearest the expected total and spread lines nearest the expected margin.
    Spread (team, X) = "team wins by more than X": home needs margin > X, away needs margin < -X."""
    keep = keep or MAIN_LINES
    distance = lambda tl: abs(tl[1] - dist.margin) if tl[0] == game["home_id"] else abs(tl[1] + dist.margin)
    return {**lines, "total": sorted(sorted(lines["total"], key=lambda l: (abs(l - dist.total), l))[:keep]),
            "spread": sorted(sorted(lines["spread"], key=lambda tl: (distance(tl), tl))[:keep])}


def standard_lines(dist):
    centre = round(dist.total)
    totals = [centre + d + 0.5 for d in (-10, -5, 0, 5, 10)]
    margin = round(dist.margin)
    spreads = [("home", -(margin + d) - 0.5) for d in (-4, 0, 4)]
    return totals, spreads


def context_of(packet):
    """C11b: the availability snapshot a forecast saw, stored ONCE per game per content (forecast_contexts).
    The id hashes only what matters (who is listed with which status, starters and their kind), not the
    snapshot clock, so a new injury pull with the same news doesn't create new forecast rows."""
    stable = {team: {"injuries": sorted((i["player_id"], i["status"]) for i in (info or {}).get("injuries", [])),
                     "starters": sorted((info or {}).get("starters") or []), "starters_kind": (info or {}).get("starters_kind"),
                     # "no report yet" and "report lists nobody" are different (missing is not zero)
                     "injury_report_seen": bool((info or {}).get("injury_snapshot_at")),
                     "official_report_seen": bool((info or {}).get("official_report_at"))}
              for team, info in sorted(packet["availability"].items())}
    return "ctx:" + _hash(stable)[:24], stable


def boxes_fingerprint(packet):
    """AUDIT-3 F3b: the totals model also reads team box scores; a corrected box is a different input.
    Hashed once per packet (it covers the whole league's boxes known by the cutoff)."""
    if "boxes_fingerprint" not in packet:
        boxes = packet.get("boxes") or {}
        packet["boxes_fingerprint"] = _hash(sorted((list(k), v) for k, v in boxes.items()))[:16]
    return packet["boxes_fingerprint"]


def compact_inputs(packet, chosen, role):
    history = packet["history"]
    context_id, stable = context_of(packet)
    return {"role": role, "model_version": chosen["version_id"], "model_status": chosen["status"],
            "cutoff": packet["cutoff"], "history_games": len(history),
            "history_last_game": history[-1]["game_id"] if history else None,
            "history_fingerprint": _hash([(g["game_id"], g["home_score"], g["away_score"]) for g in history])[:16],
            "boxes_fingerprint": boxes_fingerprint(packet),
            "context_id": context_id, "starters_seen": {t: v["starters"] for t, v in stable.items()},
            "rest_days": packet["rest_days"], "neutral_site": packet.get("neutral_site")}


def store_context(store, game, packet):
    """Insert the game's availability snapshot once (same content = same id = nothing new)."""
    context_id, _ = context_of(packet)
    if store.get("forecast_contexts", {"context_id": context_id}) is None:
        store.insert("forecast_contexts", {"context_id": context_id, "game_id": game["game_id"],
                                           "body": packet["availability"]})
    return context_id


def _row(game, packet, chosen, role, horizon, market_type, selection, line, probability, push, distribution,
         now, run_id):
    inputs = compact_inputs(packet, chosen, role)
    # The fingerprint covers WHAT the model saw, not WHEN: the clock alone must not create new rows.
    inputs_hash = _hash({k: v for k, v in inputs.items() if k != "cutoff"})
    # C11b: no horizon in the key: a re-run stores a new row only when WHAT the model saw changed
    key = [game["game_id"], market_type, selection, line, chosen["version_id"], inputs_hash]
    if role == "shadow_blend":
        key.append(distribution["market_p_home"])   # a blend also SAW the price: a moved price is a new forecast (AUDIT-3 F3)
    return {"forecast_id": "fc:" + _hash(key)[:32], "run_id": run_id, "game_id": game["game_id"],
            "league_id": game["league_id"], "horizon": horizon, "market_type": market_type, "selection": selection,
            "player_id": None, "line": line, "probability": round(min(max(probability, 0.0), 1.0), 6),
            "push_probability": round(push, 6) if push is not None else None, "distribution": distribution,
            "model_version": chosen["version_id"], "inputs": inputs, "inputs_hash": inputs_hash,
            "missing": packet["missing"], "decision": "research", "pass_reasons": [],
            "cutoff_at": packet["cutoff"], "made_at": now.isoformat(), "scheduled_at": game["scheduled_at"]}


def forecast_game(store, game, now, run_id, observations=None, log_rows=None, context=None, players=None):
    """-> list of forecast rows for one game (not yet stored). `context` (dict) receives the packet
    and model outputs so the reasoner can explain them."""
    packet = game_packet(store, game, now, observations=observations, log_rows=log_rows, players=players)
    horizon = horizon_for(_instant(game["scheduled_at"]) - now)
    dist, totals_choice = plugins.predict(store, "totals", packet)
    win, elo_choice = plugins.predict(store, "elo", packet)
    for chosen in (totals_choice, elo_choice):
        ensure_registered(store, chosen, game["league_id"])
    grid = grid_from(dist)
    summary = {"home_mean": round(dist.home_mean, 2), "away_mean": round(dist.away_mean, 2),
               "total_sd": dist.total_sd, "margin_sd": dist.margin_sd, "family": dist.family,
               "notes": list(dist.notes)}
    rows = []
    add = lambda *a: rows.append(_row(game, packet, *a, now, run_id))
    p_home = grid.p_home_win()
    if context is not None:
        context.update({"packet": packet, "win": win,
                        "dist": {"p_home": p_home, "total": dist.total, "margin": dist.margin,
                                 "total_sd": dist.total_sd, "margin_sd": dist.margin_sd}})
    add(totals_choice, "published", horizon, "moneyline", game["home_id"], None, p_home, None, summary)
    add(totals_choice, "published", horizon, "moneyline", game["away_id"], None, 1 - p_home, None, summary)
    add(elo_choice, "shadow", horizon, "moneyline", game["home_id"], None, win.home, None, None)
    add(elo_choice, "shadow", horizon, "moneyline", game["away_id"], None, win.away, None, None)
    for version in BLENDS:
        blend = market_blend(store, game, now, p_home, version)
        if blend is None:
            break                                   # no tight Kalshi book: no blend of any weight
        p_blend, detail = blend
        add(version, "shadow_blend", horizon, "moneyline", game["home_id"], None, p_blend, None, detail)
        add(version, "shadow_blend", horizon, "moneyline", game["away_id"], None, 1 - p_blend, None, detail)
    lines = market_lines(store, game)
    std_totals, std_spreads = standard_lines(dist)
    # only the Kalshi lines nearest our own centre (C11: Kalshi lists ~29 totals / ~27 spreads a game;
    # far lines are long shots where a normal grid's tails are least trustworthy anyway)
    lines = nearest_lines(lines, dist, game)
    for line in lines["total"] or std_totals:
        over, under, push = grid.total(line)
        add(totals_choice, "published", horizon, "total", "over", float(line), over, push, summary)
        add(totals_choice, "published", horizon, "total", "under", float(line), under, push, summary)
    # Kalshi spread "team wins by more than X" == that team at handicap -X
    spreads = [(team_id, -float(x)) for team_id, x in lines["spread"]] or \
              [(game["home_id"], float(h)) for _, h in std_spreads]
    for team_id, handicap in spreads:
        side = "home" if team_id == game["home_id"] else "away"
        cover, _, push = grid.spread(side, handicap)
        add(totals_choice, "published", horizon, "spread", team_id, handicap, cover, push, summary)
    # team totals: the 5 Kalshi lines nearest each team's expected points (Kalshi lists ~19 per team;
    # storing all would cost ~80 rows a game), else three lines around it
    means = {game["home_id"]: dist.home_mean, game["away_id"]: dist.away_mean}
    team_lines = []
    for team_id, mean in means.items():
        listed = sorted((l for t, l in lines.get("team_total", []) if t == team_id), key=lambda l: (abs(l - mean), l))
        team_lines += [(team_id, l) for l in sorted(listed[:TEAM_TOTAL_LINES])] or                       [(team_id, round(mean) + d + 0.5) for d in (-5, 0, 5)]
    for team_id, line in team_lines:
        side = "home" if team_id == game["home_id"] else "away"
        over, under, push = grid.team_total(side, line)
        add(totals_choice, "published", horizon, "team_total", f"{team_id}|over", float(line), over, push, summary)
        add(totals_choice, "published", horizon, "team_total", f"{team_id}|under", float(line), under, push, summary)
    rows.extend(prop_rows(store, game, packet, horizon, now, run_id))
    return rows


def compact_pmf(pmf, stat, floor=1e-6):
    """Store a count distribution small: skip the near-zero tails, 5 decimals.
    P(stat = start + i) = probs[i]; anything outside is below `floor`."""
    first = next((k for k, p in enumerate(pmf) if p >= floor), 0)
    last = max((k for k, p in enumerate(pmf) if p >= floor), default=first)
    return {"start": first, "probs": [round(p, 5) for p in pmf[first:last + 1]], "stat": stat,
            "conditional_on_playing": True}


PROP_MARKETS = {"pts": "player_points", "reb": "player_rebounds", "ast": "player_assists",
                "fg3m": "player_threes", "pra": "player_pra"}


def prop_rows(store, game, packet, horizon, now, run_id):
    """One row per player x stat: the full count distribution, probability = over at the main line.
    Any other line is read from the stored pmf (one row per line would overflow the free tier)."""
    from ..models.props import main_line
    chosen = plugins.resolve(store, "props_baseline", game["league_id"])
    ensure_registered(store, chosen, game["league_id"])
    uses_roles = bool(getattr(chosen["params"], "role_minutes", False))
    rows = []
    for team_id, players in packet["players"].items():
        for player_id in sorted(players):
            history = players[player_id]
            fingerprint = _hash([(r["game_id"], r["minutes"], r["stats"]) for r in history])[:16]
            for stat, market in PROP_MARKETS.items():
                dist, info = chosen["plugin"].predict(packet, chosen["params"], chosen["version_id"],
                                                      team_id=team_id, player_id=player_id, stat=stat)
                if dist is None:
                    continue
                line = main_line(dist)
                inputs = {"role": "published", "model_version": chosen["version_id"], "model_status": chosen["status"],
                          "cutoff": packet["cutoff"], "team_id": team_id, "player_id": player_id,
                          "history_fingerprint": fingerprint, **info}
                inputs_hash = _hash({k: v for k, v in inputs.items() if k != "cutoff"})
                # No horizon in the key: a prop is re-frozen only when ITS inputs change (status, new games),
                # not every time the clock passes a horizon. Keeps storage inside the free tier.
                key = [game["game_id"], market, player_id, line, chosen["version_id"], inputs_hash]
                rows.append({"forecast_id": "fc:" + _hash(key)[:32], "run_id": run_id, "game_id": game["game_id"],
                             "league_id": game["league_id"], "horizon": horizon, "market_type": market,
                             "selection": "over", "player_id": player_id, "line": line,
                             "probability": round(dist.prob_over(line), 6), "push_probability": 0.0,
                             "distribution": compact_pmf(dist.pmf, stat),
                             "model_version": chosen["version_id"], "inputs": inputs, "inputs_hash": inputs_hash,
                             # only what THIS model depends on (starters only for role-aware versions, C5c)
                             "missing": [m for m in packet["missing"] if "injury" in m
                                         or (uses_roles and "starters" in m)],
                             "decision": "research", "pass_reasons": [], "cutoff_at": packet["cutoff"],
                             "made_at": now.isoformat(), "scheduled_at": game["scheduled_at"]})
    return rows


def _same_numbers(rows):
    return {(r["market_type"], r["selection"], r.get("player_id"), r["line"]): round(r["probability"], 6) for r in rows}


def skip_repeats(store, game_id, fresh):
    """C11d storage: drop a new team-market batch whose numbers AND starters seen equal the newest stored batch of
    the same model (most re-freezes come from injury-list changes the model ignores). Starter changes are always
    kept, so settlement's late-info check stays right. Props keep their own per-player rule."""
    groups = {}
    for r in fresh:
        if not r["market_type"].startswith("player_"):
            groups.setdefault((r["model_version"], (r["inputs"] or {}).get("role")), []).append(r)
    if not groups:
        return fresh, 0
    drop = set()
    for (version, role), batch in groups.items():
        stored = store.select("forecasts", {"game_id": game_id, "model_version": version}, order_by="made_at",
                              descending=True, limit=300)
        same_model = [r for r in stored if (r["inputs"] or {}).get("role") == role]
        if not same_model:
            continue
        newest = same_model[0]["made_at"]
        previous = [r for r in same_model if r["made_at"] == newest]
        seen = lambda rows: (rows[0]["inputs"] or {}).get("starters_seen")
        if _same_numbers(previous) == _same_numbers(batch) and seen(previous) == seen(batch):
            drop.update(id(r) for r in batch)
    return [r for r in fresh if id(r) not in drop], len(drop)


def run_slate(store, run, day, now=None, fetch=None, settings=None, explain=True, ai_client=None):
    """Forecast every scheduled game on `day`. Returns (stored rows, refused games).
    explain: new main-line rows get a validated AI explanation (or the template) frozen with them."""
    now = now or datetime.now(timezone.utc)
    clock = Clock(now)
    games = slate.pull(store, run, day, now=now, standings=False, **({"fetch": fetch} if fetch else {}))
    observations = cached_rows(store, "games", {"league_id": "NBA"})
    log_rows = league_log_rows(store, "NBA")
    players = store.select_all("players", {"league_id": "NBA"}, order_by="player_id")
    all_rows, refused = [], []
    for game in games:
        if game["status"] != "scheduled" or now >= _instant(game["scheduled_at"]):
            refused.append(game)
            run.count("not_pregame", 1)
            continue
        context = {}
        try:
            rows = forecast_game(store, game, now, run.run_id, observations, log_rows, context, players)
        except ValueError as exc:
            run.error(f"{game['game_id']}: not forecast ({exc})")
            continue
        # Same forecast already frozen (same game, market, line, model, horizon, inputs): keep the
        # original row and its original made_at; never rewrite it.
        known = store.get_many("forecasts", [r["forecast_id"] for r in rows])
        fresh = [r for r in rows if r["forecast_id"] not in known]
        fresh, repeats = skip_repeats(store, game["game_id"], fresh)
        run.count("forecasts_repeat_skipped", repeats)
        if explain and fresh:
            from . import reason, value
            published = [{"forecast": r} for r in fresh if r["inputs"]["role"] == "published"
                         and r["market_type"] in ("moneyline", "total", "spread")]
            try:                # the explanation is optional: a broken prompt file must never stop the numbers (AUDIT-3 F27)
                for item in value.main_lines(published):
                    item["forecast"].update(reason.explain(store, run, settings, item["forecast"], game,
                                                           context["dist"], context["win"], context["packet"], now,
                                                           client=ai_client))
            except Exception as exc:                   # noqa: BLE001
                run.error(f"{game['game_id']}: explanation skipped ({type(exc).__name__}: {str(exc)[:120]})")
        if fresh:
            store_context(store, game, context["packet"])          # the availability those rows saw, once
        # made_at = when the numbers (and any explanation) were FINISHED; a game that tipped meanwhile gets
        # nothing (AUDIT-3 F1). cutoff_at stays the moment the inputs were taken.
        finished = clock()
        if fresh and finished >= _instant(game["scheduled_at"]):
            run.error(f"{game['game_id']}: finished after tip-off; not stored")
            run.count("not_pregame", 1)
            fresh = []
        for r in fresh:
            r["made_at"] = finished.isoformat()
        new = sum(store.insert("forecasts", fresh[i:i + 400]) for i in range(0, len(fresh), 400))
        run.count("forecasts_new", new)
        run.count("forecasts_unchanged", len(rows) - new)
        run.count("games_forecast", 1)
        all_rows.extend(rows)
    return all_rows, refused


def describe(rows, refused):
    if not rows and not refused:
        return "No games to forecast."
    lines = []
    by_game = {}
    for r in rows:
        by_game.setdefault(r["game_id"], []).append(r)
    for game_id, items in by_game.items():
        pub_ml = {r["selection"]: r for r in items if r["market_type"] == "moneyline" and r["inputs"]["role"] == "published"}
        shadow = {r["selection"]: r for r in items if r["market_type"] == "moneyline" and r["inputs"]["role"] == "shadow"}
        any_row = items[0]
        dist = any_row["distribution"] or {}
        home_id, away_id = [r["selection"] for r in items if r["market_type"] == "moneyline"][:2]  # home first
        total = dist.get("home_mean", 0) + dist.get("away_mean", 0)
        lines.append(f"  {teams.team(away_id).abbrev} @ {teams.team(home_id).abbrev} [{any_row['horizon']}]: "
                     f"{teams.team(home_id).abbrev} {pub_ml[home_id]['probability']:.1%} to win "
                     f"(Elo shadow {shadow[home_id]['probability']:.1%}); expected total {total:.1f}; "
                     f"{len(items)} rows; missing: {len(any_row['missing'])}")
    for g in refused:
        lines.append(f"  {teams.team(g['away_id']).abbrev} @ {teams.team(g['home_id']).abbrev}: not forecast "
                     f"(not_pregame: {g['status']})")
    return "\n".join(lines)
