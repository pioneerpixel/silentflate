import json
import unittest

from silentflate.canon import canon_number, canon_text, canonical_json, canonicalize, is_masked
from silentflate.merkle import tree_of
from silentflate.model import RawValue, Segment

from fakes import Harness, fixture, page


def make(kind, text, **fields):
    return canonicalize(RawValue("a/b", kind, **fields), [Segment(text)])


class CanonTest(unittest.TestCase):
    def test_text(self):
        self.assertEqual(canon_text("\uff21 \u2018x\u2019 \u201cy\u201d"), "A 'x' \"y\"")
        self.assertEqual(canon_text("a\u2010b\u2013c\u2014d\u2212e"), "a-b-c-d-e")
        self.assertEqual(canon_text("  a\u00a0\u2003b \n\t c  "), "a b c")

        self.assertEqual(canon_text(chr(0xD800) + "x"), chr(0xFFFD) + "x")

    def test_numbers(self):
        for given, expected in [
            ("0.750", "0.75"), ("1,000,000", "1000000"), ("2.50", "2.5"), ("$2.50", "2.5"),
            ("\u20ac1,234.50", "1234.5"), ("10", "10"), ("100.00", "100"), (".5", "0.5"),
            ("-0", "0"), ("0.000000000000000000000000000000001",
                          "0.000000000000000000000000000000001"),
        ]:
            self.assertEqual(canon_number(given), expected, given)
        for given in ("free", "1,00", "1e5", "NaN", "Infinity", "1_000", "$", "$1 / hour"):
            self.assertIsNone(canon_number(given), given)

    def test_unparseable_becomes_text(self):
        value = make("price", "Free of charge", currency="usd")
        self.assertEqual((value.kind, value.timeline[0].value), ("text", "Free of charge"))
        self.assertEqual(value.currency, "USD")
        self.assertEqual(make("limit", "1,000").timeline[0].value, "1000")

    def test_dates(self):
        self.assertEqual(make("date", "January 5, 2027").timeline[0].value, "2027-01-05")
        self.assertEqual(make("date", "soon").kind, "text")

    def test_canonical_json_excludes_label(self):
        one = make("price", "1", label="One", unit="u")
        two = make("price", "1.0", label="Two", unit="u")
        self.assertEqual(canonical_json(one), canonical_json(two))
        self.assertEqual(
            canonical_json(one),
            '{"currency":null,"kind":"price","timeline":[{"from":null,"until":null,"value":"1"}],'
            '"tz":null,"unit":"u"}')
        self.assertEqual(set(json.loads(canonical_json(one))),
                         {"currency", "kind", "timeline", "tz", "unit"})

    def test_masking(self):
        self.assertTrue(is_masked("a/last-updated", [r"/last-updated$"]))
        values = {"a/b": make("price", "1"), "a/last-updated": make("text", "today")}
        later = {**values, "a/last-updated": make("text", "tomorrow")}
        masked = frozenset({"a/last-updated"})
        self.assertEqual(tree_of("p", values, masked).root, tree_of("p", later, masked).root)
        self.assertNotEqual(tree_of("p", values).root, tree_of("p", later).root)

        h = Harness(self)
        h.run(page())
        h.run(page(fixture("pricing.html").replace("build 41", "build 42")))
        self.assertEqual(h.count("snapshots"), 1)
        self.assertEqual(h.count("changes"), 0)
        stored = h.rows("SELECT masked FROM snapshot_values WHERE key = "
                        "'alpha-flash/last-updated'")
        self.assertEqual(stored, [{"masked": 1}])


if __name__ == "__main__":
    unittest.main()
