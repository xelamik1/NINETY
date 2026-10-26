"""Soccer XI strength (roadmap C16): how much of a club's usual starting strength actually starts.

A player's weight = his share of the club's minutes over the club's previous WINDOW matches with player
lines (90 minutes in every match = 1.0, never played = 0). The club's usual XI = its 11 heaviest players.
raw share = (sum of the weights of today's 11 starters) / (sum of the usual XI's weights).
Every club rotates (raw share averages ~0.84), so the model gets the share CENTRED on the club's own
usual level: xi_share = 1 + raw - (mean of the club's previous USUAL_OF raw shares; GLOBAL_USUAL until it
has MIN_USUAL of them). 1.0 = a normal XI for this club, 0.85 = far more rotated / missing than usual.
Without centring the experiment got worse (every rotating club looked weakened); with it, better.

Only information from BEFORE the match: weights come from earlier matches; today's starters come from
the match's own box score when replaying history, or from the published lineup (availability rows,
status "starting") for a live forecast. Missing ≠ zero: no published XI, fewer than 11 starters, or
fewer than MIN_PRIOR earlier matches -> no share (the model then makes no adjustment).
"""
from datetime import datetime
from ..store.cache import cached_rows

WINDOW = 10
MIN_PRIOR = 5
XI = 11
USUAL_OF = 20
MIN_USUAL = 3
GLOBAL_USUAL = 0.84          # measured mean raw share, 7,611 team-matches 2024-26


def _instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def team_logs(store, team_ids):
    """-> {team_id: {game_id: [log rows]}} from the local cache (append-only, synced incrementally)."""
    out = {}
    for team_id in sorted(set(team_ids)):
        by_game = out.setdefault(team_id, {})
        latest = {}
        for row in cached_rows(store, "player_game_logs", {"team_id": team_id}):
            latest[(row["game_id"], row["player_id"])] = row      # newest correction wins (rows are by observed_at)
        for (game_id, _), row in latest.items():
            by_game.setdefault(game_id, []).append(row)
    return out


def weights(prior):
    """prior: list of per-match log lists (newest last) -> {player_id: minutes share over those matches}."""
    total = {}
    for rows in prior:
        for r in rows:
            if r.get("minutes_seconds"):
                total[r["player_id"]] = total.get(r["player_id"], 0.0) + r["minutes_seconds"] / 5400.0
    return {p: m / len(prior) for p, m in total.items()}


def share(prior, starters):
    """-> xi_share or None. prior: earlier matches' logs (oldest first); starters: today's starting player ids."""
    prior = prior[-WINDOW:]
    starters = set(starters)
    if len(prior) < MIN_PRIOR or len(starters) != XI:
        return None
    w = weights(prior)
    usual = sum(sorted(w.values(), reverse=True)[:XI])
    if usual <= 0:
        return None
    return min(1.0, sum(w.get(p, 0.0) for p in starters) / usual)


def centred(raw, previous):
    """raw share + the club's earlier raw shares (oldest first) -> xi_share centred on its usual level."""
    recent = previous[-USUAL_OF:]
    usual = sum(recent) / len(recent) if len(recent) >= MIN_USUAL else GLOBAL_USUAL
    return 1.0 + raw - usual


def history_shares(games, logs):
    """games: finished matches; logs: team_logs(...) -> ({game_id: {team_id: xi_share}}, {team_id: [raw shares]})
    using each match's box-score starters; both only ever look at EARLIER matches."""
    ordered = sorted(games, key=lambda g: (_instant(g["scheduled_at"]), g["game_id"]))
    seen, raws, out = {}, {}, {}           # team -> earlier matches' logs / earlier raw shares
    for g in ordered:
        for team in (g["home_id"], g["away_id"]):
            rows = (logs.get(team) or {}).get(g["game_id"])
            if not rows:
                continue
            starters = [r["player_id"] for r in rows if r.get("starter")]
            raw = share(seen.get(team, []), starters)
            if raw is not None:
                out.setdefault(g["game_id"], {})[team] = centred(raw, raws.get(team, []))
                raws.setdefault(team, []).append(raw)
            seen.setdefault(team, []).append(rows)
    return out, raws


def live_share(logs_for_team, history, team_id, starters):
    """Centred share for a match not yet played. history: finished matches before the cutoff (any clubs)."""
    mine = [g for g in sorted(history, key=lambda g: (_instant(g["scheduled_at"]), g["game_id"]))
            if team_id in (g["home_id"], g["away_id"]) and g["game_id"] in logs_for_team]
    _, raws = history_shares(mine, {team_id: logs_for_team})
    raw = share([logs_for_team[g["game_id"]] for g in mine], starters)
    return None if raw is None else centred(raw, raws.get(team_id, []))


# ---- live use (forecasts) ----

def history_path(settings):
    from pathlib import Path
    return Path(settings.local_db).parent / "soccer-xi-history.json"


def write_history(path, shares, now):
    """Daily (autopilot catch-up): past matches' XI shares, so a forecast replay needn't read every club's lines."""
    import json
    import os
    from pathlib import Path
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"computed_at": now.isoformat(), "shares": shares}, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def read_history(path):
    """-> {game_id: {team_id: xi_share}}; {} when missing or unreadable (then history gets no adjustment)."""
    import json
    from pathlib import Path
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data["shares"] if isinstance(data.get("shares"), dict) else {}
    except (OSError, ValueError, KeyError, AttributeError):
        return {}


def xi_at(store, game_id, team_id, cutoff):
    """The newest published starting XI stored at or before the cutoff -> list of 11 player ids, or None."""
    rows = [r for r in store.select("availability", {"game_id": game_id, "team_id": team_id, "status": "starting"},
                                    order_by="observed_at", descending=True, limit=60)
            if _instant(r["observed_at"]) <= cutoff]
    if not rows:
        return None
    newest = rows[0]["observed_at"]
    xi = sorted({r["player_id"] for r in rows if r["observed_at"] == newest})
    return xi if len(xi) == XI else None


def packet_lineups(store, game, history, cutoff, history_shares):
    """-> (lineups for replay, {team_id: xi_share or None}, missing notes) for one match being forecast."""
    lineups = {gid: v for gid, v in history_shares.items()}
    detail, notes, live = {}, [], {}
    for side, team in (("home", game["home_id"]), ("away", game["away_id"])):
        starters = xi_at(store, game["game_id"], team, cutoff)
        if starters is None:
            detail[team] = None
            notes.append(f"{side}: starting XI not published yet - no lineup adjustment")
            continue
        value = live_share(team_logs(store, [team]).get(team, {}), history, team, starters)
        detail[team] = None if value is None else round(value, 4)
        if value is None:
            notes.append(f"{side}: XI published but too few earlier player lines to rate it")
        else:
            live[team] = value
    if live:
        lineups[game["game_id"]] = live
    if not history_shares:
        notes.append("past XI shares unavailable (autopilot catch-up writes them daily)")
    return lineups, detail, notes
