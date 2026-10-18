"""Layered prompt assembler + versioning (roadmap P6.3)."""
from pathlib import Path
import tempfile
import unittest
from ninety.ai import assemble
from ninety.store.local import LocalStore


def layer_dir():
    root = Path(tempfile.mkdtemp())
    files = {"base.txt": "BASE rules", "role/reasoner.txt": "ROLE reasoner", "sport/nba.txt": "SPORT nba",
             "market/moneyline.txt": "MARKET moneyline", "market/total.txt": "MARKET total"}
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text + "\r\n", encoding="utf-8")       # Windows line endings normalised
    return root


def lesson(n, status="confirmed", injectable=True, scope="team", key="nba:team:BOS"):
    return {"lesson_id": f"L{n}", "league_id": "NBA", "scope": scope, "scope_key": key,
            "statement": f"statement {n}", "evidence": {"n": 50}, "status": status,
            "prompt_injectable": injectable, "created_by": "rule"}


PACKET = {"b": 2, "a": {"z": 1, "y": 0.536}}


class AssembleTest(unittest.TestCase):
    def setUp(self):
        self.dir = layer_dir()

    def test_order_and_determinism(self):
        a = assemble.assemble("reasoner", "nba", "moneyline", PACKET, layer_dir=self.dir)
        b = assemble.assemble("reasoner", "nba", "moneyline", dict(reversed(list(PACKET.items()))), layer_dir=self.dir)
        self.assertEqual(a, b)                                   # key order of the packet doesn't matter
        s = a["system"]
        self.assertLess(s.index("BASE"), s.index("ROLE"))
        self.assertLess(s.index("ROLE"), s.index("SPORT"))
        self.assertLess(s.index("SPORT"), s.index("MARKET"))
        self.assertLess(s.index("MARKET"), s.index("Confirmed lessons"))
        self.assertIn('"a":{"y":0.536,"z":1}', a["user"])
        self.assertNotIn("\r", s)

    def test_market_changes_hash(self):
        a = assemble.assemble("reasoner", "nba", "moneyline", PACKET, layer_dir=self.dir)
        b = assemble.assemble("reasoner", "nba", "total", PACKET, layer_dir=self.dir)
        self.assertNotEqual(a["prompt_hash"], b["prompt_hash"])

    def test_missing_layer_is_clear(self):
        with self.assertRaises(ValueError) as caught:
            assemble.assemble("reasoner", "nba", "spread", PACKET, layer_dir=self.dir)
        self.assertIn("market/spread.txt", str(caught.exception))

    def test_lessons_text_sorted_with_ids(self):
        a = assemble.assemble("reasoner", "nba", "moneyline", PACKET, lessons=[lesson(2), lesson(1)], layer_dir=self.dir)
        self.assertLess(a["system"].index("[L1]"), a["system"].index("[L2]"))


class LessonsAndVersionsTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.dir = layer_dir()

    def tearDown(self):
        self.store.close()

    def test_only_confirmed_injectable_matching_lessons(self):
        self.store.insert("lessons", [lesson(1), lesson(2, status="hypothesis"), lesson(3, injectable=False),
                                      lesson(4, key="nba:team:LAL"), lesson(5, scope="market", key="moneyline"),
                                      lesson(6, scope="league", key="NBA"), lesson(7, status="rejected")])
        got = assemble.lessons_for(self.store, "NBA", "moneyline", team_ids=["nba:team:BOS", "nba:team:NYK"])
        self.assertEqual([l["lesson_id"] for l in got], ["L1", "L5", "L6"])

    def test_versions_stored_once_with_parent(self):
        a = assemble.assemble("reasoner", "nba", "moneyline", PACKET, layer_dir=self.dir)
        self.assertEqual(assemble.register(self.store, a), 5)    # 4 layers + assembled (lessons are inside it)
        self.assertEqual(assemble.register(self.store, a), 0)
        row = self.store.get("prompt_versions", {"prompt_hash": a["prompt_hash"]})
        self.assertEqual((row["layer"], row["key"]), ("assembled", "base+reasoner+nba+moneyline"))
        self.assertIsNotNone(row["parent_hash"])
        b = assemble.assemble("reasoner", "nba", "total", PACKET, layer_dir=self.dir)
        self.assertEqual(assemble.register(self.store, b), 2)    # only the new market layer + new assembled

    def test_messages_shape(self):
        a = assemble.assemble("reasoner", "nba", "moneyline", PACKET, layer_dir=self.dir)
        msgs = assemble.messages(a)
        self.assertEqual([m["role"] for m in msgs], ["system", "user"])


if __name__ == "__main__":
    unittest.main()
