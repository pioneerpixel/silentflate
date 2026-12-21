import unittest

from silentflate.helpers import (
    HelperError, astro_props, close_timeline, html_text, markdown_sections, parse_timeline, pre_blocks, slug,
    tables,
)
from silentflate.model import Segment

from fakes import fixture


class HelpersTest(unittest.TestCase):
    def test_html_text(self):
        body = '<h1 class="title big" id="t">A <b>bold</b><br>title</h1><p>x<img src=a></p>'
        for selector in ("h1", "#t", ".title", "h1.big", "h1#t"):
            self.assertEqual(html_text(body, selector), ["A bold\ntitle"], selector)
        self.assertEqual(html_text(body, "p"), ["x"])
        with self.assertRaises(HelperError):
            html_text(body, "div > p")

    def test_two_pass_tables(self):
        blocks = pre_blocks(fixture("pricing.html"))
        self.assertEqual(len(blocks), 1)
        self.assertIn("<table>", blocks[0])
        found = tables(blocks[0])
        self.assertEqual(len(found), 2)
        self.assertEqual(found[0][0], ["Item", "Paid tier, per 1M tokens in USD"])
        self.assertEqual(found[0][1], [
            "Input", "$0.75 through December 31, 2026. / $1.50 starting January 1, 2027."])

    def test_tables_with_implicit_ends(self):
        self.assertEqual(tables("<table><tr><td>a<td>b<tr><td>c</table>"),
                         [[["a", "b"], ["c"]]])

    def test_markdown_sections(self):
        sections = markdown_sections("# T\n\n## One {#first}\nbody\n### sub\n\n## Two\nmore\n")
        self.assertEqual(sections, [("One", "first", "body\n### sub"), ("Two", None, "more")])

    def test_astro_props(self):
        props = astro_props(fixture("astro.html"), r"PlanTable")
        self.assertEqual(len(props), 1)
        self.assertEqual(props[0]["rows"][1], {"name": 'Team "plus" plan', "price": "$20"})
        self.assertIsNone(props[0]["note"])
        self.assertEqual(astro_props(fixture("astro.html"), r"Missing"), [])
        for bad in ('{"a":[3,"2027-01-01"]}', '{"a":"plain"}', '{"a":[1,{}]}'):
            markup = f"<astro-island component-url='/X.js' props='{bad}'></astro-island>"
            with self.assertRaises(HelperError, msg=bad):
                astro_props(markup, "X")

    def test_parse_timeline(self):
        self.assertEqual(
            parse_timeline("$0.75 through December 31, 2026. / $1.50 starting January 1, 2027."),
            [Segment("$0.75", None, "2026-12-31"), Segment("$1.50", "2027-01-01")])
        self.assertEqual(parse_timeline("$1 until March 3, 2027.\n$2 from March 4, 2027"),
                         [Segment("$1", None, "2027-03-03"), Segment("$2", "2027-03-04")])
        self.assertEqual(parse_timeline("$1.00 / 1M tokens"), [Segment("$1.00 / 1M tokens")])
        self.assertEqual(parse_timeline("$2,000"), [Segment("$2,000")])
        for plain in ("2000", "$2000", "Starting at $0.30", "$0.10 from cache",
                      "Free until further notice", "Ships in 3 sizes"):
            self.assertEqual(parse_timeline(plain), [Segment(plain)])
        # Abbreviated months, in any case, with or without a period.
        for text, day in (("$1 starting Jan 1, 2027.", "2027-01-01"),
                          ("$1 starting jan. 1, 2027", "2027-01-01"),
                          ("$1 starting Sept 30, 2027.", "2027-09-30"),
                          ("$1 starting May 4, 2027.", "2027-05-04")):
            self.assertEqual(parse_timeline(text), [Segment("$1", day)], text)
        # An undated value next to a dated one, separated by " / " before an amount,
        # is closed against the date (this reaches close_timeline in parse_timeline).
        self.assertEqual(parse_timeline("$0.30 / $0.50 starting March 1, 2027."),
                         [Segment("$0.30", None, "2027-02-28"), Segment("$0.50", "2027-03-01")])
        self.assertEqual(parse_timeline("$0.50 through February 28, 2027. / $0.30"),
                         [Segment("$0.50", None, "2027-02-28"), Segment("$0.30", "2027-03-01")])
        self.assertEqual(parse_timeline("Free / $0.50 starting Mar 1, 2027."),
                         [Segment("Free", None, "2027-02-28"), Segment("$0.50", "2027-03-01")])
        # Other slashes belong to the value.
        self.assertEqual(parse_timeline("$1.00 / 1M tokens (text / image) through March 1, 2027."),
                         [Segment("$1.00 / 1M tokens (text / image)", None, "2027-03-01")])
        # Two undated values are ambiguous: left open, so validation reports the overlap.
        self.assertEqual(parse_timeline("$0.30 / $0.40 / $0.50 starting March 1, 2027."),
                         [Segment("$0.30"), Segment("$0.40"), Segment("$0.50", "2027-03-01")])
        for bad in (
            "$1 from January", "$1 until 1 March", "$1 in 2027", "$1 as of 1/1/2027",
            "", "$1 after January 1, 2027.", "$1 through 2026.", "$1 ending June 1",
            "$1 through December 31, 2026. Then more", "$1 starting February 30, 2027.",
            "$1 starting 2027-01-01", "Effective January 1, 2027: $1",
            "$1 starting Jan 32, 2027.", "$1 starting Sep 31, 2027.",
            "$1 through December 31, 2026. / Free",              # not an amount after " / "
            "$1 through December 31, 2026.\n$2",                  # no " / " separator
            "$0.30 in 2027 / $0.50 starting March 1, 2027.",      # a date in the undated part
            "$0.50 through February 28, 2027. / $0.30 from March 2027",   # ... or after it
        ):
            with self.assertRaises(HelperError, msg=bad):
                parse_timeline(bad)

    def test_close_timeline(self):
        self.assertEqual(close_timeline([Segment("0.30"), Segment("0.50", "2027-03-01")]),
                         [Segment("0.30", None, "2027-02-28"), Segment("0.50", "2027-03-01")])
        self.assertEqual(close_timeline([Segment("0.50", "2027-03-01"), Segment("0.30"),
                                         Segment("0.70", "2027-06-01")]),
                         [Segment("0.50", "2027-03-01"), Segment("0.30", None, "2027-02-28"),
                          Segment("0.70", "2027-06-01")])
        self.assertEqual(close_timeline([Segment("0.50", None, "2026-12-31"), Segment("0.30")]),
                         [Segment("0.50", None, "2026-12-31"), Segment("0.30", "2027-01-01")])
        self.assertEqual(close_timeline([Segment("1", None, "2024-02-28"), Segment("2")]),
                         [Segment("1", None, "2024-02-28"), Segment("2", "2024-02-29")])
        unchanged = (
            [Segment("1")],
            [Segment("1"), Segment("2")],                                  # two undated
            [Segment("1"), Segment("2", "2027-01-01"), Segment("3", None, "2026-06-30")],
            [Segment("1"), Segment("2", "2027-01-01", "2027-02-01")],      # bounded both ways
            [Segment("1", None, "2026-12-31"), Segment("2", "2027-01-01")],
        )
        for segments in unchanged:
            self.assertEqual(close_timeline(segments), segments)
        with self.assertRaises(HelperError):
            close_timeline([Segment("1"), Segment("2", "2027-02-30")])
        # The ends of the calendar raised OverflowError, not HelperError.
        for segments in ([Segment("1"), Segment("2", "0001-01-01")],
                         [Segment("1", None, "9999-12-31"), Segment("2")]):
            with self.assertRaises(HelperError):
                close_timeline(segments)

    def test_slug(self):
        self.assertEqual(slug("Gemini 3.8 Flash (Preview)"), "gemini-3.8-flash-preview")
        self.assertEqual(slug("  Caf\u00e9 \u2014 Input  "), "cafe-input")
        with self.assertRaises(HelperError):
            slug("\u2014")


if __name__ == "__main__":
    unittest.main()
