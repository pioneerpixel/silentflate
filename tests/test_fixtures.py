import os
import re
import unittest
from pathlib import Path

from silentflate.helpers import astro_props, parse_timeline, pre_blocks, tables

from fakes import FIXTURES, fixture

REAL = os.environ.get("SILENTFLATE_REAL_FIXTURES")
DATED = re.compile(r"(through|starting) [A-Z][a-z]+ \d{1,2}, \d{4}")


class SyntheticFixturesTest(unittest.TestCase):
    def test_present_and_small(self):
        for name in ("pricing.html", "astro.html", "redesign.html", "error.html", "hostile.html"):
            self.assertTrue((FIXTURES / name).is_file(), name)
            self.assertLess((FIXTURES / name).stat().st_size, 20_000, name)
        for path in FIXTURES.iterdir():
            self.assertNotRegex(path.read_text(encoding="utf-8"), r"(?i)openai|google|gemini")

    def test_structures(self):
        block = pre_blocks(fixture("pricing.html"))[0]
        self.assertIn("&lt;table&gt;", fixture("pricing.html"))
        self.assertIn("$0.75 through December 31, 2026.", block)
        self.assertIn("$1.50 starting January 1, 2027.", block)
        self.assertIn('props="{&quot;', fixture("astro.html"))
        self.assertEqual(pre_blocks(fixture("redesign.html")), [])
        self.assertLess(len(fixture("error.html")), 0.5 * len(fixture("pricing.html")))


@unittest.skipUnless(REAL, "SILENTFLATE_REAL_FIXTURES is not set")
class RealPagesTest(unittest.TestCase):
    """The generic helpers against saved real pages, which are not in the repository."""

    def test_helpers_find_structure(self):
        folders = sorted(p for p in Path(REAL).iterdir() if (p / "body.html").is_file())
        self.assertTrue(folders, "no saved pages found")
        for folder in folders:
            with self.subTest(folder=folder.name):
                body = (folder / "body.html").read_text(encoding="utf-8", errors="replace")
                found = [t for block in pre_blocks(body) for t in tables(block)]
                found += tables(body)
                islands = astro_props(body, ".")
                self.assertTrue(found or islands, "neither tables nor Astro props")
                for table in found:
                    for row in table:
                        for cell in row:
                            if DATED.search(cell):
                                self.assertTrue(parse_timeline(cell))


if __name__ == "__main__":
    unittest.main()
