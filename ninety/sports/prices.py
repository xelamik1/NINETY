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
        for r in store.select("price_snapshots", {"game_id": gid}, order_by="observed_at", descending=True, limit=1000):
            latest.setdefault((r["venue"], r["instrument"]), r)
    return latest


def store_changed(store, run, rows):
    """Insert only rows whose prices changed. Returns the rows actually stored."""
    previous = latest_by_instrument(store, {r.get("game_id") for r in rows})
    fresh = [r for r in rows if not (previous.get((r["venue"], r["instrument"])) is not None
                                     and _same(previous[(r["venue"], r["instrument"])], r))]
    for i in range(0, len(fresh), 400):
        store.insert("price_snapshots", fresh[i:i + 400])
    run.count("prices_unchanged", len(rows) - len(fresh))
    return fresh
