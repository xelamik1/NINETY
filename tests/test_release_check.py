"""The release check must recognise every key format NINETY uses (audit 2026-10-18)."""
import ast
from pathlib import Path
import re
import unittest

SOURCE = (Path(__file__).resolve().parents[1] / "tools" / "release_check.py").read_text(encoding="utf-8")


def patterns():
    for node in ast.parse(SOURCE).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == "patterns":
            return ast.literal_eval(node.value)
    raise AssertionError("patterns list not found")


def caught(text):
    return any(re.search(p, text) for p in patterns())


class ReleaseCheckPatternsTest(unittest.TestCase):
    def test_catches_key_shapes(self):          # fake values built at runtime, never real keys
        self.assertTrue(caught("key = " + "sb_secret_" + "A1b2" * 8))
        self.assertTrue(caught("sb_publishable_" + "x9" * 12))
        self.assertTrue(caught("eyJ" + "h" * 20 + ".eyJ" + "p" * 30 + "." + "s" * 40))
        self.assertTrue(caught("sk-" + "d" * 32))                # DeepSeek / OpenAI style

    def test_ignores_plain_mentions(self):
        self.assertFalse(caught("Copy the key starting with `sb_secret_` from the dashboard."))
        self.assertFalse(caught("SUPABASE_SECRET_KEY"))


if __name__ == "__main__":
    unittest.main()
