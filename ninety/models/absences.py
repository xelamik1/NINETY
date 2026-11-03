"""Missing players -> points a team is expected to lose (roadmap C4 v1).

A player's value = his average points in his last 10 played games minus what a replacement-level
player would score in the same minutes (REPLACEMENT_PPM per minute), never below zero.
Offense only in v1: defensive value has no box-score signal we trust yet.

Who is "absent":
- past games (training and history): a ROTATION player (15+ minutes in 3 of the team's previous 5 games
  this season) who is not on the sheet or did not play. Known from the box score, which matches the
  official inactive list published before tip; a late scratch is the small leak we accept here.
- the upcoming game: rotation players listed Out or Doubtful at the cutoff (never guessed).
Everything uses only games before the one being predicted. A team whose box score is missing gets
no entry (missing is not zero). The model decides how much to trust this (injury_weight, fitted).
"""
REPLACEMENT_PPM = 0.35        # league average is ~0.47 points per player-minute; bench fill-ins score less
RECENT = 10
ROTATION_LOOKBACK, ROTATION_MIN_GAMES, ROTATION_MIN_MINUTES = 5, 3, 15.0
OUT_STATUSES = ("out", "doubtful")


def _minutes(row):
    return (row.get("minutes_seconds") or 0) / 60


def _played(row):
    return not row.get("did_not_play") and _minutes(row) > 0


class Tracker:
    """Walks games in time order; keeps each team's recent sheets and each player's recent games."""

    def __init__(self):
        self.team_recent, self.team_season, self.player_recent = {}, {}, {}

    def rotation(self, team_id):
        recent = self.team_recent.get(team_id, [])[-ROTATION_LOOKBACK:]
        counts = {}
        for sheet in recent:
            for pid, minutes in sheet.items():
                if minutes >= ROTATION_MIN_MINUTES:
                    counts[pid] = counts.get(pid, 0) + 1
        return {pid for pid, n in counts.items() if n >= ROTATION_MIN_GAMES}

    def regular(self, player_id):
        """15+ minutes in 3 of his own last 5 played games (any team): used when a team has no
        sheets yet this season, with its current roster saying who is on it."""
        games = self.player_recent.get(player_id, [])[-ROTATION_LOOKBACK:]
        return sum(1 for m, _ in games if m >= ROTATION_MIN_MINUTES) >= ROTATION_MIN_GAMES

    def value(self, player_id):
        games = self.player_recent.get(player_id, [])[-RECENT:]
        if not games:
            return 0.0
        pts = sum(p for _, p in games) / len(games)
        minutes = sum(m for m, _ in games) / len(games)
        return max(0.0, pts - REPLACEMENT_PPM * minutes)

    def new_season(self, team_id, season):
        if self.team_season.get(team_id) != season:
            self.team_recent[team_id] = []          # last season's rotation says little about this one
            self.team_season[team_id] = season

    def learn(self, team_id, rows):
        sheet = {}
        for r in rows:
            if _played(r):
                sheet[r["player_id"]] = _minutes(r)
                pts = (r.get("stats") or {}).get("pts")
                if pts is not None:
                    self.player_recent.setdefault(r["player_id"], []).append((_minutes(r), pts))
        self.team_recent.setdefault(team_id, []).append(sheet)


def absences(history, by_game, upcoming=None):
    """history: finished games in time order; by_game: {game_id: [player_game_logs rows]}.
    upcoming: optional {"game": game, "out": {team_id: set(player_ids listed Out/Doubtful)},
              "roster": {team_id: set(player_ids on its current roster)}}. With a roster, a team with no
              sheets yet this season takes its regulars from the roster (players' own recent games).
    -> {(game_id, team_id): {"points_lost": float, "players": [player_id, ...]}}"""
    tracker, out = Tracker(), {}
    for g in history:
        rows = by_game.get(g["game_id"]) or []
        for team_id in (g["home_id"], g["away_id"]):
            tracker.new_season(team_id, g.get("season"))
            team_rows = [r for r in rows if r["team_id"] == team_id]
            if not team_rows:
                continue                            # no box score: unknown, not "nobody missing"
            on_sheet = {r["player_id"] for r in team_rows if _played(r)}
            missing = sorted(tracker.rotation(team_id) - on_sheet)
            out[(g["game_id"], team_id)] = {"points_lost": round(sum(tracker.value(p) for p in missing), 3),
                                            "players": missing}
            tracker.learn(team_id, team_rows)
    if upcoming:
        game = upcoming["game"]
        for team_id in (game["home_id"], game["away_id"]):
            tracker.new_season(team_id, game.get("season"))
            rotation = tracker.rotation(team_id)
            roster = set((upcoming.get("roster") or {}).get(team_id) or ())
            if roster:
                rotation = (rotation & roster) | ({p for p in roster if tracker.regular(p)} if len(
                    tracker.team_recent.get(team_id, [])) < ROTATION_MIN_GAMES else set())
            missing = sorted(rotation & set(upcoming["out"].get(team_id) or ()))
            out[(game["game_id"], team_id)] = {"points_lost": round(sum(tracker.value(p) for p in missing), 3),
                                               "players": missing}
    return out


TOP_PLAYERS = 8


def _top_value(tracker, players):
    values = sorted((tracker.value(p) for p in players), reverse=True)[:TOP_PLAYERS]
    return round(sum(values), 3)


LAST_SEASON_GAMES = 20


def season_changes(history, by_game, upcoming=None):
    """C4a: summer roster moves. At a team's FIRST game of a season: value of its top-8 players now minus
    the value of its top-8 players over its last LAST_SEASON_GAMES games of the previous season (not just the
    final week, when teams rest starters). Player values = points above replacement from their own last
    games, any team. "Now" = the players on that first game's sheet (known at tip) or, for the upcoming
    game of a team with no game yet this season, its current roster. Talent is roughly zero-sum, so each
    season's changes are centred on that season's league average.
    -> {(team_id, season): {"delta": points, "now": points, "before": points, "raw_delta": points}}"""
    tracker, raw, seen = Tracker(), {}, {}

    def boundary(team_id, season, now_players):
        if tracker.team_season.get(team_id) in (None, season):
            return
        before = _top_value(tracker, set(seen.get(team_id, [])[-LAST_SEASON_GAMES * 15:]))
        now = _top_value(tracker, now_players)
        raw[(team_id, season)] = {"now": now, "before": before, "raw_delta": round(now - before, 3)}

    for g in history:
        rows = by_game.get(g["game_id"]) or []
        sides = [(t, [r for r in rows if r["team_id"] == t]) for t in (g["home_id"], g["away_id"])]
        for team_id, team_rows in sides:            # both boundaries BEFORE this game's lines are learned
            if team_rows:
                boundary(team_id, g.get("season"), {r["player_id"] for r in team_rows if _played(r)})
        for team_id, team_rows in sides:
            if tracker.team_season.get(team_id) != g.get("season"):
                seen[team_id] = []                  # players of the new season only from here on
            tracker.new_season(team_id, g.get("season"))
            if team_rows:
                tracker.learn(team_id, team_rows)
                seen.setdefault(team_id, []).extend(r["player_id"] for r in team_rows if _played(r))
    if upcoming and upcoming.get("roster"):
        game = upcoming["game"]
        for team_id in (game["home_id"], game["away_id"]):
            roster = set(upcoming["roster"].get(team_id) or ())
            if roster:
                boundary(team_id, game.get("season"), roster)
    # centre each team's change on the teams whose season had ALREADY started (raw is filled in time order), never
    # on later openers: a later game must not move an earlier team's number (AUDIT-3 F18)
    so_far, out = {}, {}
    for (team_id, season), v in raw.items():
        seen = so_far.setdefault(season, [])
        seen.append(v["raw_delta"])
        out[(team_id, season)] = {**v, "delta": round(v["raw_delta"] - sum(seen) / len(seen), 3)}
    return out


def out_players(availability):
    """packet['availability'] -> {team_id: {player_ids listed Out or Doubtful}}."""
    return {team_id: {i["player_id"] for i in (info or {}).get("injuries", []) if i.get("status") in OUT_STATUSES
                      and i.get("player_id")}
            for team_id, info in (availability or {}).items()}
