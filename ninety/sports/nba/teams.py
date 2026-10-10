"""The 30 NBA teams and how each data source spells them.

Every venue uses its own short codes (ESPN `GS`, Kalshi `GSW`, Polymarket US `gs`).
This table is the only place those spellings are translated. A code that is not in
the table resolves to UNMATCHED; we never guess from similar-looking letters.

All codes were checked against live data on 2026-10-10:
- ESPN: site.api.espn.com .../basketball/nba/teams (id + abbreviation)
- Kalshi: KXNBAGAME market tickers, last segment = YES team (e.g. ...-26OCT16DENLAL-LAL)
- Polymarket US: event slugs aec-nba-<away>-<home>-YYYY-MM-DD (lowercase)
"""
from dataclasses import dataclass

LEAGUE_ID = "NBA"
UNMATCHED = "unmatched"
VENUES = ("espn", "espn_id", "kalshi", "polymarket_us")


@dataclass(frozen=True)
class Team:
    abbrev: str          # our canonical code (NBA's official three letters)
    name: str
    espn_id: str
    espn: str
    kalshi: str
    polymarket_us: str

    @property
    def team_id(self):
        return f"nba:team:{self.abbrev}"


#    abbrev  name                          espn_id espn    kalshi polymarket_us
TEAMS = tuple(Team(*row) for row in (
    ("ATL", "Atlanta Hawks",               "1",  "ATL",  "ATL", "atl"),
    ("BOS", "Boston Celtics",              "2",  "BOS",  "BOS", "bos"),
    ("BKN", "Brooklyn Nets",               "17", "BKN",  "BKN", "bkn"),
    ("CHA", "Charlotte Hornets",           "30", "CHA",  "CHA", "cha"),
    ("CHI", "Chicago Bulls",               "4",  "CHI",  "CHI", "chi"),
    ("CLE", "Cleveland Cavaliers",         "5",  "CLE",  "CLE", "cle"),
    ("DAL", "Dallas Mavericks",            "6",  "DAL",  "DAL", "dal"),
    ("DEN", "Denver Nuggets",              "7",  "DEN",  "DEN", "den"),
    ("DET", "Detroit Pistons",             "8",  "DET",  "DET", "det"),
    ("GSW", "Golden State Warriors",       "9",  "GS",   "GSW", "gs"),
    ("HOU", "Houston Rockets",             "10", "HOU",  "HOU", "hou"),
    ("IND", "Indiana Pacers",              "11", "IND",  "IND", "ind"),
    ("LAC", "LA Clippers",                 "12", "LAC",  "LAC", "lac"),
    ("LAL", "Los Angeles Lakers",          "13", "LAL",  "LAL", "lal"),
    ("MEM", "Memphis Grizzlies",           "29", "MEM",  "MEM", "mem"),
    ("MIA", "Miami Heat",                  "14", "MIA",  "MIA", "mia"),
    ("MIL", "Milwaukee Bucks",             "15", "MIL",  "MIL", "mil"),
    ("MIN", "Minnesota Timberwolves",      "16", "MIN",  "MIN", "min"),
    ("NOP", "New Orleans Pelicans",        "3",  "NO",   "NOP", "no"),
    ("NYK", "New York Knicks",             "18", "NY",   "NYK", "ny"),
    ("OKC", "Oklahoma City Thunder",       "25", "OKC",  "OKC", "okc"),
    ("ORL", "Orlando Magic",               "19", "ORL",  "ORL", "orl"),
    ("PHI", "Philadelphia 76ers",          "20", "PHI",  "PHI", "phi"),
    ("PHX", "Phoenix Suns",                "21", "PHX",  "PHX", "pho"),
    ("POR", "Portland Trail Blazers",      "22", "POR",  "POR", "por"),
    ("SAC", "Sacramento Kings",            "23", "SAC",  "SAC", "sac"),
    ("SAS", "San Antonio Spurs",           "24", "SA",   "SAS", "sa"),
    ("TOR", "Toronto Raptors",             "28", "TOR",  "TOR", "tor"),
    ("UTA", "Utah Jazz",                   "26", "UTAH", "UTA", "uta"),
    ("WAS", "Washington Wizards",          "27", "WSH",  "WAS", "was"),
))


def _index(venue):
    table = {}
    for team in TEAMS:
        code = getattr(team, venue)
        if code in table:
            raise AssertionError(f"duplicate {venue} code {code}")
        table[code] = team.team_id
    return table


_LOOKUP = {venue: _index(venue) for venue in VENUES}
_BY_ID = {team.team_id: team for team in TEAMS}


def resolve(venue, code):
    """Venue code -> canonical team_id, or UNMATCHED. Case matters: venues are consistent."""
    if venue not in _LOOKUP:
        raise ValueError(f"unknown venue {venue!r}; expected one of {VENUES}")
    if not isinstance(code, str):
        return UNMATCHED
    return _LOOKUP[venue].get(code.strip(), UNMATCHED)


def team(team_id):
    """Canonical team_id -> Team (None if unknown)."""
    return _BY_ID.get(team_id)


def code_for(team_id, venue):
    """Canonical team_id -> that venue's code (None if unknown)."""
    found = team(team_id)
    return getattr(found, venue) if found and venue in VENUES else None


def store_rows():
    """Rows for the `teams` table."""
    return [{
        "team_id": t.team_id,
        "league_id": LEAGUE_ID,
        "name": t.name,
        "abbrev": t.abbrev,
        "provider_ids": {"espn": t.espn_id, "espn_abbrev": t.espn, "kalshi": t.kalshi,
                         "polymarket_us": t.polymarket_us},
        "active": True,
    } for t in TEAMS]
