"""Shared price-snapshot writer (C11 storage trim).

A snapshot is stored only when that instrument's prices (yes/no bid/ask), line or match changed
since its last stored snapshot. Nothing is lost: "the price at moment T" is still the newest
snapshot at or before T (run/value.latest_prices), and an unchanged price is the same answer.
"""
PRICE_FIELDS = ("yes_bid", "yes_ask", "no_bid", "no_ask", "line", "match_status", "game_id", "selection")


def _same(a, b):
    def norm(v):
        return round(float(v), 6) if isinstance(v, (int, float)) and not isinstance(v, bool) else v
    return all(norm(a.get(k)) == norm(b.get(k)) for k in PRICE_FIELDS)


def latest_by_instrument(store, game_ids):
    """{(venue, instrument): newest stored snapshot} for the given games (one read per game)."""
    latest = {}
    for gid in sorted(g for g in game_ids if g):
        # every row (paged, oldest first; newest wins): a capped read missed instruments on busy games, which
        # then looked new and were stored again unchanged
        for r in store.select_all("price_snapshots", {"game_id": gid}, order_by="observed_at"):
            latest[(r["venue"], r["instrument"])] = r
    return latest


LINE_MARKETS = ("total", "spread", "team_total", "corners_total")
KEEP_LINES = 9      # per game, market and side: the lines whose YES mid is nearest 50% (forecasts use the nearest 7)


def nearest_lines(rows):
    """C11c: Kalshi lists up to ~30 lines per line market; keep only the KEEP_LINES nearest a coin flip per
    (game, market, selection). Long shots far from the main line are never forecast or priced."""
    groups, keep = {}, []
    for r in rows:
        if r.get("market_type") in LINE_MARKETS and r.get("line") is not None and r.get("game_id"):
            groups.setdefault((r["game_id"], r["market_type"], r["selection"]), []).append(r)
        else:
            keep.append(r)
    def distance(r):
        bid, ask = r.get("yes_bid"), r.get("yes_ask")
        mid = (bid + ask) / 2 if bid is not None and ask is not None else (ask if ask is not None else bid)
        return (abs(mid - 0.5) if mid is not None else 1.0, r["line"])
    for group in groups.values():
        keep += sorted(group, key=distance)[:KEEP_LINES]
    return keep


def store_changed(store, run, rows):
    """Insert only rows whose prices changed (and only the main lines of line markets). Returns stored rows."""
    trimmed = nearest_lines(rows)
    run.count("prices_far_lines_skipped", len(rows) - len(trimmed))
    rows = trimmed
    previous = latest_by_instrument(store, {r.get("game_id") for r in rows})
    fresh = [r for r in rows if not (previous.get((r["venue"], r["instrument"])) is not None
                                     and _same(previous[(r["venue"], r["instrument"])], r))]
    for i in range(0, len(fresh), 400):
        store.insert("price_snapshots", fresh[i:i + 400])
    run.count("prices_unchanged", len(rows) - len(fresh))
    return fresh
