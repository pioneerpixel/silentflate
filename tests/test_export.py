import dataclasses
import json
import os
import subprocess
import types
import unittest
from unittest import mock

import demo_extractor
from extractors import google_pricing
from silentflate.canon import canonical_json
from silentflate.export import GitPublisher, PublishError, merge_items, run_export, source_of
from silentflate.merkle import leaf_hash
from silentflate.model import FetchResult, Segment, Value, change_id
from silentflate.pipeline import key_tiers, load_snapshot, page_credits, page_sources, verify
from silentflate.records import carried_values, load_value, walk_edits
from silentflate.textsafe import dumps

from fakes import Harness, PAGE_URL, fake_zone, fixture, page
from test_archive import FakeArchive, link

DEARER = fixture("pricing.html").replace("$3.00", "$3.50")
LINE = "$0.75 through December 31, 2026. / $1.50 starting January 1, 2027."
NOTICE = "NOTICE: The Law model is available until December 31, 2026."


def with_notice(text):
    """The fixture with a dated notice (read by the demo rule file; dates in UTC)."""
    return fixture("pricing.html").replace(
        "All dates are in Pacific time.", "All dates are in Pacific time.\n\n" + text)


FIELDS = {"id", "vendor", "page_id", "source_url", "key", "label", "kind", "unit", "currency",
          "before", "after", "direction", "effective_date", "tz", "boundary_basis", "status",
          "evidence", "source", "tiers"}


class ExportTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)

    def read(self, name):
        return json.loads((self.h.config.export_dir / name).read_bytes())

    def export(self, publisher=None):
        return run_export(self.h.db, self.h.config, self.h.clock, publisher, resolve=fake_zone,
                          sources=page_sources(self.h.deps),
                          tiers=lambda page, key: key_tiers(self.h.deps, page, key),
                          credits=lambda page: page_credits(self.h.deps, page))

    def test_deadlines(self):
        h = self.h
        h.run(page())
        document = self.read("deadlines.json")
        self.assertEqual(document["schema"], "silentflate.deadlines/1")
        self.assertEqual(document["as_of"], "2026-12-20T13:00:00Z")
        item = document["items"][0]
        self.assertEqual(set(item), FIELDS)
        self.assertEqual(
            (item["id"], item["before"], item["after"], item["direction"], item["status"]),
            ("demo:alpha-flash/input:2027-01-01", "0.75", "1.5", "increase", "upcoming"))
        self.assertEqual((item["source_url"], item["tz"], item["boundary_basis"]),
                         (PAGE_URL, "America/Los_Angeles", "America/Los_Angeles"))
        self.assertEqual(set(item["evidence"]), {"raw_sha256", "fetched_at", "archive_url"})
        self.assertEqual(item["tiers"], {"service": "standard"})
        # The section and the row as the page states them, for the site's preview.
        self.assertEqual(item["source"], {
            "url": PAGE_URL + "#alpha-flash", "heading": "Alpha Flash",
            "cells": [["Item", ["Input"]], ["Paid tier, per 1M tokens in USD",
                      ["$0.75 through December 31, 2026. / $1.50 starting January 1, 2027."]]]})
        raw = (h.config.export_dir / "deadlines.json").read_bytes()
        self.assertTrue(raw.endswith(b"}\n"))
        self.assertIn(b'\n  "as_of"', raw)

    def test_page_status_is_published(self):
        """A page that can no longer be read keeps its deadlines, so the file must say so
        (SPEC 12.3)."""
        h = self.h
        ok = {"page_id": "demo", "vendor": "example", "source_url": PAGE_URL, "status": "OK",
              "last_read_at": None}
        h.run(page())                                     # 13:00
        self.assertEqual(self.read("deadlines.json")["pages"], [ok])
        path = h.config.export_dir / "deadlines.json"
        clean = path.read_bytes()
        h.run(page("no", status=403))                     # one failure is not published
        self.assertEqual(path.read_bytes(), clean)
        h.run(page(), hours=1)                            # 15:00
        redesign = fixture("redesign.html")
        h.run(page(redesign), page(redesign))
        unread = {**ok, "status": "BROKEN", "last_read_at": "2026-12-20T15:00:00Z"}
        self.assertEqual(self.read("deadlines.json")["pages"], [unread])
        broken = path.read_bytes()
        h.run(page(redesign))                             # still broken: the same bytes
        self.assertEqual(path.read_bytes(), broken)
        h.run(page())
        self.assertEqual(path.read_bytes(), clean)
        for _ in range(3):
            h.run(page("no", status=403))
        self.assertEqual(self.read("deadlines.json")["pages"][0]["status"], "DEGRADED")

    def test_status_file(self):
        """When each page was last read, so that a quiet week does not look like a box that has
        stopped (SPEC 12.3). It goes out with every change, and else every 6 hours."""
        h = Harness(self, export={"git": {"enabled": True, "repo_path": "unused"}})
        self.h, path = h, h.config.export_dir / "status.json"
        demo = {"page_id": "demo", "vendor": "example", "source_url": PAGE_URL, "status": "OK"}

        def status(written_at, last_read_at, **changed):
            return {"schema": "silentflate.status/1", "written_at": written_at,
                    "pages": [{**demo, "last_read_at": last_read_at, **changed}]}

        h.run(page())                                     # 13:00, the baseline
        first = status("2026-12-20T13:00:00Z", "2026-12-20T13:00:00Z")
        self.assertEqual(self.read("status.json"), first)
        data = self.read("deadlines.json")
        for _ in range(5):                                # 18:00: read, but not reported yet
            h.run(page())
        self.assertEqual((self.read("status.json"), len(h.publisher.published)), (first, 1))
        h.run(page())                                     # 19:00
        self.assertEqual(self.read("status.json"),
                         status("2026-12-20T19:00:00Z", "2026-12-20T19:00:00Z"))
        self.assertEqual(self.read("deadlines.json"), data)      # as_of stands still
        self.assertEqual(len(h.publisher.published), 2)
        self.assertEqual(h.publisher.published[-1]["status.json"], path.read_bytes())

        # A change takes the new time with it, and the 6 hours start again.
        h.run(page(DEARER), page(DEARER))                 # 20:00
        self.assertEqual(self.read("status.json")["written_at"], "2026-12-20T20:00:00Z")
        for _ in range(5):
            h.run(page(DEARER))
        self.assertEqual(len(h.publisher.published), 3)

        # A run that reads nothing does not move the time of the last read.
        h.run(page("no", status=403))                     # 02:00
        self.assertEqual(self.read("status.json"),
                         status("2026-12-21T02:00:00Z", "2026-12-21T01:00:00Z"))
        self.assertEqual(len(h.publisher.published), 4)

        # A report that did not get out goes out as it was: with a new time, each run of an
        # outage would leave one more commit in the clone.
        h.clock.advance(hours=5)
        h.publisher.failures += [PublishError("down")] * 2
        with self.assertLogs("silentflate", "ERROR"):
            self.assertEqual(h.run(page(DEARER)), 1)      # 08:00
            self.assertEqual(h.run(page(DEARER)), 1)
        self.assertEqual(h.run(page(DEARER)), 0)          # 10:00
        self.assertEqual(len(h.publisher.published), 5)
        self.assertEqual(json.loads(h.publisher.published[-1]["status.json"]),
                         status("2026-12-21T08:00:00Z", "2026-12-21T08:00:00Z"))

        # A file that is damaged, or from a clock that was ahead, is written again.
        for content in (b"{", b"[]", b'{"written_at": 5}',
                        b'{"written_at": "2027-06-01T00:00:00Z"}'):
            path.write_bytes(content)
            h.run(page(DEARER))
            self.assertEqual(self.read("status.json")["schema"], "silentflate.status/1", content)

    def test_status_file_of_a_paused_page(self):
        """Its time stands still, while the report as such goes on."""
        h = self.h
        h.run(page())                                     # 13:00
        paused = dataclasses.replace(h.config.pages[0], state="paused")
        h.deps.config = self.h.config = dataclasses.replace(h.config, pages=(paused,))
        h.run(hours=48)
        report = self.read("status.json")
        self.assertEqual(report["written_at"], "2026-12-22T13:00:00Z")
        self.assertEqual([(p["status"], p["last_read_at"]) for p in report["pages"]],
                         [("PAUSED", "2026-12-20T13:00:00Z")])

    def test_tiers_in_changes_and_webhooks(self):
        h = self.h
        h.run(page())
        h.run(page(DEARER), page(DEARER))                 # alpha-flash/output: 3.00 -> 3.50
        (change,) = self.read("changes.json")["changes"]
        self.assertEqual((change["key"], change["tiers"]),
                         ("alpha-flash/output", {"service": "standard"}))
        (payload,) = [json.loads(r["payload"]) for r in h.rows("SELECT * FROM outbox")]
        self.assertEqual(payload["data"]["tiers"], {"service": "standard"})
        # A rule file without tiers(), or one that fails, gives {} and changes nothing else.
        broken = types.SimpleNamespace(tiers=lambda key: 1 / 0)
        h.deps.load_rules = lambda name: broken
        self.assertEqual(key_tiers(h.deps, h.config.pages[0], "alpha-flash/output"), {})
        h.deps.load_rules = lambda name: types.SimpleNamespace()
        self.assertEqual(key_tiers(h.deps, h.config.pages[0], "alpha-flash/output"), {})

    def test_credits_in_both_files(self):
        """The credit that a page's licence asks for goes with its data, also when a file is
        used without the site. It is no change of the data, so `as_of` stands still."""
        h, names = self.h, ("changes.json", "deadlines.json")
        h.run(page())
        before = {name: self.read(name) for name in names}
        self.assertEqual([before[name]["credits"] for name in names], [{}, {}])
        link = "https://example.test/#credits"
        rules = types.SimpleNamespace(**vars(demo_extractor), CREDITS=link)
        h.deps.load_rules = lambda name: rules
        h.run(page())
        for name in names:
            self.assertEqual(self.read(name), {**before[name], "credits": {"demo": link}})
        self.assertEqual(self.export(), [])                    # as the run wrote them
        self.assertEqual(google_pricing.CREDITS, "https://silentflate.pages.dev/#credits")
        # A malformed one is left out; a rule file that does not load stops nothing.
        rules.CREDITS = ["x"]
        self.assertIsNone(page_credits(h.deps, h.config.pages[0]))
        h.deps.load_rules = lambda name: 1 / 0
        self.assertIsNone(page_credits(h.deps, h.config.pages[0]))

    def test_source_links(self):
        page = types.SimpleNamespace(url=PAGE_URL)
        notice = Value("notices/x", "text", None, None, None,
                       (Segment("Starting March 1, Ultra-fast `costs` 6× the rate"),))
        self.assertEqual(source_of(page, notice, notice.timeline[0].value, {}), {
            "url": PAGE_URL + "#:~:text=Starting%20March%201%2C%20Ultra%2Dfast%20costs%206%C3%97"
                              "%20the%20rate",
            "heading": None, "cells": None})
        price = Value("a/b/c", "price", "u", "USD", None, (Segment("1"),))
        self.assertEqual(source_of(page, price, "1", {}),
                         {"url": PAGE_URL, "heading": None, "cells": None})
        # A key prefix ends at a "/": "a/b" is not where "a/bc/d" is stated.
        other = Value("a/bc/d", "price", "u", "USD", None, (Segment("1"),))
        self.assertEqual(source_of(page, other, "1", {"a/b": {"anchor": "b"}})["url"], PAGE_URL)
        # Only words that are on the page as such: up to a joined line break or a quote.
        for text, fragment in (("Input rates; No extra fee", "Input%20rates"),
                               ("You can't submit jobs", "You")):
            self.assertEqual(source_of(page, notice, text, {})["url"],
                             PAGE_URL + "#:~:text=" + fragment)
        self.assertEqual(source_of(page, notice, "'Quoted' first", {})["url"], PAGE_URL)
        found = {"a": {"anchor": "a", "heading": "A", "cells": []},
                 "a/b": {"anchor": None, "heading": "A, b", "cells": [["x", ["y"]]]}}
        self.assertEqual(source_of(page, price, "1", found),      # the longest prefix wins
                         {"url": PAGE_URL, "heading": "A, b", "cells": [["x", ["y"]]]})

    def test_failing_sources_keep_the_export(self):
        h = self.h

        def broken(body):
            raise RuntimeError("layout changed")

        rules = types.SimpleNamespace(**{k: getattr(demo_extractor, k) for k in (
            "EXTRACTOR_VERSION", "MIN_VALUES", "VOLATILE_KEYS", "extract")}, sources=broken)
        h.deps.load_rules = lambda name: rules
        h.run(page())
        item = self.read("deadlines.json")["items"][0]
        self.assertEqual(item["source"], {"url": PAGE_URL, "heading": None, "cells": None})

    def test_sorting_window_and_expiry(self):
        body = fixture("pricing.html").replace(
            "$2.50", "$2.50 through March 1, 2027.").replace(
            "$10.00", "$9 through January 1, 2026. / $10 starting January 2, 2026.")
        self.h.run(page(body))
        items = self.read("deadlines.json")["items"]
        self.assertEqual([(i["effective_date"], i["key"]) for i in items],
                         [("2027-01-01", "alpha-flash/input"), ("2027-03-02", "beta-pro/input")])
        self.assertEqual((items[1]["before"], items[1]["after"], items[1]["direction"]),
                         ("2.5", None, None))

    def test_deadline_survives_tidy(self):
        h = self.h
        h.run(page())
        baseline = self.read("deadlines.json")["items"][0]
        h.clock.set("2027-01-01T08:00:00+00:00")     # 2027-01-01 01:00 Pacific
        h.run(page())                                # the schedule change
        tidied = fixture("pricing.html").replace(
            "$0.75 through December 31, 2026. / $1.50 starting January 1, 2027.", "$1.50")
        h.run(page(tidied), page(tidied))
        self.assertEqual(
            [(r["cause"], r["label"]) for r in h.rows("SELECT * FROM changes ORDER BY rowid")],
            [("schedule", "PRICE_INCREASE"), ("page_edit", "SCHEDULE_TIDIED")])

        def check():
            items = self.read("deadlines.json")["items"]
            self.assertEqual([i["id"] for i in items], [baseline["id"]])
            item = items[0]
            self.assertEqual(set(item), FIELDS)
            self.assertEqual((item["before"], item["after"], item["direction"], item["status"]),
                             ("0.75", "1.5", "increase", "in_effect"))
            self.assertEqual(item["evidence"], baseline["evidence"])

        check()
        h.run(page(tidied), hours=24 * 89)
        check()
        h.run(page(tidied), hours=24 * 2)
        self.assertEqual(self.read("deadlines.json")["items"], [])

    def test_early_tidy(self):
        """SPEC 10.3: a tidy before the boundary that only brings the scheduled value
        forward is a tidy; the old line stays in force until the boundary, which fires as
        usual, and the deadline stays exported throughout."""
        line = "$0.75 through December 31, 2026. / $1.50 starting January 1, 2027."
        steps = {
            "undated": ["$1.50"],
            "dated": ["$1.50 starting January 1, 2027."],
            "both in turn": ["$1.50 starting January 1, 2027.", "$1.50"],
        }
        for name, tidies in steps.items():
            with self.subTest(name):
                h = Harness(self)

                def deadline(status, h=h):
                    items = json.loads(
                        (h.config.export_dir / "deadlines.json").read_bytes())["items"]
                    self.assertEqual([i["id"] for i in items], [stated["id"]])
                    item = items[0]
                    self.assertEqual(
                        (item["before"], item["after"], item["direction"], item["status"]),
                        ("0.75", "1.5", "increase", status))
                    self.assertEqual({k: item["evidence"][k] for k in stated_evidence},
                                     stated_evidence)

                h.run(page(etag='"0"'))
                original = h.state()["baseline_snapshot_id"]
                stated = json.loads(
                    (h.config.export_dir / "deadlines.json").read_bytes())["items"][0]
                stated_evidence = {k: stated["evidence"][k] for k in ("raw_sha256",
                                                                      "fetched_at")}
                # Fetched at 2027-01-01T00:00Z, 16:00 on December 31 in the page's zone.
                h.clock.set("2026-12-31T23:00:00+00:00")
                for number, tidy in enumerate(tidies, 1):
                    body = fixture("pricing.html").replace(line, tidy)
                    h.run(page(body, etag=f'"{number}"'), page(body, etag=f'"{number}"'))
                    deadline("upcoming")
                edits = h.rows("SELECT * FROM changes ORDER BY rowid")
                self.assertEqual([(r["cause"], r["label"], r["key"]) for r in edits],
                                 [("page_edit", "SCHEDULE_TIDIED", "alpha-flash/input")]
                                 * len(tidies))
                self.assertEqual(edits[0]["effective_at"], "2027-01-01T00:00:00Z")

                h.clock.set("2027-01-01T09:00:00+00:00")
                h.run(page("", status=304))                     # 10:00Z, 02:00 Pacific
                h.run(page("", status=304))                     # no second record
                rows = h.rows("SELECT * FROM changes WHERE cause = 'schedule'")
                self.assertEqual(len(rows), 1)
                change = rows[0]
                self.assertEqual((change["label"], change["effective_at"]),
                                 ("PRICE_INCREASE", "2027-01-01T08:00:00Z"))
                self.assertEqual(json.loads(change["before_segment_json"])["value"], "0.75")
                self.assertEqual(json.loads(change["after_segment_json"])["value"], "1.5")
                self.assertEqual((change["before_snapshot_id"], change["after_snapshot_id"]),
                                 (original, h.state()["baseline_snapshot_id"]))
                self.assertEqual(h.events(), ["value.changed"] * (len(tidies) + 1))
                deadline("in_effect")
                self.assertEqual(verify(h.deps)[0], [])
                # A value that changed without a page edit (an extractor update) no longer
                # holds what the tidy left, so nothing is carried for it.
                values = load_snapshot(h.db, h.state()["baseline_snapshot_id"]).values
                key = "alpha-flash/input"
                self.assertEqual(list(carried_values(h.db, "demo", values, fake_zone)), [key])
                moved = {key: dataclasses.replace(values[key], unit="per 1K tokens")}
                self.assertEqual(carried_values(h.db, "demo", moved, fake_zone), {})

    def test_brought_forward_without_the_old_line(self):
        """The increase is recorded on the new day, and the deadline cites the page that
        states that day, not the one with the old date."""
        h = self.h
        h.run(page(etag='"0"'))
        sooner = page(fixture("pricing.html").replace(LINE, "$1.50 starting December 28, 2026."),
                      etag='"1"')
        h.run(sooner, sooner)
        (item,) = self.read("deadlines.json")["items"]
        self.assertEqual((item["effective_date"], item["before"], item["after"], item["status"]),
                         ("2026-12-28", "0.75", "1.5", "upcoming"))
        baseline = load_snapshot(h.db, h.state()["baseline_snapshot_id"])
        self.assertEqual(item["evidence"]["raw_sha256"], baseline.raw_sha256)
        self.assertIn(["$1.50 starting December 28, 2026."],
                      [cell for _, cell in item["source"]["cells"]])
        for day in ("2026-12-28", "2027-01-01", "2027-01-02"):
            h.clock.set(day + "T09:00:00+00:00")
            h.run(page("", status=304))
        self.assertEqual(
            [(r["cause"], r["label"], r["effective_at"])
             for r in h.rows("SELECT * FROM changes ORDER BY rowid")][1:],
            [("schedule", "PRICE_INCREASE", "2026-12-28T08:00:00Z")])
        self.assertEqual(verify(h.deps)[0], [])

    def moved_on(self, *cells):
        """The deadline and the schedule records for alpha-flash/input after the page showed
        each cell on a later day of December, only the new price with a date or without."""
        self.h = h = Harness(self)
        bodies = [page()] + [page(fixture("pricing.html").replace(LINE, c)) for c in cells]
        h.run(bodies[0])
        for body in bodies[1:]:
            h.run(body, body, hours=24)
        (item,) = self.read("deadlines.json")["items"]
        for day in ("2026-12-29", "2027-01-01", "2027-02-01"):
            h.clock.set(day + "T09:00:00+00:00")
            h.run(bodies[-1])
        self.assertEqual(verify(h.deps)[0], [])
        return item, [(r["label"], r["effective_at"], r["before_snapshot_id"]) for r in h.rows(
            "SELECT * FROM changes WHERE cause = 'schedule' ORDER BY rowid")]

    def test_date_moved_more_than_once(self):
        """Each time only the new price is left on the page. The old price applies until the
        last date it stated, and the deadline and the record cite the page that stated it."""
        sooner, later = ("$1.50 starting December 29, 2026.", "$1.50 starting February 1, 2027.")
        back = "$1.50 starting January 1, 2027."
        for cells, day, stated_by in (
                ((sooner,), "2026-12-29", 1), ((later,), "2027-02-01", 1),
                ((sooner, "$1.50"), "2026-12-29", 1), ((later, "$1.50"), "2027-02-01", 1),
                ((sooner, back), "2027-01-01", 2), ((later, sooner), "2026-12-29", 2)):
            with self.subTest(cells):
                item, records = self.moved_on(*cells)
                self.assertEqual(
                    (item["effective_date"], item["before"], item["after"], item["direction"]),
                    (day, "0.75", "1.5", "increase"))
                snapshots = self.h.rows(
                    "SELECT snapshot_id, raw_sha256 FROM snapshots ORDER BY rowid")
                self.assertEqual(records, [("PRICE_INCREASE", day + "T08:00:00Z",
                                            snapshots[stated_by]["snapshot_id"])])
                self.assertEqual(item["evidence"]["raw_sha256"],
                                 snapshots[stated_by]["raw_sha256"])

    def after_the_date(self, *cells):
        """The items for alpha-flash/input when the page keeps LINE until the date has passed
        and then shows each cell in turn: [(date, before, after, direction, status)]."""
        self.h = h = Harness(self)
        h.run(page())
        h.clock.set("2027-01-01T08:00:00+00:00")
        h.run(page())
        for cell in cells:
            body = page(fixture("pricing.html").replace(LINE, cell))
            h.run(body, body)
        self.assertEqual(verify(h.deps)[0], [])
        return self.items()

    def items(self):
        return [tuple(i[f] for f in ("effective_date", "before", "after", "direction", "status"))
                for i in self.read("deadlines.json")["items"]]

    def test_expired_line_removed_after_the_date(self):
        """The page keeps only the new price with its date. The deadline then lost the old
        price and with it the increase, though the record of January 1 has both."""
        stated = [("2027-01-01", "0.75", "1.5", "increase", "in_effect")]
        self.assertEqual(self.after_the_date(), stated)
        self.assertEqual(self.after_the_date("$1.50 starting January 1, 2027."), stated)
        self.assertEqual(self.after_the_date("$1.50 starting January 1, 2027.", "$1.50"), stated)
        # Another price with that date is not what the record says.
        other = [("2027-01-01", None, "1.75", None, "in_effect")]
        self.assertEqual(self.after_the_date("$1.75 starting January 1, 2027."), other)
        (page_item,) = self.read("deadlines.json")["items"]
        record = {**page_item, "before": "0.75", "after": "1.5", "direction": "increase"}
        self.assertEqual(merge_items([page_item], [record], {page_item["key"]: "1.75"}),
                         [page_item])

    def test_tidied_deadline_cites_the_page_that_stated_it(self):
        """Once only the new price is left, today's page never stated the old one: the
        deadline keeps the body, its time and its public copy from before."""
        dated, plain = "$1.50 starting January 1, 2027.", "$1.50"
        for early, late in (((), (dated,)), ((), (dated, plain)), ((), (plain,)),
                            ((dated,), (plain,)), ((plain,), (dated,))):
            with self.subTest(early=early, late=late):
                self.h = h = Harness(self, archive={"enabled": True})
                h.deps.fetcher = copies = FakeArchive(h)
                h.clock.set("2026-12-31T10:00:00+00:00")
                stamp = copies.stamp()
                copies.held[stamp] = fixture("pricing.html")
                h.run(page())
                (stated,) = self.read("deadlines.json")["items"]
                self.assertEqual(stated["evidence"]["archive_url"], link(stamp))

                def show(cell):
                    body = page(fixture("pricing.html").replace(LINE, cell))
                    copies.replies = [FetchResult("", 404)] * 9   # no copy of the later page
                    h.run(body, body)
                    return body

                body = page()
                for cell in early:
                    body = show(cell)
                h.clock.set("2027-01-01T08:00:00+00:00")
                h.run(body)
                for cell in late:
                    show(cell)
                (item,) = self.read("deadlines.json")["items"]
                self.assertEqual(
                    (item["before"], item["after"], item["direction"], item["status"]),
                    ("0.75", "1.5", "increase", "in_effect"))
                self.assertEqual(item["evidence"], stated["evidence"])
                self.assertEqual(item["source"], {**stated["source"], "cells": None})
                self.assertEqual(verify(h.deps)[0], [])

    def test_item_without_an_old_value_keeps_its_preview(self):
        """A price or notice that only begins: today's page still states all of it, so a later
        edit elsewhere must not send the reader back to an older page."""
        h = self.h
        begins = with_notice("NOTICE: Starting December 28, 2026, caching costs more.").replace(
            LINE, "$1.50 starting December 28, 2026.")
        h.run(page(begins))
        h.clock.set("2026-12-29T09:00:00+00:00")
        h.run(page(begins))
        self.assertEqual(h.count("changes"), 2)
        edited = begins.replace("$3.00", "$3.50")
        h.run(page(edited), page(edited))
        baseline = load_snapshot(h.db, h.state()["baseline_snapshot_id"])
        items = self.read("deadlines.json")["items"]
        self.assertEqual([(i["kind"], i["before"], i["evidence"]["raw_sha256"]) for i in items],
                         [("price", None, baseline.raw_sha256), ("text", None, baseline.raw_sha256)])
        self.assertIn(["$1.50 starting December 28, 2026."],
                      [cell for _, cell in items[0]["source"]["cells"]])

    def test_boundary_undone_after_it_passed(self):
        """A price rolled back, or a date postponed, after the date: the increase stayed
        "in effect" for 90 days. It stays in changes.json."""
        postponed = "$0.75 through January 31, 2027. / $1.50 starting February 1, 2027."
        for cells, expected in (
            (["$0.75"], []),
            (["$1.50", "$0.75"], []),
            ([postponed], [("2027-02-01", "0.75", "1.5", "increase", "upcoming")]),
            (["$0.75 through January 3, 2027. / $1.50 starting January 4, 2027."],
             [("2027-01-04", "0.75", "1.5", "increase", "upcoming")]),
        ):
            with self.subTest(cells):
                self.assertEqual(self.after_the_date(*cells), expected)
                self.assertEqual([r["label"] for r in self.h.rows(
                    "SELECT label FROM changes WHERE cause = 'schedule'")], ["PRICE_INCREASE"])
        # It does not come back when the new date has passed, nor when the page is tidied then.
        self.after_the_date(postponed)
        self.h.clock.set("2027-02-01T09:00:00+00:00")
        self.h.run(page(fixture("pricing.html").replace(LINE, postponed)))
        moved = [("2027-02-01", "0.75", "1.5", "increase", "in_effect")]
        self.assertEqual(self.items(), moved)
        for cell in ("$1.50 starting February 1, 2027.", "$1.50"):
            body = page(fixture("pricing.html").replace(LINE, cell))
            self.h.run(body, body)
            self.assertEqual(self.items(), moved)
        # An early tidy of the next step leaves the present one in force.
        step = "$1.50 through January 14, 2027. / $2.00 starting January 15, 2027."
        first = ("2027-01-01", "0.75", "1.5", "increase", "in_effect")
        self.assertEqual(self.after_the_date(step, "$2.00"),
                         [first, ("2027-01-15", "1.5", "2", "increase", "upcoming")])
        # A later step does not undo an earlier one, also when only the last price is left;
        # a rollback to the first step leaves that one.
        second = ("2027-01-15", "1.5", "2", "increase", "in_effect")
        for last, expected in (("$2.00", [first, second]), ("$1.50", [first]), ("$0.75", [])):
            with self.subTest(last):
                self.after_the_date(step)
                self.h.clock.set("2027-01-15T09:00:00+00:00")
                unchanged = page(fixture("pricing.html").replace(LINE, step))
                self.h.run(unchanged)
                body = page(fixture("pricing.html").replace(LINE, last))
                self.h.run(body, body)
                self.assertEqual(self.items(), expected)

    def test_preview_matches_its_evidence(self):
        """The cells come from the page as it reads now. Under an item that cites an older
        copy they contradicted its date, so such an item has none."""
        h = self.h
        h.run(page())
        (stated,) = self.read("deadlines.json")["items"]
        self.assertIn([LINE], [cell for _, cell in stated["source"]["cells"]])
        tidied = page(fixture("pricing.html").replace(LINE, "$1.50"))
        h.clock.set("2026-12-31T12:00:00+00:00")
        h.run(tidied, tidied)
        for when in ("2026-12-31T14:00:00+00:00", "2027-01-01T09:00:00+00:00"):
            h.clock.set(when)
            h.run(tidied)
            (item,) = self.read("deadlines.json")["items"]
            self.assertEqual(item["evidence"], stated["evidence"])
            self.assertEqual(item["source"], {**stated["source"], "cells": None})
        # The same when the line goes only after the date.
        self.after_the_date("$1.50")
        (item,) = self.read("deadlines.json")["items"]
        self.assertIsNone(item["source"]["cells"])
        self.assertEqual(item["source"]["heading"], stated["source"]["heading"])

    def test_early_edit_to_another_value(self):
        """Not an early tidy: the page now gives a value the schedule never promised."""
        h = self.h
        h.run(page(etag='"0"'))
        h.clock.set("2026-12-31T23:00:00+00:00")
        body = fixture("pricing.html").replace(
            "$0.75 through December 31, 2026. / $1.50 starting January 1, 2027.", "$1.75")
        h.run(page(body, etag='"1"'), page(body, etag='"1"'))
        h.clock.set("2027-01-01T09:00:00+00:00")
        h.run(page("", status=304))
        self.assertEqual(
            [(r["cause"], r["label"], r["effective_at"])
             for r in h.rows("SELECT * FROM changes ORDER BY rowid")],
            [("page_edit", "PRICE_INCREASE", "2027-01-01T00:00:00Z")])
        self.assertEqual(self.read("deadlines.json")["items"], [])

    def _edits(self, cells):
        """Baseline, then each cell for alpha-flash/input in turn on 2026-12-31 (Pacific
        morning), then a run after the boundary (2027-01-01T08:00Z)."""
        h = self.h
        h.run(page(etag='"0"'))
        h.clock.set("2026-12-31T19:00:00+00:00")
        for number, cell in enumerate(cells, 1):
            body = fixture("pricing.html").replace(LINE, cell)
            h.run(page(body, etag=f'"{number}"'), page(body, etag=f'"{number}"'))
        h.clock.set("2027-01-01T09:00:00+00:00")
        h.run(page("", status=304))
        self.assertEqual(verify(h.deps)[0], [])
        return [(r["cause"], r["label"]) for r in h.rows("SELECT * FROM changes ORDER BY rowid")]

    def test_edit_after_early_tidy(self):
        """SPEC 10.3: after an early tidy the old line is in force until the boundary, and a
        later edit is labelled against it, not against the tidied page."""
        cases = {
            # Back to the original page: nothing in force changed, so no price alert; the
            # boundary still fires once.
            "reverted": ([LINE], [("page_edit", "SCHEDULE_TIDIED"),
                                  ("schedule", "PRICE_INCREASE")]),
            # 0.75 (in force) to 1.00 is an increase, though the tidied page said 1.50.
            "another price": (["$1.00"], [("page_edit", "PRICE_INCREASE")]),
            "after a dated tidy": (["$1.75"], [("page_edit", "PRICE_INCREASE")]),
        }
        for name, (later, expected) in cases.items():
            with self.subTest(name):
                self.h = Harness(self)
                first = "$1.50 starting January 1, 2027." if name == "after a dated tidy" \
                    else "$1.50"
                found = self._edits([first] + later)
                self.assertEqual(found, [("page_edit", "SCHEDULE_TIDIED")] + expected)
                events = [json.loads(r["payload"])["data"]["label"]
                          for r in self.h.rows("SELECT payload FROM outbox ORDER BY rowid")]
                self.assertNotIn("PRICE_DECREASE", events)
                self.assertNotIn("VALUE_CHANGED", events)

    def test_tidy_with_announcement(self):
        """SPEC 10.2 rule 3a: a tidy that also announces a later step keeps the old line in
        force and is labelled by rules 6-8, so the announcement alerts."""
        h = self.h
        found = self._edits(["$1.50 through June 30, 2027. / $2.00 starting July 1, 2027."])
        self.assertEqual(found, [("page_edit", "SCHEDULE_ANNOUNCED"),
                                 ("schedule", "PRICE_INCREASE")])
        self.assertEqual(
            [(i["effective_date"], i["before"], i["after"], i["status"])
             for i in self.read("deadlines.json")["items"]],
            [("2027-01-01", "0.75", "1.5", "in_effect"), ("2027-07-01", "1.5", "2", "upcoming")])
        h.clock.set("2027-07-01T09:00:00+00:00")
        h.run(page("", status=304))
        rows = h.rows("SELECT * FROM changes WHERE cause = 'schedule' ORDER BY rowid")
        self.assertEqual([(r["label"], r["effective_at"]) for r in rows],
                         [("PRICE_INCREASE", "2027-01-01T08:00:00Z"),
                          ("PRICE_INCREASE", "2027-07-01T08:00:00Z")])
        self.assertEqual(verify(h.deps)[0], [])

    def test_notice_ended_early(self):
        """SPEC 10.2 rule 3a: a dated notice removed before its end date is an early end. It
        stays in force until its date, which fires as usual, and its deadline stays."""
        h = self.h
        h.run(page(with_notice(NOTICE)))
        key = [i["key"] for i in self.read("deadlines.json")["items"]
               if i["key"].startswith("notices/")][0]

        def deadline():
            return [(i["effective_date"], i["before"], i["after"], i["status"])
                    for i in self.read("deadlines.json")["items"] if i["key"] == key]

        stated = deadline()
        self.assertEqual(stated, [("2027-01-01", NOTICE, None, "upcoming")])
        h.clock.set("2026-12-31T12:00:00+00:00")
        h.run(page(fixture("pricing.html")), page(fixture("pricing.html")))   # 13:00Z
        edit = h.rows("SELECT * FROM changes WHERE key = ?", (key,))
        self.assertEqual([(r["cause"], r["label"]) for r in edit],
                         [("page_edit", "SCHEDULE_TIDIED")])
        self.assertEqual(deadline(), stated)
        h.clock.set("2027-01-01T00:00:00+00:00")
        h.run(page(fixture("pricing.html")))                                  # 01:00Z
        h.run(page(fixture("pricing.html")))                                  # no second one
        rows = h.rows("SELECT * FROM changes WHERE key = ? AND cause = 'schedule'", (key,))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["label"], rows[0]["effective_at"], rows[0]["after_json"],
                          rows[0]["after_segment_json"]),
                         ("VALUE_CHANGED", "2027-01-01T00:00:00Z", None, None))
        self.assertEqual(rows[0]["before_snapshot_id"], edit[0]["before_snapshot_id"])
        self.assertEqual(deadline(), [("2027-01-01", NOTICE, None, "in_effect")])
        self.assertEqual(verify(h.deps)[0], [])

    def test_extended_promotion_does_not_end(self):
        h = self.h
        promo = ("NOTICE: For Model X for Law, Model Y for Law, and the Healthcare configurations "
                 "listed here, promotional pricing is available at least through "
                 "December 31, 2026.")
        extended = promo.replace("at least through December 31, 2026", "until further notice")
        h.run(page(with_notice(promo)))
        h.run(page(with_notice(extended)), page(with_notice(extended)))
        h.run(page(with_notice(extended)), hours=24 * 20)
        self.assertEqual(
            [(r["cause"], r["label"]) for r in h.rows(
                "SELECT * FROM changes WHERE key LIKE 'notices/%'")],
            [("page_edit", "VALUE_CHANGED")])
        self.assertEqual(verify(h.deps)[0], [])

    def test_reworded_notice_is_not_an_early_end(self):
        """A notice added in the same section may be the same one reworded or extended,
        so the old one is removed as before: no carried end, no boundary record."""
        h = self.h
        h.run(page(with_notice(NOTICE)))
        h.clock.set("2026-12-31T12:00:00+00:00")
        extended = with_notice("NOTICE: The Law model is available until March 31, 2027.")
        h.run(page(extended), page(extended))
        h.clock.set("2027-01-01T00:00:00+00:00")
        h.run(page(extended))
        self.assertEqual(sorted((r["cause"], r["label"]) for r in h.rows(
            "SELECT * FROM changes WHERE key LIKE 'notices/%'")),
            [("page_edit", "VALUE_ADDED"), ("page_edit", "VALUE_REMOVED")])
        self.assertEqual([i["effective_date"] for i in self.read("deadlines.json")["items"]
                          if i["key"].startswith("notices/")], ["2027-04-01"])
        self.assertEqual(verify(h.deps)[0], [])

    def test_malformed_sources_keep_the_export(self):
        key = "alpha-flash/input"
        for bad in ({key: "a row"}, {1: {}}, {key: {"anchor": 1}}, {key: {"heading": []}},
                    {key: {"cells": 5}}, {key: {"cells": [["x", [1]]]}}, {key: {"cells": ["xy"]}},
                    "no rows"):
            with self.subTest(str(bad)):
                h = Harness(self)
                good = {"beta-pro/input": {"anchor": "b", "heading": "B", "cells": None}}
                rules = types.SimpleNamespace(**{k: getattr(demo_extractor, k) for k in (
                    "EXTRACTOR_VERSION", "MIN_VALUES", "VOLATILE_KEYS", "extract")},
                    sources=lambda body: {**good, **bad} if isinstance(bad, dict) else bad)
                h.deps.load_rules = lambda name: rules
                with self.assertLogs("silentflate", "WARNING"):
                    self.assertEqual(h.run(page()), 0)
                    found = page_sources(h.deps)(h.config.pages[0])
                self.assertEqual(found, good if isinstance(bad, dict) else {})
                item = json.loads((h.config.export_dir / "deadlines.json").read_bytes())["items"][0]
                self.assertEqual(item["source"], {"url": PAGE_URL, "heading": None, "cells": None})

    def test_sources_follow_the_baseline(self):
        h = self.h
        h.run(page())
        h.run(page(DEARER), page(DEARER))
        found = page_sources(h.deps)(h.config.pages[0])
        self.assertEqual(found["alpha-flash/output"]["cells"][1][1], ["$3.50"])

    def test_verify_checks_schedule_rows(self):
        """SPEC 13: a schedule record must be one that the timeline in force gives, even
        when its change_id (a plain hash of its fields) was recomputed."""
        def tamper(h, **columns):
            row = h.rows("SELECT * FROM changes WHERE cause = 'schedule'")[0]
            new = {**row, **columns}

            def leaf(text):
                return text and leaf_hash(row["key"], canonical_json(load_value(text)))

            new["change_id"] = change_id(row["page_id"], row["key"], leaf(new["before_json"]),
                                         leaf(new["after_json"]), "schedule", new["effective_at"])
            h.db.batch([("UPDATE changes SET " + ", ".join(f"{k} = ?" for k in new)
                         + " WHERE change_id = ?", (*new.values(), row["change_id"]))])
            return " ".join(verify(h.deps)[0])

        def segment(value):
            return dumps(Segment(value).to_dict())

        for name, cells in (("untouched", []), ("tidied", ["$1.50"])):
            cases = {
                "after segment": {"after_segment_json": segment("9.99")},
                "effective_at": {"effective_at": "2026-12-31T08:00:00Z"},
                "before segment": {"before_segment_json": segment("2"),
                                   "label": "PRICE_DECREASE"},
            }
            for case, columns in cases.items():
                with self.subTest(f"{name}, {case}"):
                    self.h = Harness(self)
                    self._edits(cells)                       # checks that verify is clean
                    self.assertIn("do not match the timeline", tamper(self.h, **columns))
        self.h = Harness(self)
        self._edits(["$1.50"])
        row = self.h.rows("SELECT * FROM changes WHERE cause = 'schedule'")[0]
        self.assertIn("before snapshot is not the one", tamper(
            self.h, before_json=row["after_json"], before_snapshot_id=row["after_snapshot_id"],
            before_raw_sha256=row["after_raw_sha256"]))

    def test_verify_schedule_in_the_run_of_an_edit(self):
        """A tidy first seen after the boundary is stamped like the crossing it follows."""
        h = self.h
        h.run(page())
        h.clock.set("2027-01-01T08:00:00+00:00")
        tidied = fixture("pricing.html").replace(LINE, "$1.50")
        h.run(page(tidied), page(tidied))
        self.assertEqual(h.count("changes"), 2)
        self.assertEqual(verify(h.deps)[0], [])

    def test_verify_schedule_after_the_carry_ended(self):
        """Verify replays only the edits before the crossing: one in the same run, which
        ends the carry, does not count."""
        h = self.h
        h.run(page())
        h.clock.set("2026-12-31T19:00:00+00:00")
        tidied = fixture("pricing.html").replace(LINE, "$1.50")
        h.run(page(tidied), page(tidied))
        h.clock.set("2027-01-01T09:00:00+00:00")
        dearer = fixture("pricing.html").replace(LINE, "$3.00")
        h.run(page(dearer), page(dearer))
        rows = h.rows("SELECT * FROM changes ORDER BY rowid")
        self.assertEqual([r["cause"] for r in rows], ["page_edit", "page_edit", "schedule"])
        self.assertEqual(rows[1]["detected_at"], rows[2]["detected_at"])
        self.assertEqual(verify(h.deps)[0], [])

    def test_verify_schedule_after_a_dropped_carry(self):
        """A boundary the page still states after a rule-file update dropped the carry is
        checked against the page's own timeline, not the dropped one."""
        h = self.h
        h.run(page())
        h.clock.set("2026-12-31T19:00:00+00:00")
        body = fixture("pricing.html").replace(
            LINE, "$1.50 / $2.00 starting February 1, 2027.")
        h.run(page(body), page(body))
        state = h.rows("SELECT baseline_snapshot_id FROM page_state")[0]
        values = load_snapshot(h.db, state["baseline_snapshot_id"]).values
        self.assertEqual(list(carried_values(h.db, h.rows(
            "SELECT page_id FROM page_state")[0]["page_id"], values, fake_zone)),
            ["alpha-flash/input"])
        extract = demo_extractor.extract

        def rescaled(body):
            return [dataclasses.replace(v, unit="per_1k_tokens") for v in extract(body)]

        with mock.patch.object(demo_extractor, "EXTRACTOR_VERSION", "demo-2"), \
                mock.patch.object(demo_extractor, "extract", rescaled), \
                self.assertLogs("silentflate", "WARNING"):
            h.run(page(body))
            h.clock.set("2027-02-01T09:00:00+00:00")
            h.run(page(body))
            rows = h.rows("SELECT * FROM changes WHERE cause = 'schedule'")
            self.assertEqual([r["effective_at"] for r in rows], ["2027-02-01T08:00:00Z"])
            self.assertEqual(verify(h.deps)[0], [])

    def test_carry_needs_the_value_the_tidy_left(self):
        """A later edit is measured from the carried timeline only while its before side
        is what the tidy left; a value changed without a page edit (a rebaseline) is not."""
        def row(change_id, at, before, after, label):
            return {"change_id": change_id, "key": "k", "label": label, "detected_at": at,
                    "before_json": dumps(before.to_record()),
                    "after_json": dumps(after.to_record()),
                    "before_snapshot_id": "s" + change_id, "before_raw_sha256": "r" + change_id}

        stated = Value("k", "price", "u", "USD", None,
                       (Segment("0.75", None, "2026-12-31"), Segment("1.5", "2027-01-01")))
        tidied = Value("k", "price", "u", "USD", None, (Segment("1.5"),))
        renamed = dataclasses.replace(tidied, unit="w")
        cheaper = dataclasses.replace(tidied, timeline=(Segment("1"),))
        later = dataclasses.replace(renamed, timeline=(Segment("1"),))
        rows = [row("1", "2026-12-31T12:00:00Z", stated, tidied, "SCHEDULE_TIDIED"),
                row("2", "2026-12-31T13:00:00Z", tidied, cheaper, "PRICE_INCREASE")]
        self.assertEqual(walk_edits(rows, fake_zone)[1]["2"].timeline, stated.timeline)
        rows[1] = row("2", "2026-12-31T13:00:00Z", renamed, later, "PRICE_DECREASE")
        self.assertEqual(walk_edits(rows, fake_zone)[1]["2"], renamed)

    def test_renamed_key_is_one_deadline(self):
        h = self.h
        h.run(page())
        h.clock.set("2027-01-01T08:00:00+00:00")
        h.run(page())

        def renamed(body):
            return [dataclasses.replace(v, key=v.key.replace("alpha-flash/", "alpha/"))
                    for v in demo_extractor.extract(body)]

        h.deps.load_rules = lambda name: types.SimpleNamespace(
            EXTRACTOR_VERSION="demo-2", MIN_VALUES=1, extract=renamed,
            VOLATILE_KEYS=demo_extractor.VOLATILE_KEYS)
        h.run(page())
        self.assertEqual([i["id"] for i in self.read("deadlines.json")["items"]],
                         ["demo:alpha/input:2027-01-01"])

    def test_unchanged_data_gives_identical_bytes(self):
        h = self.h
        h.run(page())
        h.run(page(DEARER), page(DEARER))
        changes = self.read("changes.json")
        self.assertEqual(changes["schema"], "silentflate.changes/1")
        self.assertEqual(changes["as_of"], changes["changes"][0]["detected_at"])
        self.assertEqual(changes["changes"][0]["before"]["timeline"][0]["value"], "3")
        self.assertIsNone(changes["changes"][0]["evidence"]["archive_url"])

        def files():
            return [(f.name, f.read_bytes(), f.stat().st_mtime_ns)
                    for f in sorted(h.config.export_dir.iterdir()) if f.name != "status.json"]

        before = files()
        h.run(page(DEARER), hours=30)
        self.assertEqual(files(), before)
        self.assertEqual(self.export(), [])

        h.run(page(DEARER), hours=24 * 12)           # the date passes
        self.assertEqual(self.read("deadlines.json")["items"][0]["status"], "in_effect")

    def test_failed_publish_is_retried(self):
        h = self.h
        h.run(page(), publish=False)
        h.publisher.failures.append(PublishError("down"))
        with self.assertRaises(PublishError):
            self.export(h.publisher)
        self.assertEqual(self.export(h.publisher), [])
        self.assertEqual(len(h.publisher.published), 1)
        self.export(h.publisher)
        self.assertEqual(len(h.publisher.published), 1)

    def test_kill_before_the_marker_is_published_later(self):
        """A run killed while it replaces the files: the next one publishes them, though it
        finds nothing to change. The marker used to be written after the files."""
        h = self.h
        real = os.replace

        def killed(source, target):
            real(source, target)
            raise KeyboardInterrupt

        h.run(page(), publish=False)
        for file in h.config.export_dir.iterdir():
            file.unlink()
        (h.config.data_dir / "publish.pending").unlink()
        with mock.patch("silentflate.export.os.replace", killed):
            for _ in range(3):     # after the first file, the second, the third
                with self.assertRaises(KeyboardInterrupt):
                    self.export(h.publisher)
        self.assertEqual(h.publisher.published, [])
        self.assertEqual(self.export(h.publisher), [])
        self.assertEqual(len(h.publisher.published), 1)

    def test_git_publish(self):
        root = self.h.dir
        patcher = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull,
                                               "GIT_CONFIG_NOSYSTEM": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

        def git(folder, *args):
            return subprocess.run(
                ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@localhost",
                 *args], check=True, capture_output=True, text=True).stdout.strip()

        remote, clone = root / "remote.git", root / "site"
        git(root, "init", "--bare", "--initial-branch=main", str(remote))
        git(root, "clone", str(remote), str(clone))
        (clone / "index.html").write_text("site\n")
        git(clone, "add", "index.html")
        git(clone, "commit", "-m", "start")
        git(clone, "push", "-u", "origin", "HEAD:main")
        (clone / "draft.txt").write_text("not ours\n")
        (clone / "index.html").write_text("edited by someone\n")
        git(clone, "add", "draft.txt")

        publisher = GitPublisher(clone, "data/silentflate", "main",
                                 "silentflate <silentflate@localhost>")

        def files(*ids):         # each set has its own status, as in a run
            changes = [{"change_id": i, "label": "do not quote"} for i in ids]
            return {"changes.json": json.dumps({"changes": changes}).encode(),
                    "deadlines.json": b"{}\n", "status.json": b"%d\n" % len(ids)}

        publisher.publish(files("a", "b"))
        self.assertEqual(git(remote, "log", "-1", "--format=%B|%an <%ae>", "main"),
                         "silentflate: update deadlines (2 new changes)\n"
                         "|silentflate <silentflate@localhost>")
        self.assertEqual(
            git(remote, "show", "--name-only", "--format=", "main").split(),
            ["data/silentflate/changes.json", "data/silentflate/deadlines.json",
             "data/silentflate/status.json"])
        publisher.publish(files("a", "b"))           # idempotent
        self.assertEqual(git(remote, "rev-list", "--count", "main"), "2")

        # A push that fails is retried by the next publish.
        hook = remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n", newline="\n")
        hook.chmod(0o755)
        with self.assertRaises(PublishError):
            publisher.publish(files("a", "b", "c"))
        hook.unlink()
        publisher.publish(files("a", "b", "c"))
        self.assertEqual(git(remote, "rev-list", "--count", "main"), "3")
        self.assertIn("(1 new changes)", git(remote, "log", "-1", "--format=%s", "main"))

        other = root / "other"
        git(root, "clone", str(remote), str(other))

        def elsewhere(name):
            (other / name).write_text("x\n")
            git(other, "pull", "--ff-only")
            git(other, "add", name)
            git(other, "commit", "-m", name)
            git(other, "push")

        # A failed push, then someone else pushes: our unpushed export is redone on top.
        hook.write_text("#!/bin/sh\nexit 1\n", newline="\n")
        hook.chmod(0o755)
        with self.assertRaises(PublishError):
            publisher.publish(files("a", "b", "c", "e"))
        hook.unlink()
        elsewhere("w")
        publisher.publish(files("a", "b", "c", "e"))
        self.assertEqual(git(remote, "log", "-2", "--format=%s", "main").splitlines(),
                         ["silentflate: update deadlines (1 new changes)", "w"])
        self.assertEqual((clone / "index.html").read_text(), "edited by someone\n")

        # Any other unpushed commit is left for a person; nothing is forced.
        elsewhere("x")
        git(clone, "commit", "-m", "local only", "--", "index.html")
        head = git(remote, "rev-parse", "main")
        with self.assertRaises(PublishError):
            publisher.publish(files("a", "b", "c", "d"))
        self.assertEqual(git(remote, "rev-parse", "main"), head)

        with self.assertRaises(PublishError):
            GitPublisher(clone, "d", "other", "s <s@localhost>").publish(files())

    def test_publish_failure_exits_1(self):
        h = Harness(self, export={"git": {"enabled": True, "repo_path": "unused"}})
        h.publisher.failures.append(PublishError("no network"))
        with self.assertLogs("silentflate", "ERROR"):
            self.assertEqual(h.run(page()), 1)
        self.assertEqual(h.run(page()), 0)
        self.assertEqual(len(h.publisher.published), 1)


if __name__ == "__main__":
    unittest.main()
