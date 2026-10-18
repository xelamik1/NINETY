"""Soccer club identity + Kalshi crosswalk (roadmap P10.2)."""
import contextlib
import io
import unittest
from ninety import __main__ as menu
from ninety.settings import Settings
from ninety.sports.soccer import clubs
from ninety.store.base import validate_row
from ninety.store.local import LocalStore

LEAGUE_SIZES = {"EPL": 20, "LALIGA": 20, "LIGUE1": 18, "BUNDESLIGA": 18, "MLS": 30}


class ClubTableTest(unittest.TestCase):
    def test_league_sizes(self):
        for league, n in LEAGUE_SIZES.items():
            self.assertEqual(sum(1 for c in clubs.CLUBS.values() if c[2] == league), n, league)
        self.assertTrue(any(c[2] == "UCL" for c in clubs.CLUBS.values()))     # UCL-only clubs exist

    def test_every_domestic_club_has_a_kalshi_code_in_its_league(self):
        for espn_id, (name, _, league) in clubs.CLUBS.items():
            if league in LEAGUE_SIZES:
                codes = [c for c, i in clubs.KALSHI[league].items() if i == espn_id]
                self.assertEqual(len(codes), 1, f"{name} in {league}")

    def test_no_code_maps_to_two_clubs(self):
        for comp, codes in clubs.KALSHI.items():
            self.assertEqual(len(set(codes.values())), len(codes), comp)

    def test_hand_checked_cases(self):
        self.assertEqual(clubs.resolve_kalshi("MLS", "NYRB"), "soc:team:190")      # Red Bull New York
        self.assertEqual(clubs.resolve_kalshi("MLS", "NYC"), "soc:team:17606")     # New York City FC
        self.assertEqual(clubs.resolve_kalshi("EPL", "MUN"), "soc:team:360")       # Manchester United
        self.assertEqual(clubs.resolve_kalshi("EPL", "MCI"), "soc:team:382")
        self.assertEqual(clubs.resolve_kalshi("BUNDESLIGA", "BMU"), "soc:team:132")  # Bayern via Kalshi code
        self.assertEqual(clubs.resolve_kalshi("LIGUE1", "PSG"), "soc:team:160")
        self.assertEqual(clubs.resolve_kalshi("LIGUE1", "PAR"), "soc:team:6851")   # Paris FC, not PSG

    def test_same_club_same_id_across_competitions(self):
        self.assertEqual(clubs.resolve_kalshi("EPL", "LFC"), clubs.resolve_kalshi("UCL", "LFC"))
        self.assertEqual(clubs.resolve_kalshi("LALIGA", "RMA"), clubs.resolve_kalshi("UCL", "RMA"))

    def test_unmatched_and_ambiguous_never_guessed(self):
        self.assertEqual(clubs.resolve_kalshi("UCL", "CEL"), clubs.UNMATCHED)       # Celtic AND NK Celje
        self.assertEqual(clubs.resolve_kalshi("UCL", "NIJ"), clubs.UNMATCHED)
        self.assertEqual(clubs.resolve_kalshi("EPL", "XXX"), clubs.UNMATCHED)
        self.assertEqual(clubs.resolve_kalshi("EPL", "BMU"), clubs.UNMATCHED)       # right code, wrong competition
        self.assertEqual(clubs.resolve_espn("999999"), "soc:team:999999")     # ESPN ids are safe identities
        self.assertEqual(clubs.resolve_espn("abc"), clubs.UNMATCHED)
        with self.assertRaises(ValueError):
            clubs.resolve_kalshi("SERIEA", "JUV")

    def test_store_rows_and_load_command(self):
        rows = clubs.store_rows()
        self.assertEqual(len(rows), len(clubs.CLUBS))
        for row in rows:
            validate_row("teams", row)
        city = next(r for r in rows if r["team_id"] == "soc:team:382")
        self.assertEqual(city["provider_ids"]["kalshi"], {"EPL": "MCI", "UCL": "MCI"})
        store = LocalStore()
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = menu.main(["load-teams", "--league", "SOCCER"], settings=Settings(), store=store)
            self.assertEqual(code, 0, out.getvalue())
            self.assertEqual(len(store.select("teams", {"league_id": "EPL"}, limit=100)), 20)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
