"""Impossible player counts quarantine rows without manufacturing missing exposure."""
import copy
import unittest

from ninety.details import mlb_details
from ninety.providers import normalize
from test_collection import baseball, mlb_payload
from test_details import mlb_feed


class PlayerCountContracts(unittest.TestCase):
    def setUp(self):
        self.expected = normalize(mlb_payload(baseball()), "MLB")["events"][0]

    def parse(self, group, values, keep_valid_row=False):
        feed = mlb_feed()
        players = feed["liveData"]["boxscore"]["teams"]["home"]["players"]
        if keep_valid_row:
            players["ID6"] = copy.deepcopy(players["ID5"])
            players["ID6"]["person"] = {"id": 6, "fullName": "Valid Player"}
        players["ID5"]["stats"] = {group: values}
        return mlb_details(feed, self.expected)

    def test_combined_pitching_outcomes_cannot_exceed_batters_faced(self):
        cases = (
            {"strikeOuts": 3, "baseOnBalls": 2, "hits": 1, "battersFaced": 5},
            {"strikeOuts": 3, "baseOnBalls": 3, "battersFaced": 5},
            {"baseOnBalls": 6, "battersFaced": 5},
            {"hits": 6, "battersFaced": 5},
            {"hitByPitch": 6, "battersFaced": 5},
            {"strikeOuts": 2, "baseOnBalls": 1, "hits": 1, "hitByPitch": 2, "battersFaced": 5},
        )
        for values in cases:
            with self.subTest(values=values):
                result = self.parse("pitching", values, keep_valid_row=True)
                self.assertEqual(result["rejected"], [{"side": "home", "reason": "invalid_player_row"}])
                self.assertEqual([p["player_id"] for p in result["players"]], ["mlb:player:6"])
                self.assertEqual(result["event"]["event_id"], self.expected["event_id"])

    def test_combined_batting_outcomes_cannot_exceed_plate_appearances(self):
        cases = (
            {"atBats": 4, "baseOnBalls": 2, "plateAppearances": 5},
            {"baseOnBalls": 6, "plateAppearances": 5},
            {"hitByPitch": 6, "plateAppearances": 5},
            {"atBats": 3, "baseOnBalls": 1, "hitByPitch": 2, "plateAppearances": 5},
        )
        for values in cases:
            with self.subTest(values=values):
                result = self.parse("batting", values, keep_valid_row=True)
                self.assertEqual(len(result["rejected"]), 1)
                self.assertEqual([p["player_id"] for p in result["players"]], ["mlb:player:6"])

    def test_partial_observation_is_not_imputed_or_rejected_as_incomplete(self):
        result = self.parse("pitching", {"strikeOuts": 3, "battersFaced": 5})
        self.assertEqual(result["rejected"], [])
        stats = result["players"][0]["pitching"]
        self.assertEqual(stats["strikeouts"], 3)
        for field in ("walks", "hits_allowed", "hit_by_pitch", "pitches", "outs"):
            self.assertIsNone(stats[field])
        batting = self.parse("batting", {"atBats": 3, "plateAppearances": 5})["players"][0]["batting"]
        self.assertIsNone(batting["walks"])
        self.assertIsNone(batting["hit_by_pitch"])

    def test_missing_denominator_is_not_inferred_from_known_outcomes(self):
        pitching = self.parse("pitching", {"strikeOuts": 3, "baseOnBalls": 2, "hits": 1})
        self.assertEqual(pitching["rejected"], [])
        self.assertIsNone(pitching["players"][0]["pitching"]["batters_faced"])
        batting = self.parse("batting", {"atBats": 4, "baseOnBalls": 2})
        self.assertEqual(batting["rejected"], [])
        self.assertIsNone(batting["players"][0]["batting"]["plate_appearances"])

    def test_observed_zero_exposure_and_outcomes_remain_zero(self):
        pitching = self.parse("pitching", {"strikeOuts": 0, "baseOnBalls": 0, "hits": 0,
                                           "hitByPitch": 0, "battersFaced": 0, "numberOfPitches": 0})
        self.assertEqual(pitching["rejected"], [])
        self.assertEqual(pitching["players"][0]["pitching"]["batters_faced"], 0)
        batting = self.parse("batting", {"atBats": 0, "baseOnBalls": 0,
                                         "hitByPitch": 0, "plateAppearances": 0})
        self.assertEqual(batting["rejected"], [])
        self.assertEqual(batting["players"][0]["batting"]["hit_by_pitch"], 0)

    def test_sacrifices_and_other_outcomes_need_not_be_present(self):
        values = {"atBats": 3, "baseOnBalls": 1, "hitByPitch": 1, "plateAppearances": 7,
                  "hits": 1, "homeRuns": 1}
        result = self.parse("batting", values)
        self.assertEqual(result["rejected"], [])
        self.assertEqual(result["players"][0]["batting"]["plate_appearances"], 7)

    def test_intentional_walks_are_not_double_counted(self):
        pitching = self.parse("pitching", {"strikeOuts": 1, "baseOnBalls": 2,
                                           "intentionalWalks": 2, "hits": 1,
                                           "hitByPitch": 1, "battersFaced": 5})
        self.assertEqual(pitching["rejected"], [])
        batting = self.parse("batting", {"atBats": 3, "baseOnBalls": 2,
                                         "intentionalWalks": 2, "plateAppearances": 5})
        self.assertEqual(batting["rejected"], [])

    def test_automatic_walk_can_face_batter_with_no_pitches(self):
        result = self.parse("pitching", {"baseOnBalls": 1, "intentionalWalks": 1,
                                         "battersFaced": 1, "numberOfPitches": 0,
                                         "outs": 0, "inningsPitched": "0.0"})
        self.assertEqual(result["rejected"], [])
        self.assertEqual(result["players"][0]["pitching"]["pitches"], 0)

    def test_inherited_runners_can_make_outs_exceed_batters_faced(self):
        result = self.parse("pitching", {"strikeOuts": 0, "baseOnBalls": 0, "hits": 0,
                                         "battersFaced": 0, "outs": 1, "inningsPitched": "0.1"})
        self.assertEqual(result["rejected"], [])
        self.assertEqual(result["players"][0]["pitching"]["outs"], 1)

    def test_existing_hit_and_home_run_guards_remain(self):
        for values in ({"hits": 3, "atBats": 2}, {"homeRuns": 2, "hits": 1},
                       {"atBats": 6, "plateAppearances": 5}):
            with self.subTest(values=values):
                self.assertEqual(len(self.parse("batting", values)["rejected"]), 1)


if __name__ == "__main__":
    unittest.main()
