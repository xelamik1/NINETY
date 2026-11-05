"""Official NBA injury report (PDF) -> availability snapshots (roadmap A4 / P1.5b).

The league publishes the report as a PDF every 15 minutes on game days:
    https://ak-static.cms.nba.com/referee/injury/Injury-Report_YYYY-MM-DD_HH_MM(AM|PM).pdf
(times are US Eastern). We fetch the newest one that exists, read its table by column
position (the PDF has no spaces in its text layer, so plain text extraction glues words),
and store one availability row per listed player, source `nba_official_report`, stamped with
the report's own time.

Rules kept here:
- Official status words: Out, Doubtful, Questionable, Probable, Available. Anything else ->
  `unknown` with the words kept.
- A team marked "NOT YET SUBMITTED" is unknown, not healthy (stored as a team marker only).
- Players are matched to our ids by exact name ("Last, First" -> "First Last") on the listed
  team, then on name alone if exactly one player has it. Otherwise the row is kept with no
  player_id and flagged: never guessed.
- Official status beats ESPN's when both exist at the cutoff (features/nba.py).
"""
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import re
import unicodedata
from ...eastern import EDT, EST, to_eastern
from ...http_transport import fetch_public_bytes
from . import teams

SOURCE = "nba_official_report"
URL = "https://ak-static.cms.nba.com/referee/injury/Injury-Report_{stamp}.pdf"
STATUSES = {"out": "out", "doubtful": "doubtful", "questionable": "questionable", "probable": "probable",
            "available": "available"}
LOOKBACK_SLOTS = 8                     # try the newest 8 quarter-hours (2 hours)
# column left edges (points) read from the report header; boundaries are the midpoints
COLUMNS = (("date", 23), ("time", 120), ("matchup", 200), ("team", 264), ("player", 425), ("status", 586),
           ("reason", 666))
_TEAM_BY_NAME = {re.sub(r"\s+", "", t.name).lower(): t.team_id for t in teams.TEAMS}


def slot_urls(now, slots=LOOKBACK_SLOTS):
    """Newest-first report URLs for the quarter-hours up to `now` (Eastern)."""
    et = to_eastern(now)
    et = et.replace(minute=et.minute - et.minute % 15, second=0, microsecond=0)
    out = []
    for i in range(slots):
        t = et - timedelta(minutes=15 * i)
        out.append((t, URL.format(stamp=t.strftime("%Y-%m-%d_%I_%M%p"))))
    return out


def _col_of(x0):
    bounds = [(c, (l + n) / 2) for (c, l), (_, n) in zip(COLUMNS, COLUMNS[1:])]
    for col, right in bounds:
        if x0 < right:
            return col
    return "reason"


def parse_pdf(data):
    """PDF bytes -> (report time text, rows[{date, time, matchup, team, player, status, reason}])."""
    import pdfplumber
    rows, header_time = [], None
    # a team's rows can continue at the top of the next page, so this carries across pages
    context = {"date": None, "time": None, "matchup": None, "team": None}
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages:
            words = page.extract_words(x_tolerance=1.5, keep_blank_chars=False)
            lines = {}
            for w in words:
                lines.setdefault(round(w["top"] / 3), []).append(w)
            ordered = sorted(lines.items())
            page_rows, reasons = [], []
            for _, ws in ordered:
                text = " ".join(w["text"] for w in sorted(ws, key=lambda w: w["x0"]))
                if text.startswith("Injury Report:"):
                    header_time = header_time or text.replace("Injury Report:", "").strip()
                    continue
                if text.startswith("Game Date") or text.startswith("Page "):
                    continue
                cells = {}
                for w in sorted(ws, key=lambda w: w["x0"]):
                    cells.setdefault(_col_of(w["x0"]), []).append(w["text"])
                cells = {k: " ".join(v) for k, v in cells.items()}
                top = min(w["top"] for w in ws)
                for key in ("date", "time", "matchup", "team"):
                    if cells.get(key):
                        context[key] = cells[key]
                status = cells.get("status", "")
                if status.split(" ")[0].lower() in STATUSES and cells.get("player"):
                    page_rows.append({**context, "player": cells["player"], "status": status, "reason": [],
                                      "top": top, "reason_inline": cells.get("reason")})
                elif "NOT YET SUBMITTED" in text.upper():
                    page_rows.append({**context, "player": None, "status": "NOT YET SUBMITTED", "reason": [],
                                      "top": top, "reason_inline": None})
                elif cells.get("reason"):
                    reasons.append((top, cells["reason"]))
            for top, text in reasons:              # wrapped reason lines belong to the nearest player row
                if page_rows:
                    nearest = min(page_rows, key=lambda r: abs(r["top"] - top))
                    nearest["reason"].append((top, text))
            for r in page_rows:
                parts = sorted(r["reason"] + ([(r["top"], r["reason_inline"])] if r["reason_inline"] else []))
                r["reason"] = " ".join(p for _, p in parts) or None
                del r["top"], r["reason_inline"]
            rows.extend(page_rows)
    return header_time, rows


def report_time(text):
    """'03/10/26 05:00 PM' (Eastern) -> aware datetime."""
    naive = datetime.strptime(text.strip(), "%m/%d/%y %I:%M %p")
    for tz in (EDT, EST):
        candidate = naive.replace(tzinfo=tz)
        if to_eastern(candidate).tzinfo == tz:
            return candidate
    return naive.replace(tzinfo=EST)


def _norm(name):
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", text)


def first_last(name):
    """'Clayton Jr., Walter' -> 'Walter Clayton Jr.'; 'Udeh, Jr., Ernest' -> 'Ernest Udeh Jr.' (two commas)."""
    if "," not in name:
        return name.strip()
    parts = [p.strip() for p in name.split(",")]
    if len(parts) == 3:                              # Last, Suffix, First
        return f"{parts[2]} {parts[0]} {parts[1]}"
    last, first = parts[0], ", ".join(parts[1:])
    return f"{first} {last}"


def team_id_for(name):
    return _TEAM_BY_NAME.get(re.sub(r"\s+", "", name or "").lower(), teams.UNMATCHED)


def player_index(store):
    by_team, by_name = {}, {}
    for p in store.select_all("players", {"league_id": "NBA"}, order_by="player_id"):
        key = _norm(p["name"])
        by_name.setdefault(key, []).append(p["player_id"])
        if p.get("last_team_id"):
            by_team.setdefault((p["last_team_id"], key), []).append(p["player_id"])
    return by_team, by_name


def match_player(index, team_id, name):
    by_team, by_name = index
    key = _norm(first_last(name))
    hits = by_team.get((team_id, key)) or []
    if len(hits) == 1:
        return hits[0]
    hits = by_name.get(key) or []
    return hits[0] if len(hits) == 1 else None


def _row_id(content, observed_at):
    return "avail:" + hashlib.sha256(json.dumps([content, observed_at], sort_keys=True).encode()).hexdigest()[:32]


def to_rows(store, header_time, parsed, url, observed_at):
    published = report_time(header_time).isoformat() if header_time else None
    index = player_index(store)
    rows, problems, teams_seen = [], [], {}
    for r in parsed:
        team_id = team_id_for(r["team"])
        if team_id == teams.UNMATCHED:
            problems.append(f"official report: unknown team {r['team']!r}")
            continue
        teams_seen.setdefault(team_id, {"listed": 0, "submitted": True})
        if r["player"] is None:
            teams_seen[team_id]["submitted"] = False
            continue
        teams_seen[team_id]["listed"] += 1
        player_id = match_player(index, team_id, r["player"])
        if player_id is None:
            problems.append(f"official report: {r['player']} ({teams.team(team_id).abbrev}) not matched to a player id")
        words = r["status"].split(" ")[0]
        content = {"league_id": "NBA", "game_id": None, "player_id": player_id, "team_id": team_id,
                   "status": STATUSES.get(words.lower(), "unknown"), "detail": r["reason"], "source": SOURCE,
                   "source_published_at": published,
                   "raw": {"official_status": r["status"], "name_on_report": r["player"], "matchup": r["matchup"],
                           "game_date": r["date"], "game_time": r["time"], "report_url": url,
                           "matched": player_id is not None}}
        rows.append({"id": _row_id(content, observed_at), **content, "observed_at": observed_at})
    for team_id, info in teams_seen.items():
        content = {"league_id": "NBA", "game_id": None, "player_id": None, "team_id": team_id,
                   "status": "team_snapshot" if info["submitted"] else "not_yet_submitted",
                   "detail": f"{info['listed']} players listed" if info["submitted"] else "report not yet submitted",
                   "source": SOURCE, "source_published_at": published, "raw": {"report_url": url, **info}}
        rows.append({"id": _row_id(content, observed_at), **content, "observed_at": observed_at})
    return rows, problems


def pull(store, run, now=None, fetch=fetch_public_bytes):
    """Store the newest official report (if it's newer than the last one we stored)."""
    now = now or datetime.now(timezone.utc)
    for slot, url in slot_urls(now):
        response = fetch(url, timeout=15)
        if response["status"] != "ok":
            continue
        data = response["body"] or b""
        if not data.startswith(b"%PDF"):
            run.error(f"official report {url.rsplit('/', 1)[-1]}: not a PDF")
            continue
        already = store.select("availability", {"source": SOURCE, "status": "team_snapshot"},
                               order_by="source_published_at", descending=True, limit=1)
        try:
            header_time, parsed = parse_pdf(data)
        except Exception as exc:                       # noqa: BLE001 — a broken PDF must not stop the run
            run.error(f"official report unreadable ({type(exc).__name__})")
            return []
        if already and header_time and already[0]["source_published_at"] and \
                datetime.fromisoformat(already[0]["source_published_at"]) >= report_time(header_time):
            run.count("official_report_unchanged", 1)
            return []
        rows, problems = to_rows(store, header_time, parsed, url, now.isoformat())
        for i in range(0, len(rows), 400):
            store.insert("availability", rows[i:i + 400])
        run.count("official_rows", sum(1 for r in rows if r["player_id"] or r["raw"].get("name_on_report")))
        for p in problems[:20]:
            # a name or team we can't match is a data note, not a failed pull: retrying won't fix it, so it
            # must not make the autopilot job 'partial' and re-run it (row is kept unmatched, never guessed)
            run.note(p)
        return rows
    run.count("official_report_none", 1)
    return []
