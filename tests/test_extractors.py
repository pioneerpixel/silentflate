"""The two page rule files: on small synthetic markup, and on saved real pages when present."""

import json
import os
import re
import unittest
from collections import Counter
from decimal import Decimal
from html import escape
from pathlib import Path

from extractors import common, google_pricing, openai_pricing
from silentflate.extract import run_extraction
from silentflate.helpers import astro_props, pre_blocks, tables
from silentflate.merkle import tree_of
from silentflate.model import Segment

AMOUNT = re.compile(r"\$(\d[\d,]*(?:\.\d+)?)")

GOOGLE = """# Pricing

> Starting January 12, 2027, cache writes cost 1.25x the input rate.

## Model One {#model-one}

Batch

<table>
<tr><th>Feature</th><th>Free Tier</th><th>Paid Tier, per 1M tokens in USD</th></tr>
<tr><td>Input price</td><td>Not available</td><td>

$0.75 through December 31, 2026.
$1.50 starting January 1, 2027.

</td></tr>
<tr><td>Output price</td><td>Free of charge</td><td>

$2.00, prompts <= 200k tokens
$4.00, prompts > 200k tokens

</td></tr>
</table>
"""


def run(module, body):
    rules = type("Rules", (), {"extract": staticmethod(module.extract), "MIN_VALUES": 0})
    return run_extraction(rules, body)[0]


def timeline(values, key):
    return list(values[key].timeline)


class GoogleTest(unittest.TestCase):
    def test_cells(self):
        values = run(google_pricing, f"<pre>{escape(GOOGLE)}</pre>")
        base = "model-one/batch/"
        self.assertEqual(timeline(values, base + "input-price/paid/price"),
                         [Segment("0.75", None, "2026-12-31"), Segment("1.5", "2027-01-01")])
        self.assertEqual(timeline(values, base + "output-price/paid/prompts-upto-200k-tokens"),
                         [Segment("2")])
        self.assertEqual(timeline(values, base + "output-price/paid/prompts-over-200k-tokens"),
                         [Segment("4")])
        self.assertEqual(timeline(values, base + "output-price/free"),
                         [Segment("Free of charge")])
        notice = [v for k, v in values.items() if k.startswith("notices/")]
        self.assertEqual(notice[0].timeline[0].from_, "2027-01-12")

    def test_sources(self):
        body = f"<pre>{escape(GOOGLE)}</pre>"
        found = google_pricing.sources(body)
        self.assertEqual(found["model-one/batch/input-price"], {
            "anchor": "model-one", "heading": "Model One, batch",
            "cells": [["Feature", ["Input price"]], ["Free Tier", ["Not available"]],
                      ["Paid Tier, per 1M tokens in USD",
                       ["$0.75 through December 31, 2026.", "$1.50 starting January 1, 2027."]]]})
        # Every value outside the notices has its row.
        for key in run(google_pricing, body):
            if not key.startswith("notices/"):
                self.assertTrue(any(key.startswith(p + "/") for p in found), key)

    def test_markdown_line_breaks_are_not_text(self):
        """A backslash at the end of a line is Markdown for a line break. It belongs neither
        in the previews nor in the values; a backslash inside a line is text."""
        broken = GOOGLE.replace("2026.\n", "2026. \\\n").replace("200k tokens\n", "200k tokens\\\n") \
            .replace("Free of charge", "Free \\\nof charge").replace("Output price<", "Output\\\nprice<")
        self.assertEqual(broken.count("\\\n"), 5)
        plain, broken = (f"<pre>{escape(text)}</pre>" for text in (GOOGLE, broken))
        self.assertEqual(run(google_pricing, broken), run(google_pricing, plain))
        found = google_pricing.sources(broken)
        self.assertNotIn("\\", json.dumps(found, ensure_ascii=False))
        self.assertEqual(found["model-one/batch/input-price"],
                         google_pricing.sources(plain)["model-one/batch/input-price"])
        kept = google_pricing.sources(plain.replace("Not available", "Free\\Paid"))
        self.assertEqual(kept["model-one/batch/input-price"]["cells"][1][1], ["Free\\Paid"])
        # Running prose is stored whole, so there the mark would become part of the value.
        tools = "<pre>" + escape(GOOGLE.replace("Input price", "Grounding with Search")
                                 .replace("2026.\n", "2026. \\\n")) + "</pre>"
        self.assertEqual(timeline(run(google_pricing, tools),
                                  "model-one/batch/grounding-with-search/paid/terms"),
                         [Segment("$0.75 through December 31, 2026. $1.50 starting January 1, 2027.")])

    def test_tiers(self):
        self.assertEqual(google_pricing.tiers("model-one/batch/input-price/paid/price"),
                         {"service": "batch", "plan": "paid"})
        self.assertEqual(google_pricing.tiers("model-one/standard/output-price/free"),
                         {"service": "standard", "plan": "free"})
        self.assertEqual(google_pricing.tiers("notices/starting-january-12"), {})
        self.assertEqual(openai_pricing.tiers("flagship/ultrafast/gpt-6/input"),
                         {"service": "ultrafast"})
        self.assertEqual(openai_pricing.tiers("tools/web-search/x/terms"), {})
        self.assertEqual(openai_pricing.tiers("notices/standard"), {})

    def test_google_undated_plus_starting(self):
        """An announced price next to the undated current one closes the current one;
        it used to raise "segments overlap" and mark the whole page BROKEN."""
        cell = "\n\n$0.75 through December 31, 2026.\n$1.50 starting January 1, 2027.\n\n"
        for announced, expected in (
            ("\n\n$0.30\n$0.50 starting March 1, 2027.\n\n",
             [Segment("0.3", None, "2027-02-28"), Segment("0.5", "2027-03-01")]),
            ("\n\n$0.50 through February 28, 2027.\n$0.30\n\n",
             [Segment("0.5", None, "2027-02-28"), Segment("0.3", "2027-03-01")]),
        ):
            values = run(google_pricing, f"<pre>{escape(GOOGLE.replace(cell, announced))}</pre>")
            self.assertEqual(timeline(values, "model-one/batch/input-price/paid/price"), expected)
        clash = "\n\n$0.30\n$0.40\n$0.50 starting March 1, 2027.\n\n"   # still ambiguous
        with self.assertRaises(Exception):
            run(google_pricing, f"<pre>{escape(GOOGLE.replace(cell, clash))}</pre>")

    def output_cell(self, lines):
        """GOOGLE with the paid output-price cell replaced by these lines."""
        old = "\n\n$2.00, prompts <= 200k tokens\n$4.00, prompts > 200k tokens\n\n"
        self.assertIn(old, GOOGLE)
        page = GOOGLE.replace(old, "\n\n" + lines + "\n\n")
        return run(google_pricing, f"<pre>{escape(page)}</pre>")

    def test_google_operators_keep_prices_apart(self):
        """slug() drops these signs. The two lines used to share one key,
        and close_timeline made the second a scheduled price for the first."""
        base = "model-one/batch/output-price/paid/"
        for lines, below, above in (
            ("$2.00, prompts ≤ 200k tokens\n$4.00, prompts ≥ 200k tokens starting March 1, 2027.",
             "prompts-upto-200k-tokens", "prompts-atleast-200k-tokens"),
            ("$2.00, prompts < 200k tokens\n$4.00, prompts >= 200k tokens starting March 1, 2027.",
             "prompts-under-200k-tokens", "prompts-atleast-200k-tokens"),
        ):
            values = self.output_cell(lines)
            self.assertEqual(timeline(values, base + below), [Segment("2")])
            self.assertEqual(timeline(values, base + above), [Segment("4", "2027-03-01")])

    def test_google_differently_worded_lines_raise(self):
        for lines in (
            "$0.10 / $0.70\n$0.90 starting March 1, 2027.",     # a pair next to a single price
            "$2.00, prompts ⩽ 200k tokens\n$4.00, prompts ⩾ 200k tokens starting March 1, 2027.",
        ):
            with self.assertRaisesRegex(Exception, "differently worded"):
                self.output_cell(lines)
        # Spacing, plain punctuation and a leading "and" are not wording.
        values = self.output_cell("$2.00, prompts upto 200k\n"
                                  "and $3.00  prompts upto 200k starting March 1, 2027.")
        self.assertEqual(timeline(values, "model-one/batch/output-price/paid/prompts-upto-200k"),
                         [Segment("2", None, "2027-02-28"), Segment("3", "2027-03-01")])

    def test_google_unread_dates_raise(self):
        """These used to pass as a new undated price with the date in its
        key ("…/starting-jan-1-2027"), or put every price on the line in the future."""
        for lines in (
            "$0.30\n$0.50 starting March 1st, 2027.",
            "$0.30\n$0.50 starting 1 March 2027.",
            "$0.30\n$0.50 effective march 1, 2027.",
            "$0.30 / $0.50 starting March 1, 2027.",                 # several prices, one date
            "Free of charge through February 28, 2027.\n$0.50 starting March 1, 2027.",
        ):
            with self.subTest(lines=lines), self.assertRaisesRegex(Exception, "date"):
                self.output_cell(lines)
        # An undated note next to a price is still left out, and a lower-case month is read.
        values = self.output_cell("$0.30\n$0.50 starting march 1, 2027.\n"
                                  "Implicit caching only (explicit caching is not supported).")
        self.assertEqual(timeline(values, "model-one/batch/output-price/paid/price"),
                         [Segment("0.3", None, "2027-02-28"), Segment("0.5", "2027-03-01")])
        # An abbreviated month is read here too, as in parse_timeline.
        values = self.output_cell("$0.30\n$0.50 starting Jan 1, 2027.")
        self.assertEqual(timeline(values, "model-one/batch/output-price/paid/price"),
                         [Segment("0.3", None, "2026-12-31"), Segment("0.5", "2027-01-01")])

    def test_changed_structure_raises(self):
        other = GOOGLE.replace("Free Tier", "Hobby Tier")
        with self.assertRaises(Exception):
            run(google_pricing, f"<pre>{escape(other)}</pre>")


def island(component, props):
    def encode(value):
        if isinstance(value, list):
            return [1, [encode(v) for v in value]]
        if isinstance(value, dict):
            return [0, {k: encode(v) for k, v in value.items()}]
        return [0, value]
    data = json.dumps({k: encode(v) for k, v in props.items()})
    return (f'<astro-island component-url="/_astro/{component}.x.js" '
            f'props="{escape(data)}"></astro-island>')


def openai_body(table_input="$2.00", row=("model-x", 2, 0.5, 8)):
    body = ""
    for tier in ("standard", "fast", "ultrafast", "batch"):
        body += island("pricing", {"tier": tier, "rows": [list(row)]})
        body += (f"<astro-island><table><tr><th></th><th>Prompt caching</th></tr><tr><th>Model</th>"
                 f"<th>Input</th><th>30m write</th></tr><tr><td>model-x</td>"
                 f"<td>Short {table_input} Long $4.00</td><td>Short $3.00 Long $6.00</td>"
                 f"</tr></table></astro-island>")
    body += island("SwitcherSelector", {"id": "ft-pricing",
                                        "options": [{"value": "standard"}, {"value": "batch"}]})
    for tier, price in zip(("standard", "batch"), (3, 1.5)):
        body += f'<div data-content-switcher-pane="true" data-value="{tier}">' + island("pricing", {
            "expandedQueryParam": "ft-pricing-expanded",
            "headings": ["Model", "Training", "Input"], "rows": [["model-y", 25, price]]}) + "</div>"
    return body


class NoticesTest(unittest.TestCase):
    def test_notice_key_collision(self):
        """The key is the slug's first 80 characters. The saved OpenAI page has two
        such notices; the later one used to replace the earlier."""
        short = ("Regional processing endpoints are charged a 10% uplift for models released on or "
                 "after March 5, 2026.")
        long = short + " For standalone endpoints, rates are 10% above the global rates."
        base = common.notices([short])[0].key
        self.assertEqual(common.notices([long])[0].key, base)     # they collide
        for paragraphs, expected in (
            ([long, short, long, short], [(base, long), (base + "-2", short)]),
            ([short, long], [(base, short), (base + "-2", long)]),        # page order
            ([short, short], [(base, short)]),                          # one notice, repeated
            ([short, long, long + " More."],
             [(base, short), (base + "-2", long), (base + "-3", long + " More.")]),
        ):
            found = common.notices(paragraphs)
            self.assertEqual([(v.key, v.timeline[0].value) for v in found], expected)

    def test_extended_notice_without_a_readable_date(self):
        """A promotion extended in words this file cannot date used to disappear, so its
        old end date was recorded on 2027-01-01 as if it had ended."""
        text = ("For Model X for Law, Model Y for Law, and the Healthcare model configurations "
                "listed here, promotional pricing is available at least through December 31, 2026.")
        (before,) = common.notices([text])
        self.assertEqual(before.timeline, [Segment(text, None, "2026-12-31")])
        for extended in ("at least through January 2027", "through the end of January 2027",
                         "until further notice", "through 31 January 2027",
                         "through 2027-01-31"):
            paragraph = text.replace("at least through December 31, 2026", extended)
            (after,) = common.notices([paragraph])
            self.assertEqual((after.key, after.timeline), (before.key, [Segment(paragraph)]))
        # A date it can read still bounds the notice; other undated text is no notice.
        (dated,) = common.notices([text.replace("December 31, 2026", "January 31, 2027")])
        self.assertEqual(dated.timeline[0].until, "2027-01-31")
        self.assertEqual(common.notices(["Pricing is per 1M tokens until further notice."]), [])
        self.assertEqual(len(common.notices(["Promotional Ultra pricing ends in spring."])), 1)

    def test_extended_promotion_in_other_words(self):
        """The notice stays a value when the vendor extends it in other words, and its end is
        the latest one it states: the first is often the old one."""
        for text in ("The promotion for Model X for Law continues in the new year.",
                     "The discounted rates for Model X for Law stay in place for now.",
                     "Introductory rates for Model X for Law are available until further notice."):
            (notice,) = common.notices([text])
            self.assertEqual(notice.timeline, [Segment(text)])
        for text in ("The promotion that ran through December 31, 2026 is extended through "
                     "January 31, 2027.",
                     "Promotional pricing ends January 31, 2027, not as planned through "
                     "December 31, 2026."):
            (notice,) = common.notices([text])
            self.assertEqual(notice.timeline, [Segment(text, None, "2027-01-31")])


class OpenAITest(unittest.TestCase):
    def test_islands_and_tables(self):
        values = run(openai_pricing, openai_body())
        self.assertEqual(timeline(values, "flagship/batch/model-x/output"), [Segment("8")])
        self.assertEqual(timeline(values, "flagship/fast/model-x/input-long"), [Segment("4")])
        self.assertEqual(timeline(values, "fine-tuning/standard/model-y/input"), [Segment("3")])
        self.assertEqual(timeline(values, "fine-tuning/batch/model-y/input"), [Segment("1.5")])

    def test_openai_small_and_large_numbers(self):
        """json.dumps writes these as 5e-05 and 1e+16. repr() kept that form, which is not
        a price, so the value silently became text and a move across 0.0001 was labelled
        VALUE_CHANGED, not PRICE_DECREASE."""
        values = run(openai_pricing, openai_body(row=("model-x", 2, 0.00005, 1e16)))
        for key, expected in (("flagship/batch/model-x/cached-input", "0.00005"),
                              ("flagship/batch/model-x/output", "10000000000000000"),
                              ("flagship/batch/model-x/input", "2")):
            self.assertEqual((values[key].kind, timeline(values, key)),
                             ("price", [Segment(expected)]), key)

    def test_openai_cell_with_a_date_or_unknown_unit_raises(self):
        """One amount used to be read and the rest of the cell ignored: a stated date was
        lost, and a price per 1K tokens was stored as one per 1M."""
        def cell(text):
            return run(openai_pricing, openai_body(row=("model-x", 2, 0.5, text)))

        for text in ("$0.05 / minute through January 31, 2027",
                     "$0.06 / minute starting February 1, 2027", "$0.06 from Feb 2027",
                     "$32 / 1K tokens", "$0.10 / hour", "$0.10 / second", "$0.10 per call"):
            with self.assertRaises(Exception, msg=text):
                cell(text)
        key = "flagship/standard/model-x/output"
        for text, unit in (("$8", "per_1m_tokens"), ("$0.05 / minute", "per_minute"),
                           ("$15 / 1M characters", "per_1m_characters")):
            self.assertEqual(cell(text)[key].unit, unit)
        self.assertEqual(timeline(cell("Free"), key), [Segment("Free")])

    def test_disagreement_raises(self):
        with self.assertRaises(Exception):
            run(openai_pricing, openai_body(table_input="$2.50"))

    def test_pane_must_match_option_order(self):
        body = openai_body()
        for bad in (body.replace('data-value="batch"', 'data-value="flex"'),
                    body.replace(' data-value="batch"', ""),
                    body.replace("ft-pricing-expanded", "new-switch-expanded")):
            with self.assertRaises(Exception):
                run(openai_pricing, bad)


# (rule file version, values, root) of the saved pages: any change in output needs a new
# EXTRACTOR_VERSION (SPEC 6.1), and then new numbers here.
SAVED = {
    "google-pricing-20261220T213256Z": (
        "google-1", 921, "60e5f3c6cdc0cee6aaa24ba4ab9b9eded08e36d1bfbd7cdb79e7932848befd0e"),
    "openai-pricing-20261220T215201Z": (
        "openai-2", 694, "132734a28a9d0ded409dc5f8a54b697f404a7b5454489f538860c1179c19deeb"),
}


class RealPageTest(unittest.TestCase):
    """Every dollar amount on a saved page must appear among the extracted values."""

    def bodies(self, vendor):
        root = os.environ.get("SILENTFLATE_REAL_FIXTURES")
        found = sorted(Path(root).glob(vendor + "*/body.html")) if root else []
        if not found:
            self.skipTest("no saved real page")
        return [path.read_text(encoding="utf-8") for path in found]

    def amounts(self, values):
        return Counter(Decimal(s.value) for v in values.values() if v.kind == "price"
                       for s in v.timeline)

    def test_google(self):
        for body in self.bodies("google"):
            markup = "".join(re.findall(r"<table>.*?</table>", "".join(pre_blocks(body)), re.S))
            on_page = Counter(Decimal(a.replace(",", "")) for a in AMOUNT.findall(markup))
            self.assertEqual(self.amounts(run(google_pricing, body)), on_page)

    def test_saved_output_is_pinned(self):
        root = os.environ.get("SILENTFLATE_REAL_FIXTURES")
        found = [name for name in SAVED if root and (Path(root) / name / "body.html").is_file()]
        if not found:
            self.skipTest("no saved real page")
        for name in found:
            module = google_pricing if name.startswith("google") else openai_pricing
            values = run(module, (Path(root) / name / "body.html").read_text(encoding="utf-8"))
            page_id = name.rpartition("-")[0]
            self.assertEqual((module.EXTRACTOR_VERSION, len(values),
                              tree_of(page_id, values, frozenset()).root), SAVED[name], name)

    def test_openai_tier_from_pane(self):
        opening = re.compile(r'<div data-content-switcher-pane="true" data-value="([a-z]+)"')
        for body in self.bodies("openai"):
            names = [m.group(1) for m in opening.finditer(body)]
            self.assertIn("batch", names)
            order = iter(reversed(names))
            swapped = opening.sub(
                lambda m: m.group(0).replace(f'"{m.group(1)}"', f'"{next(order)}"'), body)
            self.assertNotEqual(swapped, body)
            with self.assertRaises(Exception):
                run(openai_pricing, swapped)

    def test_openai(self):
        for body in self.bodies("openai"):
            on_page = []

            def walk(node):
                if isinstance(node, dict):
                    node = list(node.values())
                if isinstance(node, list):
                    for item in node:
                        walk(item)
                elif isinstance(node, (int, float)) and not isinstance(node, bool):
                    on_page.append(Decimal(repr(node)))
                elif isinstance(node, str):
                    on_page.extend(Decimal(a.replace(",", "")) for a in AMOUNT.findall(node))

            for props in astro_props(body, r"/pricing\."):
                walk([props.get("rows"), props.get("groups")])
            walk(tables(body))
            self.assertEqual(set(on_page) - set(self.amounts(run(openai_pricing, body))), set())


if __name__ == "__main__":
    unittest.main()
