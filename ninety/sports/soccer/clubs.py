"""Soccer clubs and how Kalshi spells them, per competition (roadmap P10.2).

One team_id per club across competitions: soc:team:<ESPN id> (ESPN uses one global id per
club, so Manchester City is 382 in the Premier League AND the Champions League).
home_league = the domestic league among ours; clubs only seen in the Champions League get UCL.

Kalshi codes are PER COMPETITION (Kalshi UCL "MUN" = Manchester United, while ESPN's Bundesliga
abbreviation "MUN" = Bayern Munich) and a code can even be reused for two clubs (UCL "CEL" =
Celtic and NK Celje). So resolve() needs the competition, and AMBIGUOUS codes never resolve.
Built 2026-10-18 from live ESPN /teams lists and Kalshi *GAME markets: drafted by exact name
matching, every match then checked by hand (one draft error fixed: MLS NYRB is Red Bull New
York, not New York City FC). Anything not listed resolves to UNMATCHED.
"""
UNMATCHED = "unmatched"
COMPETITIONS = ("EPL", "LALIGA", "LIGUE1", "BUNDESLIGA", "MLS", "UCL", "UEL", "UECL")
ESPN_CODES = {"EPL": "eng.1", "LALIGA": "esp.1", "LIGUE1": "fra.1", "BUNDESLIGA": "ger.1", "MLS": "usa.1",
              "UCL": "uefa.champions", "UEL": "uefa.europa", "UECL": "uefa.europa.conf",
              # history only (no prices, no forecasts): give Champions League clubs from other countries a rating
              "SERIEA": "ita.1", "PRIMEIRA": "por.1", "EREDIVISIE": "ned.1", "BELPRO": "bel.1", "SUPERLIG": "tur.1",
              "AUTBL": "aut.1", "SCOPREM": "sco.1", "GRESL": "gre.1", "ELITESERIEN": "nor.1"}
DATA_ONLY = ("SERIEA", "PRIMEIRA", "EREDIVISIE", "BELPRO", "SUPERLIG", "AUTBL", "SCOPREM", "GRESL", "ELITESERIEN")
CALENDAR_YEAR = ("MLS", "ELITESERIEN")
KALSHI_SERIES = {"EPL": "KXEPLGAME", "LALIGA": "KXLALIGAGAME", "LIGUE1": "KXLIGUE1GAME",
                 "BUNDESLIGA": "KXBUNDESLIGAGAME", "MLS": "KXMLSGAME", "UCL": "KXUCLGAME",
                 "UEL": "KXUELGAME", "UECL": "KXUECLGAME"}

# espn_id: (name, ESPN abbreviation, home league)
CLUBS = {
    "349": ("AFC Bournemouth", "BOU", "EPL"),
    "359": ("Arsenal", "ARS", "EPL"),
    "362": ("Aston Villa", "AVL", "EPL"),
    "337": ("Brentford", "BRE", "EPL"),
    "331": ("Brighton & Hove Albion", "BHA", "EPL"),
    "363": ("Chelsea", "CHE", "EPL"),
    "388": ("Coventry City", "COV", "EPL"),
    "384": ("Crystal Palace", "CRY", "EPL"),
    "368": ("Everton", "EVE", "EPL"),
    "370": ("Fulham", "FUL", "EPL"),
    "306": ("Hull City", "HUL", "EPL"),
    "373": ("Ipswich Town", "IPS", "EPL"),
    "357": ("Leeds United", "LEE", "EPL"),
    "364": ("Liverpool", "LIV", "EPL"),
    "382": ("Manchester City", "MNC", "EPL"),
    "360": ("Manchester United", "MAN", "EPL"),
    "361": ("Newcastle United", "NEW", "EPL"),
    "393": ("Nottingham Forest", "NFO", "EPL"),
    "366": ("Sunderland", "SUN", "EPL"),
    "367": ("Tottenham Hotspur", "TOT", "EPL"),
    "96": ("Alavés", "ALA", "LALIGA"),
    "93": ("Athletic Club", "ATH", "LALIGA"),
    "1068": ("Atlético Madrid", "ATM", "LALIGA"),
    "83": ("Barcelona", "BAR", "LALIGA"),
    "85": ("Celta Vigo", "CEL", "LALIGA"),
    "90": ("Deportivo", "DEP", "LALIGA"),
    "3751": ("Elche", "ELC", "LALIGA"),
    "88": ("Espanyol", "ESP", "LALIGA"),
    "2922": ("Getafe", "GET", "LALIGA"),
    "1538": ("Levante", "LEV", "LALIGA"),
    "99": ("Málaga", "MCF", "LALIGA"),
    "97": ("Osasuna", "OSA", "LALIGA"),
    "87": ("Racing Santander", "RAC", "LALIGA"),
    "101": ("Rayo Vallecano", "RAY", "LALIGA"),
    "244": ("Real Betis", "BET", "LALIGA"),
    "86": ("Real Madrid", "RMA", "LALIGA"),
    "89": ("Real Sociedad", "RSO", "LALIGA"),
    "243": ("Sevilla", "SEV", "LALIGA"),
    "94": ("Valencia", "VAL", "LALIGA"),
    "102": ("Villarreal", "VIL", "LALIGA"),
    "172": ("AJ Auxerre", "AUX", "LIGUE1"),
    "174": ("AS Monaco", "MON", "LIGUE1"),
    "7868": ("Angers", "ANG", "LIGUE1"),
    "6997": ("Brest", "BRE", "LIGUE1"),
    "3236": ("Le Havre AC", "HAC", "LIGUE1"),
    "2697": ("Le Mans", "MNS", "LIGUE1"),
    "175": ("Lens", "RCL", "LIGUE1"),
    "166": ("Lille", "LILL", "LIGUE1"),
    "273": ("Lorient", "LOR", "LIGUE1"),
    "167": ("Lyon", "LYON", "LIGUE1"),
    "176": ("Marseille", "OLM", "LIGUE1"),
    "2502": ("Nice", "NICE", "LIGUE1"),
    "6851": ("Paris FC", "PAR", "LIGUE1"),
    "160": ("Paris Saint-Germain", "PSG", "LIGUE1"),
    "169": ("Stade Rennais", "REN", "LIGUE1"),
    "180": ("Strasbourg", "STR", "LIGUE1"),
    "179": ("Toulouse", "TOU", "LIGUE1"),
    "170": ("Troyes", "TRY", "LIGUE1"),
    "598": ("1. FC Union Berlin", "FCU", "BUNDESLIGA"),
    "131": ("Bayer Leverkusen", "B04", "BUNDESLIGA"),
    "132": ("Bayern Munich", "MUN", "BUNDESLIGA"),
    "124": ("Borussia Dortmund", "DOR", "BUNDESLIGA"),
    "268": ("Borussia Mönchengladbach", "BMG", "BUNDESLIGA"),
    "125": ("Eintracht Frankfurt", "SGE", "BUNDESLIGA"),
    "3841": ("FC Augsburg", "FCA", "BUNDESLIGA"),
    "122": ("FC Cologne", "KOE", "BUNDESLIGA"),
    "127": ("Hamburg SV", "HSV", "BUNDESLIGA"),
    "2950": ("Mainz", "M05", "BUNDESLIGA"),
    "11420": ("RB Leipzig", "RBL", "BUNDESLIGA"),
    "126": ("SC Freiburg", "SCF", "BUNDESLIGA"),
    "3307": ("SC Paderborn 07", "SCP", "BUNDESLIGA"),
    "10388": ("SV Elversberg", "ELV", "BUNDESLIGA"),
    "133": ("Schalke 04", "S04", "BUNDESLIGA"),
    "7911": ("TSG Hoffenheim", "TSG", "BUNDESLIGA"),
    "134": ("VfB Stuttgart", "VFB", "BUNDESLIGA"),
    "137": ("Werder Bremen", "SVW", "BUNDESLIGA"),
    "18418": ("Atlanta United FC", "ATL", "MLS"),
    "20906": ("Austin FC", "ATX", "MLS"),
    "9720": ("CF Montréal", "MTL", "MLS"),
    "21300": ("Charlotte FC", "CLT", "MLS"),
    "182": ("Chicago Fire FC", "CHI", "MLS"),
    "184": ("Colorado Rapids", "COL", "MLS"),
    "183": ("Columbus Crew", "CLB", "MLS"),
    "193": ("D.C. United", "DC", "MLS"),
    "18267": ("FC Cincinnati", "CIN", "MLS"),
    "185": ("FC Dallas", "DAL", "MLS"),
    "6077": ("Houston Dynamo FC", "HOU", "MLS"),
    "20232": ("Inter Miami CF", "MIA", "MLS"),
    "187": ("LA Galaxy", "LA", "MLS"),
    "18966": ("LAFC", "LAFC", "MLS"),
    "17362": ("Minnesota United FC", "MIN", "MLS"),
    "18986": ("Nashville SC", "NSH", "MLS"),
    "189": ("New England Revolution", "NE", "MLS"),
    "17606": ("New York City FC", "NYC", "MLS"),
    "12011": ("Orlando City SC", "ORL", "MLS"),
    "10739": ("Philadelphia Union", "PHI", "MLS"),
    "9723": ("Portland Timbers", "POR", "MLS"),
    "4771": ("Real Salt Lake", "RSL", "MLS"),
    "190": ("Red Bull New York", "RBNY", "MLS"),
    "22529": ("San Diego FC", "SD", "MLS"),
    "191": ("San Jose Earthquakes", "SJ", "MLS"),
    "9726": ("Seattle Sounders FC", "SEA", "MLS"),
    "186": ("Sporting Kansas City", "SKC", "MLS"),
    "21812": ("St. Louis CITY SC", "STL", "MLS"),
    "7318": ("Toronto FC", "TOR", "MLS"),
    "9727": ("Vancouver Whitecaps", "VAN", "MLS"),
    "887": ("AEK Athens", "AEK", "UCL"),
    "104": ("AS Roma", "ROMA", "UCL"),
    "2980": ("Bodo/Glimt", "BODO", "UCL"),
    "570": ("Club Brugge", "BRU", "UCL"),
    "2572": ("Como", "COMO", "UCL"),
    "437": ("FC Porto", "FCP", "UCL"),
    "436": ("Fenerbahce", "FEN", "UCL"),
    "142": ("Feyenoord Rotterdam", "FEY", "UCL"),
    "432": ("Galatasaray", "GAL", "UCL"),
    "110": ("Internazionale", "INT", "UCL"),
    "4411": ("LASK Linz", "LAS", "UCL"),
    "114": ("Napoli", "NAP", "UCL"),
    "148": ("PSV Eindhoven", "PSV", "UCL"),
    "21922": ("Sabah FK", "SAB", "UCL"),
    "493": ("Shakhtar Donetsk", "SHK", "UCL"),
    "494": ("Slavia Prague", "SLP", "UCL"),
    "521": ("Slovan Bratislava", "SLB", "UCL"),
    "2250": ("Sporting CP", "SCP", "UCL"),
    "510": ("Viking FK", "VFK", "UCL"),
    # Europa League / Conference League clubs not in our leagues (P10.13, 2026-10-22: ESPN fixtures + Kalshi names, checked)
    "103": ("AC Milan", "MIL", "UEL"),
    "140": ("AZ Alkmaar", "AZ", "UEL"),
    "441": ("Anderlecht", "AND", "UEL"),
    "20024": ("Ararat-Armenia", "ARA", "UEL"),
    "1929": ("Benfica", "SLB", "UEL"),
    "1895": ("Besiktas", "BES", "UEL"),
    "256": ("Celtic", "CEL", "UEL"),
    "597": ("Dinamo Zagreb", "DZG", "UEL"),
    "622": ("Ferencvaros", "FER", "UEL"),
    "13083": ("Hapoel Be'er", "HBE", "UEL"),
    "11505": ("Jagiellonia Bialystok", "JAG", "UEL"),
    "111": ("Juventus", "JUV", "UEL"),
    "2990": ("Lech Poznan", "LECH", "UEL"),
    "490": ("Levski Sofia", "LEV", "UEL"),
    "987": ("Lillestrom", "LSK", "UEL"),
    "147": ("NEC Nijmegen", "NEC", "UEL"),
    "3362": ("NK Celje", "NKC", "UEL"),
    "1010": ("OFI Crete", "OFI", "UEL"),
    "435": ("Olympiacos", "OLY", "UEL"),
    "617": ("Omonia Nicosia", "OMON", "UEL"),
    "2790": ("RB Salzburg", "SLZ", "UEL"),
    "3746": ("SK Sturm Graz", "STG", "UEL"),
    "433": ("Sparta Prague", "SPP", "UEL"),
    "21615": ("Torreense", "TOR", "UEL"),
    "5807": ("Union St.-Gilloise", "USG", "UEL"),
    "11706": ("Viktoria Plzen", "PLZ", "UEL"),
    "7853": ("AGF", "AGF", "UECL"),
    "139": ("Ajax Amsterdam", "AJA", "UECL"),
    "105": ("Atalanta", "ATA", "UECL"),
    "20710": ("Borac Banja Luka", "BBL", "UECL"),
    "2994": ("Braga", "SCB", "UECL"),
    "10834": ("CSKA Sofia", "CSKA", "UECL"),
    "8089": ("CSU Craiova", "UCRA", "UECL"),
    "21943": ("Egnatia", "EGN", "UECL"),
    "909": ("FC Copenhagen", "KBH", "UECL"),
    "7672": ("FC Lugano", "LUG", "UECL"),
    "572": ("FC Midtjylland", "MID", "UECL"),
    "3101": ("FC Nordsjaelland", "FCN", "UECL"),
    "3024": ("FC Thun", "THUN", "UECL"),
    "152": ("FC Twente", "TWE", "UECL"),
    "489": ("Hajduk Split", "HAJ", "UECL"),
    "262": ("Heart of Midlothian", "HOM", "UECL"),
    "20025": ("Iberia 1999", "IBE", "UECL"),
    "20703": ("Inter D'Escaldes", "IDE", "UECL"),
    "7922": ("Jablonec", "JABL", "UECL"),
    "3611": ("KAA Gent", "GENT", "UECL"),
    "2528": ("Kairat Almaty", "KAI", "UECL"),
    "20028": ("Kauno Zalgiris", "ZAL", "UECL"),
    "8169": ("KuPS Kuopio", "KUPS", "UECL"),
    "17856": ("Lincoln Red Imps", "LRI", "UECL"),
    "20301": ("Mjallby AIF", "MJA", "UECL"),
    "22281": ("Pafos", "PAF", "UECL"),
    "443": ("Panathinaikos", "PAO", "UECL"),
    "2290": ("Red Star Belgrade", "RSB", "UECL"),
    "19246": ("Riga FC", "RIG", "UECL"),
    "620": ("SK Brann", "SKBR", "UECL"),
    "936": ("Sint-Truidense", "STVV", "UECL"),
    "997": ("Trabzonspor", "TRAB", "UECL"),
}

# competition -> {Kalshi code: espn_id}
KALSHI = {
    "EPL": {"ARS": "359", "AVL": "362", "BOU": "349", "BRE": "337", "BRI": "331", "CFC": "363", "COV": "388", "CRY": "384", "EVE": "368", "FUL": "370", "HUL": "306", "IPS": "373", "LEE": "357", "LFC": "364", "MCI": "382", "MUN": "360", "NEW": "361", "NFO": "393", "SUN": "366", "TOT": "367"},
    "LALIGA": {"ALA": "96", "ATH": "93", "ATM": "1068", "BAR": "83", "DEP": "90", "ELC": "3751", "ESP": "88", "GET": "2922", "LEV": "1538", "MCF": "99", "OSA": "97", "RBB": "244", "RCC": "85", "RMA": "86", "RSO": "89", "RVC": "101", "SAN": "87", "SEV": "243", "VCF": "94", "VIL": "102"},
    "LIGUE1": {"ANG": "7868", "ASM": "174", "AUX": "172", "EST": "170", "FCL": "273", "HAC": "3236", "LIL": "166", "MAN": "2697", "NIC": "2502", "OL": "167", "OLM": "176", "PAR": "6851", "PSG": "160", "RCL": "175", "RCS": "180", "REN": "169", "STB": "6997", "TFC": "179"},
    "BUNDESLIGA": {"BMG": "268", "BMU": "132", "BVB": "124", "FCA": "3841", "HSV": "127", "KOE": "122", "LEV": "131", "M05": "2950", "PAD": "3307", "RBL": "11420", "SCF": "126", "SCH": "133", "SGE": "125", "SVE": "10388", "SVW": "137", "TSG": "7911", "UNI": "598", "VFB": "134"},
    "MLS": {"ATL": "18418", "ATX": "20906", "CHI": "182", "CIN": "18267", "CLB": "183", "CLT": "21300", "COL": "184", "DAL": "185", "DCU": "193", "HOU": "6077", "LAFC": "18966", "LAG": "187", "MIA": "20232", "MIN": "17362", "MTL": "9720", "NE": "189", "NSH": "18986", "NYC": "17606", "NYRB": "190", "ORL": "12011", "PHI": "10739", "POR": "9723", "RSL": "4771", "SD": "22529", "SEA": "9726", "SJ": "191", "SKC": "186", "STL": "21812", "TOR": "7318", "VAN": "9727"},
    "UCL": {"AEK": "887", "ARS": "359", "ASK": "4411", "ATM": "1068", "AVL": "362", "BAR": "83", "BMU": "132", "BOG": "2980", "BRU": "570", "BVB": "124", "COM": "2572", "FCP": "437", "FEN": "436", "FEY": "142", "GAL": "432", "INT": "110", "LFC": "364", "LIL": "166", "MCI": "382", "MUN": "360", "NAP": "114", "OL": "167", "PSG": "160", "PSV": "148", "RBB": "244", "RBL": "11420", "RCL": "175", "RMA": "86", "ROM": "104", "SBH": "21922", "SHA": "493", "SLA": "494", "SLO": "521", "SPO": "2250", "VFB": "134", "VIK": "510", "VIL": "102"},
    "UEL": {"ACM": "103", "ARA": "20024", "AZA": "140", "BEN": "1929", "BES": "1895", "BOU": "349", "CRY": "384", "DIN": "597", "FTC": "622", "HBS": "13083", "JAG": "11505", "JUV": "111", "LPO": "2990", "LSK": "987", "NIJ": "147", "OFI": "1010", "OL": "167", "OLM": "176", "OLY": "435", "OMO": "617", "RBS": "2790", "RCC": "85", "REN": "169", "RSC": "441", "RSO": "89", "SPA": "433", "STU": "3746", "SUN": "366", "TOR": "21615", "TSG": "7911", "USG": "5807", "VIK": "11706"},
    "UECL": {"AGF": "7853", "AJA": "139", "ALM": "2528", "ASM": "174", "ATA": "105", "BBL": "20710", "BRA": "2994", "BRI": "331", "CSK": "10834", "CSU": "8089", "CZV": "2290", "EGR": "21943", "ESC": "20703", "FCC": "909", "FCM": "572", "FKJ": "7922", "GET": "2922", "HAJ": "489", "HOM": "262", "IBE": "20025", "KAA": "3611", "KAZ": "20028", "KUPS": "8169", "LIN": "17856", "LUG": "7672", "MJA": "20301", "NJA": "3101", "PAF": "22281", "PAN": "443", "RFC": "19246", "SCF": "126", "SKB": "620", "STT": "936", "THU": "3024", "TRA": "997", "TWE": "152"},
}
# codes Kalshi used for more than one club in a competition: never resolved from the code alone
AMBIGUOUS = {("UCL", "CEL"), ("UEL", "CEL"), ("UEL", "LEV")}     # UEL: Celtic / NK Celje, Leverkusen / Levski

def team_id(espn_id):
    return f"soc:team:{espn_id}"


def resolve_espn(espn_id):
    """ESPN ids are real identifiers (one per club, all competitions), so any numeric id is safe to use
    even for a club not in CLUBS (e.g. last season's Champions League entrants): the slate then adds a
    team row from ESPN's own name. Only Kalshi codes need the hand-checked table."""
    text = str(espn_id or "")
    return team_id(text) if text.isdigit() and 0 < len(text) <= 9 else UNMATCHED


def club_row(espn_id, name, abbrev, competition):
    """Team row for a club ESPN reported that isn't in CLUBS yet (home league = where we first saw it)."""
    return {"team_id": team_id(espn_id), "league_id": competition, "name": name or f"ESPN club {espn_id}",
            "abbrev": abbrev, "provider_ids": {"espn": str(espn_id), "espn_abbrev": abbrev, "kalshi": {},
                                               "added_from": "espn_id_seen_in_" + competition}, "active": True}


def resolve_kalshi(competition, code):
    if competition not in KALSHI:
        raise ValueError(f"unknown competition {competition!r}")
    if (competition, code) in AMBIGUOUS:
        return UNMATCHED
    espn_id = KALSHI[competition].get(code)
    return team_id(espn_id) if espn_id in CLUBS else UNMATCHED


def store_rows():
    rows = []
    kalshi_by_club = {}
    for comp, codes in KALSHI.items():
        for code, espn_id in codes.items():
            if (comp, code) not in AMBIGUOUS:
                kalshi_by_club.setdefault(espn_id, {})[comp] = code
    for espn_id, (name, abbrev, league) in CLUBS.items():
        rows.append({"team_id": team_id(espn_id), "league_id": league, "name": name, "abbrev": abbrev,
                     "provider_ids": {"espn": espn_id, "espn_abbrev": abbrev, "kalshi": kalshi_by_club.get(espn_id, {})},
                     "active": True})
    return rows
