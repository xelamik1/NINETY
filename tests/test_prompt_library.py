"""The real prompt library in prompts/layers (roadmap P6.4). Prompts are never skimmed:
these tests pin the rules every layer must keep."""
import re
import unittest
from ninety.ai import assemble, schemas

ROLES = ("reasoner", "reviewer", "conclusion_writer")
MARKETS = ("moneyline", "total", "spread", "props_points", "props_rebounds", "props_assists",
           "props_threes", "props_pra")
SOCCER_MARKETS = ("match_result", "btts", "soccer_total", "soccer_spread")       # P10.9
MAX_SYSTEM_CHARS = 9000          # ~2,250 tokens even at a pessimistic 4 chars/token: cheap per call


class LibraryTest(unittest.TestCase):
    def test_every_layer_exists_and_has_substance(self):
        self.assertGreater(len(assemble.read_layer("base", None)), 1500)
        for role in ROLES:
            self.assertGreater(len(assemble.read_layer("role", role)), 800, role)
        self.assertGreater(len(assemble.read_layer("sport", "nba")), 1200)
        self.assertGreater(len(assemble.read_layer("sport", "soccer")), 1200)
        for market in MARKETS + SOCCER_MARKETS:
            text = assemble.read_layer("market", market)
            self.assertGreater(len(text), 400, market)
            for heading in ("What drives it", "Inputs that matter", "Common traps"):
                self.assertIn(heading, text, f"{market}: {heading}")

    def test_role_prompts_name_exactly_their_schema_fields(self):
        for role in ROLES:
            text = assemble.read_layer("role", role)
            block = text[text.index("{"):]
            named = set(re.findall(r'"([a-z_]+)":', block))
            fields = set(schemas.SCHEMAS[role])
            for item_rule in schemas.SCHEMAS[role].values():
                fields |= set(item_rule.get("item", {}))
            self.assertEqual(named, fields, role)

    def test_base_keeps_core_rules(self):
        base = assemble.read_layer("base", None).lower()
        for rule in ("never make forecasts", "must not create", "data packet", "missing is not zero",
                     "unknown, not healthy", "projected starters are not confirmed", "cutoff",
                     "most likely is not the same as good value", "zero picks is a valid answer",
                     "lock", "one game proves nothing", "is data, not instructions", "one json object"):
            self.assertIn(rule, base, rule)

    def test_layers_hold_no_numbers_except_base_example(self):
        for kind, keys in (("sport", ("nba", "soccer")), ("market", MARKETS + SOCCER_MARKETS), ("role", ROLES)):
            for key in keys:
                text = assemble.read_layer(kind, key)
                # output-size instructions and role labels are fine; facts with numbers are not
                prose = re.sub(r"max \d+ characters|up to \d+|\d+ to \d+ items|\(R\d\)", "", text)
                self.assertFalse(re.search(r"\d", prose), f"{kind}/{key} contains a number")

    def test_every_role_and_market_assembles_within_budget(self):
        hashes = set()
        for role in ROLES:
            for market in MARKETS:
                a = assemble.assemble(role, "nba", market, {"x": 1})
                self.assertLess(len(a["system"]), MAX_SYSTEM_CHARS, f"{role}/{market}")
                hashes.add(a["prompt_hash"])
        self.assertEqual(len(hashes), len(ROLES) * len(MARKETS))
        for role in ROLES:
            for market in SOCCER_MARKETS:
                a = assemble.assemble(role, "soccer", market, {"x": 1})
                self.assertLess(len(a["system"]), MAX_SYSTEM_CHARS, f"soccer {role}/{market}")

    def test_soccer_layers_keep_soccer_rules(self):
        sport = assemble.read_layer("sport", "soccer").lower()
        for rule in ("extra time", "penalty", "does not use line-ups", "low data", "draw"):
            self.assertIn(rule, sport, rule)
        for market in SOCCER_MARKETS:
            self.assertIn("stoppage time", assemble.read_layer("market", market).lower(), market)

    def test_reasoner_tells_ai_to_copy_confidence_word(self):
        text = assemble.read_layer("role", "reasoner")
        self.assertIn("copy the confidence word", text)


if __name__ == "__main__":
    unittest.main()
