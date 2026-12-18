import unittest

from textkit import normalize_space


class NormalizeSpaceTest(unittest.TestCase):
    def test_collapses_runs_and_trims(self):
        self.assertEqual(normalize_space("  Hello \t  World \n"), "Hello World")

    def test_leaves_clean_text_unchanged(self):
        self.assertEqual(normalize_space("Hello World"), "Hello World")


if __name__ == "__main__":
    unittest.main()
