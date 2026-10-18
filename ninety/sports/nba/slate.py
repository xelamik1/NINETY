"""NBA daily slate: ESPN scoreboard -> `games`, ESPN standings -> `team_records`.

Rules kept here:
- A team ESPN id that is not in the team table means the game is skipped and
  reported as unmatched (e.g. a preseason game against an overseas club). No guessing.
- Scores are kept only for live/final games. ESPN shows "0" for games that have
  not started; storing that would be a fake score (missing is not zero).
- Each pull is a timestamped observation. If nothing changed since the latest
  stored row, no new row is written, so repeated pulls don't bloat the brain.
- Conference rank comes from ESPN's playoff seed; seed 0 (before the season) or a
  missing seed is stored as null, never as rank 0.
"""
from datetime import date, datetime, timezone
import hashlib
import json
from ... import providers
from ...eastern import to_eastern
from . import teams

LEAGUE_ID = "NBA"
SCOREBOARD = "espn_scoreboard"
STANDINGS = "espn_standings"
GAME_FIELDS = ("game_id", "league_id", "season", "phase", "scheduled_at", "home_id", "away_id", "status",
               "home_score", "away_score", "period", "clock", "venue", "neutral_site", "game_number",
               "source", "source_published_at", "raw")
RECORD_FIELDS = ("team_id", "season", "wins", "losses", "ties", "home_wins", "home_losses", "away_wins",
                 "away_losses", "conference_rank", "league_rank", "extra", "source")
TIME_FIELDS = {"scheduled_at", "source_published_at"}
SCORED = {"live", "final"}


def espn_season_year(day):
    """ESPN names a season by the year it ends: games in Oct 2026 belong to 2027."""
    d = date.fromisoformat(day)
    return d.year + 1 if d.month >= 8 else d.year


def season_label(espn_year):
    return f"{espn_year - 1}-{espn_year % 100:02d}"


def scoreboard_url(day):
    return providers.endpoint(LEAGUE_ID, day)[1]


def standings_url(espn_year):
    return ("https://site.api.espn.com/apis/v2/sports/basketball/nba/standings?"
            f"season={int(espn_year)}&seasontype=2")


def _row_id(prefix, content, observed_at):
    digest = hashlib.sha256(json.dumps([content, observed_at], sort_keys=True).encode()).hexdigest()
    return f"{prefix}:{digest[:32]}"


def _same(old, new, fields):
    for field in fields:
        a, b = old.get(field), new.get(field)
        if field in TIME_FIELDS and a is not None and b is not None:
            a = datetime.fromisoformat(a.replace("Z", "+00:00"))
            b = datetime.fromisoformat(b.replace("Z", "+00:00"))
        if a != b:
            return False
    return True


def _espn_team_id(participant_id):
    return teams.resolve("espn_id", participant_id.rsplit(":", 1)[-1])


def game_rows(body, day, observed_at):
    """Scoreboard JSON -> (games rows, unmatched list, rejected list, provider status)."""
    normalized = providers.normalize(body, LEAGUE_ID, day)
    raw_by_id = {str(e.get("id")): e for e in body.get("events", []) if isinstance(e, dict)}
    rows, unmatched = [], []
    for event in normalized["events"]:
        home_id, away_id = _espn_team_id(event["home"]["id"]), _espn_team_id(event["away"]["id"])
        if teams.UNMATCHED in (home_id, away_id):
            unmatched.append({"game_id": event["event_id"],
                              "teams": [event["away"]["name"], event["home"]["name"]]})
            continue
        raw = raw_by_id.get(event["provider_event_id"], {})
        competition = (raw.get("competitions") or [{}])[0]
        status_type = (competition.get("status") or raw.get("status") or {}).get("type") or {}
        scored = event["status"] in SCORED
        neutral = competition.get("neutralSite")
        year = int(event["season"]) if event["season"] else espn_season_year(day)
        content = {
            "game_id": event["event_id"], "league_id": LEAGUE_ID, "season": season_label(year),
            "phase": event["phase"], "scheduled_at": event["scheduled_at"],
            "home_id": home_id, "away_id": away_id, "status": event["status"],
            "home_score": event["home"]["score"] if scored else None,
            "away_score": event["away"]["score"] if scored else None,
            "period": event["period"] if scored else None,
            "clock": event["clock"] if scored else None,
            "venue": event["venue"], "neutral_site": neutral if isinstance(neutral, bool) else None,
            "game_number": None, "source": SCOREBOARD, "source_published_at": None,
            "raw": {"espn_status": status_type.get("name"), "detail": status_type.get("shortDetail"),
                    "time_valid": competition.get("timeValid")},
        }
        rows.append({"id": _row_id("game", content, observed_at), **content, "observed_at": observed_at})
    return rows, unmatched, normalized["rejected"], normalized["status"]


def _win_loss(text):
    try:
        wins, losses = str(text).split("-")
        return int(wins), int(losses)
    except (ValueError, AttributeError):
        return None, None


def record_rows(body, espn_year, observed_at):
    """Regular-season standings JSON -> (team_records rows, unmatched list)."""
    if not isinstance(body, dict) or not isinstance(body.get("children"), list):
        raise ValueError("standings schema missing")
    if (body.get("season") or {}).get("year") != espn_year:
        raise ValueError("standings are for the wrong season")
    rows, unmatched = [], []
    for conference in body["children"]:
        standings = conference.get("standings") or {}
        if standings.get("seasonType") not in (None, 2):
            raise ValueError("standings are not regular season")
        for entry in standings.get("entries") or []:
            espn_id = str((entry.get("team") or {}).get("id"))
            team_id = teams.resolve("espn_id", espn_id)
            if team_id == teams.UNMATCHED:
                unmatched.append({"espn_id": espn_id})
                continue
            stats = {s.get("type"): s for s in entry.get("stats") or [] if isinstance(s, dict)}
            shown = lambda key: (stats.get(key) or {}).get("displayValue")
            wins, losses = _win_loss(shown("total"))
            home_w, home_l = _win_loss(shown("home"))
            away_w, away_l = _win_loss(shown("road"))
            seed = (stats.get("playoffseed") or {}).get("value")
            content = {
                "team_id": team_id, "season": season_label(espn_year), "wins": wins, "losses": losses,
                "ties": None, "home_wins": home_w, "home_losses": home_l,
                "away_wins": away_w, "away_losses": away_l,
                "conference_rank": int(seed) if isinstance(seed, (int, float)) and seed >= 1 else None,
                "league_rank": None,
                "extra": {"conference": conference.get("abbreviation"), "season_type": "regular",
                          "streak": shown("streak"), "last_ten": shown("lasttengames"),
                          "games_behind": shown("gamesbehind"), "vs_conference": shown("vsconf")},
                "source": STANDINGS,
            }
            rows.append({"id": _row_id("record", content, observed_at), **content, "observed_at": observed_at})
    return rows, unmatched


def _insert_changed(store, table, rows, key_fields, fields):
    """Append rows whose content changed since the latest stored observation (one batch write)."""
    fresh = []
    for row in rows:
        latest = store.latest(table, {k: row[k] for k in key_fields})
        if latest is None or not _same(latest, row, fields):
            fresh.append(row)
    new = store.insert(table, fresh) if fresh else 0
    return new, len(rows) - len(fresh)


def pull(store, run, day, fetch=providers.fetch_json, now=None, standings=True, load_teams=True):
    """Fetch scoreboard (+ standings) for one date and store what changed. Returns game rows.

    Backfills pass standings=False: today's standings say nothing about a past date.
    """
    observed_at = (now or datetime.now(timezone.utc)).isoformat()
    if load_teams:
        run.count("teams", store.upsert("teams", teams.store_rows()))
    games = []
    response = fetch(scoreboard_url(day))
    if response["status"] != "ok":
        run.error(f"scoreboard {response['status']} ({response['error_code']})")
    else:
        try:
            games, unmatched, rejected, status = game_rows(response["body"], day, observed_at)
        except ValueError as exc:
            run.error(f"scoreboard rejected: {exc}")
        else:
            new, same = _insert_changed(store, "games", games, ("game_id",), GAME_FIELDS)
            run.count("games_new", new)
            run.count("games_unchanged", same)
            if unmatched:
                run.count("games_unmatched", len(unmatched))
            for item in unmatched:
                run.error(f"unmatched team in {item['game_id']}: {' @ '.join(item['teams'])}")
            if rejected:
                run.error(f"{len(rejected)} scoreboard events failed validation")
    if not standings:
        return games
    espn_year = espn_season_year(day)
    response = fetch(standings_url(espn_year))
    if response["status"] != "ok":
        run.error(f"standings {response['status']} ({response['error_code']})")
    else:
        try:
            records, unmatched = record_rows(response["body"], espn_year, observed_at)
        except ValueError as exc:
            run.error(f"standings rejected: {exc}")
        else:
            new, same = _insert_changed(store, "team_records", records, ("team_id", "season"), RECORD_FIELDS)
            run.count("records_new", new)
            run.count("records_unchanged", same)
            if len(records) != len(teams.TEAMS):
                run.error(f"standings had {len(records)} of {len(teams.TEAMS)} teams")
            for item in unmatched:
                run.error(f"unmatched standings team espn id {item['espn_id']}")
    return games


def _team_label(store, team_id, season):
    abbrev = teams.team(team_id).abbrev
    record = store.latest("team_records", {"team_id": team_id, "season": season})
    if record is None or record["wins"] is None:
        return f"{abbrev} (record ?)"
    rank = record["conference_rank"]
    conference = (record.get("extra") or {}).get("conference") or ""
    return f"{abbrev} ({record['wins']}-{record['losses']}" + (f", {conference} #{rank})" if rank else ")")


def describe(store, day, games):
    """Plain-text slate for the terminal."""
    if not games:
        return f"NBA {day}: no games stored."
    phases = sorted({g["phase"] for g in games})
    lines = [f"NBA {day} ({', '.join(phases)}) - {len(games)} games. Records = latest regular-season standings (not as of this date)."]
    for g in sorted(games, key=lambda g: (g["scheduled_at"], g["game_id"])):
        local = to_eastern(datetime.fromisoformat(g["scheduled_at"].replace("Z", "+00:00")))
        when = local.strftime("%I:%M %p").lstrip("0") + " " + local.tzname()
        score = (f"  {g['away_score']}-{g['home_score']}" if g["home_score"] is not None
                 and g["away_score"] is not None else "")
        lines.append(f"  {when:>12}  {_team_label(store, g['away_id'], g['season']):<22} @ "
                     f"{_team_label(store, g['home_id'], g['season']):<22} {g['status']}{score}")
    return "\n".join(lines)
