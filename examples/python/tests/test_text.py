import unittest


class Text(unittest.TestCase):
    def test_casefold(self):
        self.assertEqual("Straße".casefold(), "strasse")

    def test_split(self):
        self.assertEqual("a b".split(), ["a", "b"])
