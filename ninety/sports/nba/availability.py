"""NBA availability snapshots: ESPN injuries feed + starters from game summaries.

Rules kept here:
- Source is labelled `espn_unofficial`: ESPN's list is news-based, not the official
  NBA injury report (that's P1.5b).
- Every pull is a new timestamped snapshot. Nothing is overwritten, so later steps
  can ask "what did we know at the forecast cutoff?". C11d (storage): when a team's list is
  identical to its last stored one, only the team_snapshot marker is written, with
  raw.same_as = the time of the identical list; snapshot_rows() follows it. Same answer, ~80% fewer rows.
- A player who is NOT listed is unknown, not healthy. We never write "available"
  for unlisted players. Instead each team gets one `team_snapshot` row per pull
  ("we checked this team at time T and N players were listed"), so "checked and
  nothing listed" can be told apart from "never checked".
- ESPN's "Day-To-Day" is not an official NBA designation, so it is stored as
  `day_to_day`, not translated to "questionable". Unrecognised statuses -> `unknown`
  with ESPN's words kept in raw.
- If the team an entry is grouped under disagrees with the player's own team field,
  team_id is left empty and the row is flagged. No guessing.
- Starters are stored only when ESPN publishes them in the game summary (close to tip).
"""
from datetime import datetime, timezone
import hashlib
import json
import re
from ... import details, providers
from . import teams

INJURIES_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"
SOURCE = "espn_unofficial"
LINEUP_SOURCE = "espn_summary_lineup"
STATUS = {"out": "out", "out for season": "out", "doubtful": "doubtful", "questionable": "questionable",
          "probable": "probable", "day-to-day": "day_to_day"}
_PLAYER_LINK = re.compile(r"/id/(\d{1,12})(?:/|$)")


def _row_id(content, observed_at):
    digest = hashlib.sha256(json.dumps([content, observed_at], sort_keys=True).encode()).hexdigest()
    return f"avail:{digest[:32]}"


def _row(content, observed_at):
    return {"id": _row_id(content, observed_at), **content, "observed_at": observed_at}


def espn_player_id(athlete):
    """ESPN's injury feed has no athlete id field; the id is in the player-page links."""
    found = set()
    for link in athlete.get("links") or []:
        href = str((link or {}).get("href", "")) if isinstance(link, dict) else ""
        match = _PLAYER_LINK.search(href)
        if match and "/nba/player/" in href:
            found.add(match.group(1))
    return found.pop() if len(found) == 1 else None    # none or conflicting ids -> no guess


def _timestamp(value):
    try:
        return providers.timestamp(value) if value else None
    except ValueError:
        return None


def parse_injuries(body, observed_at, roster_teams=None):
    """Injuries JSON -> (players to make sure exist, availability rows, problems).
    roster_teams: {player_id: team_id} from our stored rosters; breaks a tie when ESPN's injury
    group and the athlete's own team disagree (e.g. a traded player). No roster info = team left empty."""
    if not isinstance(body, dict) or not isinstance(body.get("injuries"), list) or not body["injuries"]:
        raise ValueError("injuries schema missing")
    players, rows, problems = [], [], []
    for group in body["injuries"]:
        group_team = teams.resolve("espn_id", str(group.get("id")))
        if group_team == teams.UNMATCHED:
            problems.append(f"unmatched injury team group {group.get('id')}")
            continue
        entries = group.get("injuries") or []
        for entry in entries:
            athlete = entry.get("athlete") or {}
            espn_id = espn_player_id(athlete)
            if espn_id is None:
                problems.append(f"{teams.team(group_team).abbrev}: injury entry without player id skipped")
                continue
            own = (athlete.get("team") or {}).get("id")
            own_team = teams.resolve("espn_id", str(own)) if own is not None else group_team
            conflict = own_team != group_team
            team_id = None if conflict else group_team
            ours = (roster_teams or {}).get(f"espn:nba:player:{espn_id}")
            by_roster = conflict and ours in (own_team, group_team)
            if by_roster:
                team_id, conflict = ours, False            # our roster agrees with one side: use it
            if conflict:
                other = teams.team(own_team).abbrev if teams.team(own_team) else f"ESPN team {own}"
                problems.append(f"{athlete.get('displayName')}: listed under {teams.team(group_team).abbrev} "
                                f"but player team is {other}; team left empty")
            words = str(entry.get("status") or "").strip()
            player_id = f"espn:nba:player:{espn_id}"
            players.append({"player_id": player_id, "league_id": "NBA",
                            "name": str(athlete.get("displayName") or athlete.get("shortName") or espn_id),
                            "position": (athlete.get("position") or {}).get("abbreviation"),
                            "provider_ids": {"espn": espn_id}, "last_team_id": team_id, "last_seen_at": None})
            info = entry.get("details") or {}
            rows.append(_row({
                "league_id": "NBA", "game_id": None, "player_id": player_id, "team_id": team_id,
                "status": STATUS.get(words.lower(), "unknown"),
                "detail": entry.get("shortComment"),
                "source": SOURCE, "source_published_at": _timestamp(entry.get("date")),
                "raw": {"espn_status": words, "espn_entry_id": entry.get("id"),
                        "fantasy": (info.get("fantasyStatus") or {}).get("abbreviation"),
                        "body_part": info.get("type"), "injury": info.get("detail"), "side": info.get("side"),
                        "return_date": info.get("returnDate"), "team_conflict": conflict,
                        "listed_under": group_team, "team_from_roster": by_roster},
            }, observed_at))
        rows.append(_row({"league_id": "NBA", "game_id": None, "player_id": None, "team_id": group_team,
                          "status": "team_snapshot", "detail": f"{len(entries)} players listed",
                          "source": SOURCE, "source_published_at": _timestamp(body.get("timestamp")),
                          "raw": {"listed": len(entries)}}, observed_at))
    return players, rows, problems


def _ensure_players(store, players):
    """Injury feeds may name players we have never seen in a box score. Create them; never
    move an existing player's team from a news feed (box scores own that)."""
    unique = list({row["player_id"]: row for row in players}.values())
    known = store.get_many("players", [row["player_id"] for row in unique])
    new = [row for row in unique if row["player_id"] not in known]
    for i in range(0, len(new), 400):
        store.upsert("players", new[i:i + 400])


def parse_lineup(body, game, observed_at):
    """Pregame summary -> starter rows. [] when ESPN hasn't published starters yet.

    Pregame rows have no stats, so the strict box-score validator is not used here;
    the game identity check (same ESPN game, same home/away teams) still is.
    """
    if game["status"] != "scheduled":
        return [], []
    expected = {"event_id": game["game_id"], "league": "NBA",
                "home": {"id": "espn:nba:team:" + teams.code_for(game["home_id"], "espn_id")},
                "away": {"id": "espn:nba:team:" + teams.code_for(game["away_id"], "espn_id")},
                "season": None, "phase": game["phase"], "game_number": None, "scheduled_at": game["scheduled_at"]}
    if body["header"]["league"]["slug"] != "nba":
        raise ValueError("wrong league")
    details.check_identity(providers.espn_event(body["header"], "NBA"), expected)
    sides = {code: side for side, code in ((s, expected[s]["id"].rsplit(":", 1)[-1]) for s in ("home", "away"))}
    players, rows, seen = [], [], set()
    for team in (body.get("boxscore") or {}).get("players") or []:
        side = sides.get(str((team.get("team") or {}).get("id")))
        if side is None:
            raise ValueError("unknown lineup team")
        team_id = game[f"{side}_id"]
        for group in team.get("statistics") or []:
            for entry in group.get("athletes") or []:
                athlete = entry.get("athlete") or {}
                if entry.get("starter") is not True or not athlete.get("id"):
                    continue
                player_id = "espn:nba:player:" + providers.text(athlete["id"])
                if player_id in seen:
                    continue
                seen.add(player_id)
                players.append({"player_id": player_id, "league_id": "NBA",
                                "name": providers.text(athlete.get("displayName") or athlete["id"]),
                                "position": (athlete.get("position") or {}).get("abbreviation"),
                                "provider_ids": {"espn": str(athlete["id"])}, "last_team_id": team_id,
                                "last_seen_at": None})
                rows.append(_row({"league_id": "NBA", "game_id": game["game_id"], "player_id": player_id,
                                  "team_id": team_id, "status": "starting", "detail": None,
                                  "source": LINEUP_SOURCE, "source_published_at": None,
                                  "raw": {"side": side}}, observed_at))
    return players, rows


def _content_key(rows):
    return sorted((r["player_id"], r["status"], r["detail"], (r.get("raw") or {}).get("espn_status")) for r in rows)


def snapshot_rows(store, team_id, cutoff, source=None):
    """Newest injury snapshot for a team at or before `cutoff` -> (checked_at, content_at, player rows).
    checked_at = when we last checked; content_at = when that list was stored (earlier if unchanged since)."""
    where = {"team_id": team_id, "status": "team_snapshot", **({"source": source} if source else {})}
    markers = [m for m in store.select("availability", where, order_by="observed_at", descending=True, limit=30)
               if _instant(m["observed_at"]) <= cutoff]
    if not markers:
        return None, None, []
    marker = markers[0]
    content_at = (marker.get("raw") or {}).get("same_as") or marker["observed_at"]
    rows = [r for r in store.select("availability", {"team_id": team_id, "observed_at": content_at,
                                                     **({"source": source} if source else {})}, limit=300)
            if r["player_id"]]
    return marker["observed_at"], content_at, rows


def _instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def unchanged_only(store, rows, observed_at):
    """C11d: drop each team's player rows when they equal its last stored list; its marker then points back."""
    out, saved = [], 0
    markers = [r for r in rows if r["status"] == "team_snapshot" and r["player_id"] is None]
    by_team = {}
    for r in rows:
        if r["player_id"] and r["team_id"]:
            by_team.setdefault(r["team_id"], []).append(r)
    same = {}
    future = datetime.max.replace(tzinfo=timezone.utc)
    for m in markers:
        _, content_at, previous = snapshot_rows(store, m["team_id"], future, SOURCE)
        if content_at is not None and _content_key(previous) == _content_key(by_team.get(m["team_id"], [])):
            same[m["team_id"]] = content_at
    for r in rows:
        if r["player_id"] and r["team_id"] in same:
            saved += 1
            continue
        if r in markers and r["team_id"] in same:
            content = {k: v for k, v in r.items() if k not in ("id", "observed_at")}
            content["raw"] = {**(r.get("raw") or {}), "same_as": same[r["team_id"]]}
            r = _row(content, observed_at)
        out.append(r)
    return out, saved


def pull_injuries(store, run, fetch=providers.fetch_json, now=None):
    observed_at = (now or datetime.now(timezone.utc)).isoformat()
    response = fetch(INJURIES_URL)
    if response["status"] != "ok":
        run.error(f"injuries {response['status']} ({response['error_code']})")
        return []
    try:
        roster_teams = {p["player_id"]: p["last_team_id"]
                        for p in store.select_all("players", {"league_id": "NBA"}, order_by="player_id")}
        players, rows, problems = parse_injuries(response["body"], observed_at, roster_teams)
    except (ValueError, TypeError, AttributeError) as exc:
        run.error(f"injuries rejected: {exc}")
        return []
    _ensure_players(store, players)
    listed = [r for r in rows if r["player_id"]]
    stored, saved = unchanged_only(store, rows, observed_at)
    run.count("injury_rows_unchanged_skipped", saved)
    for i in range(0, len(stored), 400):
        store.insert("availability", stored[i:i + 400])
    run.count("injury_rows", len(listed))
    run.count("teams_checked", len(rows) - len(listed))
    for problem in problems:
        run.error(problem)
    return listed


def pull_lineups(store, run, games, fetch=providers.fetch_json, now=None):
    observed_at = (now or datetime.now(timezone.utc)).isoformat()
    for game in [g for g in games if g["status"] == "scheduled"]:
        response = fetch(details.detail_endpoint({"provider_event_id": game["game_id"].rsplit(":", 1)[-1],
                                                  "league": "NBA"})[1])
        if response["status"] != "ok":
            run.error(f"{game['game_id']}: summary {response['status']} ({response['error_code']})")
            continue
        try:
            players, rows = parse_lineup(response["body"], game, observed_at)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            run.error(f"{game['game_id']}: lineup rejected ({exc})")
            continue
        if not rows:
            run.count("lineups_not_published", 1)
            continue
        _ensure_players(store, players)
        store.insert("availability", rows)
        run.count("lineups", 1)
        run.count("starter_rows", len(rows))
