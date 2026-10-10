import unittest
from ninety.sports.nba import teams
from ninety.sports.nba.teams import UNMATCHED, resolve

# Every non-obvious spelling, checked live 2026-10-10. If a venue renames a code,
# this test should fail loudly rather than the matcher quietly guessing.
SPECIAL = {
    "GSW": {"espn": "GS", "espn_id": "9", "kalshi": "GSW", "polymarket_us": "gs"},
    "NYK": {"espn": "NY", "espn_id": "18", "kalshi": "NYK", "polymarket_us": "ny"},
    "NOP": {"espn": "NO", "espn_id": "3", "kalshi": "NOP", "polymarket_us": "no"},
    "SAS": {"espn": "SA", "espn_id": "24", "kalshi": "SAS", "polymarket_us": "sa"},
    "UTA": {"espn": "UTAH", "espn_id": "26", "kalshi": "UTA", "polymarket_us": "uta"},
    "WAS": {"espn": "WSH", "espn_id": "27", "kalshi": "WAS", "polymarket_us": "was"},
    "PHX": {"espn": "PHX", "espn_id": "21", "kalshi": "PHX", "polymarket_us": "pho"},
    "BKN": {"espn": "BKN", "espn_id": "17", "kalshi": "BKN", "polymarket_us": "bkn"},
    "LAC": {"espn": "LAC", "espn_id": "12", "kalshi": "LAC", "polymarket_us": "lac"},
    "LAL": {"espn": "LAL", "espn_id": "13", "kalshi": "LAL", "polymarket_us": "lal"},
}


class NbaTeamTableTest(unittest.TestCase):
    def test_thirty_unique_teams(self):
        self.assertEqual(len(teams.TEAMS), 30)
        for venue in ("abbrev", "name") + teams.VENUES:
            values = [getattr(t, venue) for t in teams.TEAMS]
            self.assertEqual(len(set(values)), 30, venue)

    def test_special_spellings(self):
        for abbrev, codes in SPECIAL.items():
            for venue, code in codes.items():
                with self.subTest(abbrev=abbrev, venue=venue):
                    self.assertEqual(resolve(venue, code), f"nba:team:{abbrev}")
                    self.assertEqual(teams.code_for(f"nba:team:{abbrev}", venue), code)

    def test_every_team_round_trips_on_every_venue(self):
        for t in teams.TEAMS:
            for venue in teams.VENUES:
                with self.subTest(team=t.abbrev, venue=venue):
                    self.assertEqual(resolve(venue, getattr(t, venue)), t.team_id)

    def test_standard_codes_match_canonical_where_not_special(self):
        for t in teams.TEAMS:
            if t.abbrev in SPECIAL:
                continue
            self.assertEqual((t.espn, t.kalshi, t.polymarket_us), (t.abbrev, t.abbrev, t.abbrev.lower()))


class NbaResolveUnmatchedTest(unittest.TestCase):
    def test_other_venues_spelling_is_not_accepted(self):
        # ESPN's "GS" is not a Kalshi code; Kalshi's "GSW" is not an ESPN code.
        self.assertEqual(resolve("kalshi", "GS"), UNMATCHED)
        self.assertEqual(resolve("espn", "GSW"), UNMATCHED)
        self.assertEqual(resolve("polymarket_us", "phx"), UNMATCHED)
        self.assertEqual(resolve("espn", "UTA"), UNMATCHED)

    def test_case_is_not_guessed(self):
        self.assertEqual(resolve("kalshi", "gsw"), UNMATCHED)
        self.assertEqual(resolve("polymarket_us", "GS"), UNMATCHED)

    def test_blank_none_and_city_names(self):
        for code in ("", "   ", None, 9, "LA", "Los Angeles", "NBA", "TBD"):
            with self.subTest(code=code):
                self.assertEqual(resolve("kalshi", code), UNMATCHED)
                self.assertEqual(resolve("espn", code), UNMATCHED)

    def test_surrounding_whitespace_is_tolerated(self):
        self.assertEqual(resolve("espn", " GS "), "nba:team:GSW")

    def test_unknown_venue_is_an_error(self):
        with self.assertRaises(ValueError):
            resolve("bet365", "GSW")

    def test_unknown_team_id(self):
        self.assertIsNone(teams.team("nba:team:XXX"))
        self.assertIsNone(teams.code_for("nba:team:XXX", "kalshi"))
        self.assertIsNone(teams.code_for("nba:team:GSW", "bet365"))


class NbaStoreRowsTest(unittest.TestCase):
    def test_rows_fit_teams_table(self):
        from ninety.store.base import validate_row
        rows = teams.store_rows()
        self.assertEqual(len(rows), 30)
        for row in rows:
            validate_row("teams", row)
        gsw = next(r for r in rows if r["abbrev"] == "GSW")
        self.assertEqual(gsw["provider_ids"],
                         {"espn": "9", "espn_abbrev": "GS", "kalshi": "GSW", "polymarket_us": "gs"})


class LoadTeamsCommandTest(unittest.TestCase):
    def test_load_teams_is_idempotent_and_logged(self):
        import contextlib, io
        from ninety import __main__ as menu
        from ninety.settings import Settings
        from ninety.store.local import LocalStore
        store = LocalStore()
        try:
            for _ in range(2):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = menu.main(["load-teams", "--league", "NBA"], settings=Settings(), store=store)
                self.assertEqual(code, 0)
                self.assertIn("OK: 30 NBA teams loaded", out.getvalue())
            rows = store.select("teams", {"league_id": "NBA"})
            self.assertEqual(len(rows), 30)
            phx = store.get("teams", {"team_id": "nba:team:PHX"})
            self.assertEqual(phx["provider_ids"]["polymarket_us"], "pho")
            runs = store.select("runs", {"command": "load-teams"})
            self.assertEqual([r["status"] for r in runs], ["ok", "ok"])
            self.assertEqual(runs[0]["counts"], {"teams": 30})
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
