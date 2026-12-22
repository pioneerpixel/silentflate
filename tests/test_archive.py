import json
import os
import re
import types
import unittest
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from silentflate import archive, notify
from silentflate.clock import parse_iso
from silentflate.model import FetchResult, RawValue
from silentflate.pipeline import verify

from fakes import Harness, PAGE_URL, ROBOTS_URL, fixture, page

BASE = fixture("pricing.html")
DEARER = BASE.replace("$3.00", "$3.50").replace("$10.00", "$11.00")
TIDIED = BASE.replace("$0.75 through December 31, 2026. / $1.50 starting January 1, 2027.", "$1.50")
HTML = {"content-type": "text/html; charset=utf-8"}
ROBOTS = archive.HOST + "/robots.txt"


def noise(body):
    """Other bytes, same values: what a JavaScript page looks like on every fetch."""
    return body.replace("</body>", "<script>nonce='x1'</script></body>")


class FakeArchive:
    """Answers the archive's URLs from `held` {timestamp: body} and passes the rest on.
    `replies` are the answers to save requests: a body to capture now, or a FetchResult."""

    def __init__(self, harness):
        self.h, self.site = harness, harness.deps.fetcher
        self.held, self.replies, self.requests, self.down = {}, [], [], None
        self.url = PAGE_URL

    def get(self, url, headers):
        if not url.startswith(archive.HOST) or url == ROBOTS:
            return self.site.get(url, headers)
        self.requests.append((url, dict(headers)))
        if self.down:
            return self.down
        if url.startswith(archive.LIST_URL):
            query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
            assert query["url"] == self.url and query["output"] == "json", query
            rows = [[s, "200"] for s in sorted(self.held) if query["from"] <= s <= query["to"]]
            body = json.dumps([["timestamp", "statuscode"], *rows] if rows else [])
            return FetchResult(url, 200, {"content-type": "application/json"}, body.encode())
        if url == archive.SAVE_URL + self.url:
            reply = self.replies.pop(0)
            if isinstance(reply, FetchResult):
                return reply
            stamp = self.stamp()
            self.held[stamp] = reply
            return FetchResult(url, 302, {"location": f"https://evil.test/web/{stamp}/x"})
        stamp = re.fullmatch(re.escape(archive.HOST) + r"/web/(\d{14})id_/(.+)", url)
        assert stamp and stamp[2] == self.url, url
        body = self.held.get(stamp[1])
        return FetchResult(url, 200, HTML, body.encode()) if body else FetchResult(url, 404)

    def stamp(self, **ago):
        return (self.h.clock.now() - timedelta(**ago)).strftime("%Y%m%d%H%M%S")

    def saves(self):
        return [url for url, _ in self.requests if url.startswith(archive.SAVE_URL)]

    def reads(self):
        return [url for url, _ in self.requests if "id_/" in url]


def link(stamp):
    return f"https://web.archive.org/web/{stamp}/{PAGE_URL}"


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.start()

    def start(self, **extra):
        self.h = Harness(self, archive={"enabled": True}, **extra)
        self.a = self.h.deps.fetcher = FakeArchive(self.h)

    def links(self):
        return {r["key"]: r["archive_url"] for r in self.h.rows(
            "SELECT key, archive_url FROM changes ORDER BY rowid")}

    def deadlines(self):
        items = json.loads((self.h.config.export_dir / "deadlines.json").read_bytes())["items"]
        return {i["key"]: i["evidence"]["archive_url"] for i in items}

    def states(self):
        return [r["state"] for r in self.h.rows("SELECT c.state FROM captures c JOIN snapshots s "
                                                "ON s.snapshot_id = c.snapshot_id ORDER BY s.fetch_id")]

    def messages(self):
        return [json.loads(r["payload"])["data"]["evidence"]["archive_url"] for r in self.h.rows(
            "SELECT payload FROM outbox WHERE event_type = 'value.changed' ORDER BY rowid")]

    def verified(self):
        self.assertEqual(verify(self.h.deps)[0], [])

    def test_changed_value_gets_a_new_capture(self):
        h, a = self.h, self.a
        h.run(page())
        a.requests.clear()
        a.replies = [noise(DEARER)]
        self.assertEqual(h.run(page(DEARER), page(DEARER)), 0)
        stamp = a.stamp()
        self.assertEqual(self.links(), {"alpha-flash/output": link(stamp),
                                        "beta-pro/output": link(stamp)})   # one for both
        self.assertEqual(a.saves(), [archive.SAVE_URL + PAGE_URL])
        self.assertTrue(all("Authorization" not in headers for _, headers in a.requests))
        self.assertIn(archive.PAUSE_S, h.sleeper.slept)
        self.assertEqual(h.poster.posts, [])
        # In both files, in the messages (not sent yet), and as the site reads them.
        self.assertEqual(self.deadlines(), {"alpha-flash/input": link(stamp)})
        exported = json.loads((h.config.export_dir / "changes.json").read_bytes())["changes"]
        self.assertEqual({c["evidence"]["archive_url"] for c in exported}, {link(stamp)})
        self.assertEqual(self.messages(), [link(stamp)] * 2)
        self.verified()
        # Nothing more to ask: no request on an unchanged page.
        a.requests.clear()
        h.run(page(DEARER), hours=200)
        self.assertEqual(a.requests, [])

    def test_first_snapshot_is_only_looked_up(self):
        """Its deadlines used to have no way to a link at all. Nothing changed, so an
        existing capture is used and none is requested."""
        h, a = self.h, self.a
        h.run(page())
        self.assertEqual((self.deadlines(), self.states()),
                         ({"alpha-flash/input": None}, ["WAITING"]))
        a.held[a.stamp(minutes=20)] = noise(BASE)
        h.run(page())
        (stamp,) = a.held
        self.assertEqual((self.deadlines(), self.states()),
                         ({"alpha-flash/input": link(stamp)}, ["LINKED"]))
        self.assertEqual(a.saves(), [])
        self.verified()

    def test_existing_capture_saves_a_request(self):
        h, a = self.h, self.a
        h.run(page())
        a.held[a.stamp(minutes=-50)] = DEARER             # someone captured it before this run
        h.run(page(DEARER), page(DEARER))
        self.assertEqual((set(self.links().values()), a.saves()), ({link(*a.held)}, []))

    def test_capture_must_state_the_value(self):
        """The archive may answer with a recent capture from before the edit."""
        h, a = self.h, self.a
        a.held[a.stamp()] = BASE
        h.run(page())
        broken = fixture("error.html")
        a.replies = [BASE, broken, noise(DEARER)]
        h.run(page(DEARER), page(DEARER))
        self.assertEqual(self.links(), {"alpha-flash/output": None, "beta-pro/output": None})
        self.assertEqual(self.states(), ["LINKED", "WAITING"])
        self.assertEqual(self.deadlines(), {"alpha-flash/input": link(min(a.held))})   # kept
        read = len(a.reads())
        h.run(page(DEARER), hours=2)                      # refused once, not read again
        self.assertEqual((len(a.reads()), self.states()[1]), (read + 1, "WAITING"))
        h.run(page(DEARER), hours=4)
        self.assertEqual(set(self.links().values()), {link(max(a.held))})
        self.verified()

    def test_refusals_are_recorded_and_retried(self):
        limited = FetchResult("", 429, {"retry-after": "18000"})
        for down, wait, error in ((limited, 5, "HTTP 429"),
                                  (FetchResult("", 503), 1, "HTTP 503"),
                                  (FetchResult("", error="TimeoutError: x"), 1, "TimeoutError: x")):
            self.start()
            h, a = self.h, self.a
            a.held[a.stamp()] = BASE
            h.run(page())
            a.requests.clear()
            a.down = down
            with self.assertLogs("silentflate", "WARNING"):
                self.assertEqual(h.run(page(DEARER), page(DEARER)), 0)   # never fails the run
            self.assertEqual(len(a.requests), 1)          # the pass ends at the first outage
            (row,) = h.rows("SELECT * FROM captures WHERE state = 'WAITING'")
            self.assertEqual(row["error"], error)
            self.assertEqual(parse_iso(row["next_attempt_at"]) - h.clock.now(),
                             timedelta(hours=wait))
            a.down = None
            a.replies = [DEARER]
            h.run(page(DEARER), hours=wait)
            self.assertEqual(set(self.links().values()), {link(a.stamp())})
        for refusal in (FetchResult("", 401), FetchResult("", 200, HTML, b"<html>log in")):
            self.start()
            self.h.run(page())
            self.a.replies = [refusal]
            self.assertEqual(self.h.run(page(DEARER), page(DEARER)), 0)
            self.assertIn("no capture made", self.h.rows(
                "SELECT error FROM captures WHERE saves = 1")[0]["error"])

    def test_requests_are_bounded(self):
        h, a = self.h, self.a
        h.run(page())
        a.replies = [FetchResult("", 401)] * 20
        h.run(page(DEARER), page(DEARER))
        for _ in range(24 * 14):
            h.run(page(DEARER))
        self.assertEqual(len(a.saves()), archive.MAX_SAVES)
        self.assertEqual(self.states(), ["GAVE_UP", "GAVE_UP"])
        self.assertEqual(len(a.requests), 2 * 7 + archive.MAX_SAVES)

    def test_no_capture_of_a_value_that_is_gone(self):
        """Later attempts ask for a new capture only while the page still states the value."""
        h, a = self.h, self.a
        h.run(page())
        a.replies = [FetchResult("", 401)] * 10
        h.run(page(DEARER), page(DEARER))
        h.run(page(), page())                             # changed back
        for _ in range(24):
            h.run(page(), hours=30)
        self.assertEqual(
            [(r["attempts"], r["saves"]) for r in h.rows(
                "SELECT c.attempts, c.saves FROM captures c JOIN snapshots s "
                "ON s.snapshot_id = c.snapshot_id ORDER BY s.fetch_id")],
            [(7, 0), (7, 1), (7, archive.MAX_SAVES)])
        # A page that cannot be read now is not worth a capture.
        self.start()
        h, a = self.h, self.a
        h.run(page())
        a.replies = [FetchResult("", 401)]
        h.run(page(DEARER), page(DEARER))
        h.run(page("no", status=403), hours=30)
        self.assertEqual(len(a.saves()), 1)

    def test_removed_value_needs_a_capture_without_it(self):
        gone = BASE.replace(
            "&lt;tr&gt;&lt;td&gt;Output&lt;/td&gt;&lt;td&gt;$3.00&lt;/td&gt;&lt;/tr&gt;", "")
        h, a = self.h, self.a
        h.run(page())
        a.replies = [BASE]                                # still shows the removed row
        h.run(page(gone), page(gone))
        self.assertEqual(self.links(), {"alpha-flash/output": None})
        a.replies = [gone]
        h.run(page(gone), hours=2)
        self.assertEqual(self.links(), {"alpha-flash/output": link(a.stamp())})
        self.verified()

    def test_later_capture_proves_an_earlier_change(self):
        """Two edits in a row; only the second is captured, and it states both values."""
        h, a = self.h, self.a
        both = DEARER.replace("$2.50", "$2.75")
        h.run(page())
        a.replies = [FetchResult("", 401), both]
        h.run(page(DEARER), page(DEARER))
        h.run(page(both), page(both))
        self.assertEqual(set(self.links().values()), {link(a.stamp())})
        self.assertEqual(self.states()[1:], ["WAITING", "LINKED"])
        h.run(page(both), hours=3)
        self.assertEqual(self.states()[1], "COVERED")
        self.verified()
        # A capture that already shows the next edit proves only the values it states.
        self.start()
        h, a = self.h, self.a
        h.run(page())
        a.replies = [FetchResult("", 401), both.replace("$3.50", "$3.60")]
        h.run(page(DEARER), page(DEARER))
        h.run(page(both), page(both))
        self.assertEqual(self.links(), {
            "alpha-flash/output": None, "beta-pro/output": link(a.stamp()),
            "beta-pro/input": link(a.stamp())})
        self.verified()
        # A change back to an old value is not proven by a capture from before it changed.
        self.start()
        h, a = self.h, self.a
        a.held[a.stamp()] = BASE
        h.run(page())
        a.replies = [DEARER, FetchResult("", 401)]
        h.run(page(DEARER), page(DEARER))
        h.run(page(), page())
        urls = [r["archive_url"] for r in h.rows("SELECT archive_url FROM changes ORDER BY rowid")]
        self.assertEqual([bool(url) for url in urls], [True, True, False, False])

    def test_schedule_change_and_its_message(self):
        self.start(webhook={"url": "https://hook.test/"})
        h, a = self.h, self.a
        a.held[a.stamp()] = noise(BASE)
        h.run(page())
        (stamp,) = a.held
        h.clock.set("2027-01-01T08:00:00+00:00")
        h.run(page())
        self.assertEqual(self.links(), {"alpha-flash/input": link(stamp)})
        sent = json.loads(h.poster.posts[0][2])["data"]
        self.assertEqual((sent["cause"], sent["evidence"]["archive_url"]),
                         ("schedule", link(stamp)))
        self.assertEqual(a.saves(), [])
        # The vendor drops the old line: the deadline keeps the copy that showed it.
        a.replies = [TIDIED]
        h.run(page(TIDIED), page(TIDIED))
        self.assertEqual(self.deadlines(), {"alpha-flash/input": link(stamp)})
        self.verified()

    def test_early_tidy_cites_the_capture_of_the_old_line(self):
        h, a = self.h, self.a
        a.held[a.stamp()] = BASE
        h.run(page())
        (stamp,) = a.held
        a.replies = [TIDIED]
        h.run(page(TIDIED), page(TIDIED))
        self.assertEqual(self.deadlines(), {"alpha-flash/input": link(stamp)})
        self.assertEqual(self.links(), {"alpha-flash/input": link(max(a.held))})
        self.verified()

    def test_moved_date_cites_a_capture_that_states_it(self):
        """The page keeps only the new price, with an earlier date. The increase on that day
        used to cite the copy with the old date."""
        h, a = self.h, self.a
        a.held[a.stamp()] = BASE
        h.run(page())
        moved = BASE.replace("$0.75 through December 31, 2026. / $1.50 starting January 1, 2027.",
                             "$1.50 starting December 22, 2026.")
        a.replies = [moved]
        h.run(page(moved), page(moved))
        first, second = sorted(a.held)
        self.assertEqual(self.deadlines(), {"alpha-flash/input": link(second)})
        h.run(page(moved), hours=48)
        a.replies = [TIDIED]
        h.run(page(TIDIED), page(TIDIED))
        self.assertEqual([r["archive_url"] for r in h.rows(
            "SELECT archive_url FROM changes WHERE cause = 'schedule'")], [link(second)])
        self.assertEqual(self.deadlines(), {"alpha-flash/input": link(second)})
        self.verified()

    def test_sent_message_is_not_rewritten(self):
        self.start(webhook={"url": "https://hook.test/"})
        h, a = self.h, self.a
        h.run(page())
        a.replies = [FetchResult("", 401), DEARER]
        h.run(page(DEARER), page(DEARER))
        self.assertEqual(notify.counts(h.db)["DELIVERED"], 2)
        h.run(page(DEARER), hours=2)
        self.assertEqual(set(self.links().values()), {link(a.stamp())})
        self.assertEqual(self.messages(), [None, None])

    def test_robots(self):
        h, a = self.h, self.a
        a.site.add(ROBOTS, FetchResult(ROBOTS, 200, {}, b"User-agent: *\nDisallow: /"))
        with self.assertLogs("silentflate", "WARNING"):
            h.run(page())
        self.assertEqual(a.requests, [])
        # A page that its own robots.txt forbids is not read through its copies either.
        self.start()
        h, a = self.h, self.a
        h.run(page())
        a.requests.clear()
        a.site.add(ROBOTS_URL, FetchResult(ROBOTS_URL, 200, {}, b"User-agent: *\nDisallow: /"))
        h.run(hours=30)
        self.assertEqual((h.state()["status"], a.requests), ("BLOCKED", []))

    def test_verify_checks_links(self):
        h, a = self.h, self.a
        h.run(page())
        a.replies = [DEARER]
        h.run(page(DEARER), page(DEARER))
        self.verified()
        h.db.batch([("UPDATE changes SET archive_url = ? WHERE key = 'beta-pro/output'",
                     (link("20260101000000"),))])
        self.assertIn("no capture proves its archive_url", verify(h.deps)[0][0])
        sha = h.deps.rawstore.put(BASE.encode())          # a stored copy with other values
        h.db.batch([("UPDATE changes SET archive_url = NULL WHERE key = 'beta-pro/output'", ()),
                    ("UPDATE captures SET raw_sha256 = ? WHERE state = 'LINKED'", (sha,))])
        (problem,) = verify(h.deps)[0]
        self.assertIn("its values differ from the stored result", problem)

    def test_database_from_before_captures(self):
        """The table is only added, so the version stays and older code still opens the file."""
        h = self.h
        version = h.db.schema_version()
        h.db.batch([("DROP TABLE captures", ()),
                    ("CREATE TABLE archive_requests (change_id TEXT PRIMARY KEY) STRICT", ())])
        again = type(h.db)(h.dir / "data" / "silentflate.db")
        self.addCleanup(again.close)
        self.assertEqual((again.schema_version(), archive.counts(again)["LINKED"]), (version, 0))


PRICE_ROW = re.compile(r"<dt>Price</dt><dd><ul><li><span>\$([\d.]+) input</span></li>"
                       r"<li><span>\$([\d.]+) output</span></li>")


class SavedCaptureTest(unittest.TestCase):
    """A real JavaScript-heavy page, fetched directly and as the archive captured it 3 minutes
    earlier. SILENTFLATE_ARCHIVE_FIXTURE names a folder with local/opus-docs-*.html and
    captures/opus-docs-<timestamp>.html; the pages are not committed (SPEC section 16)."""

    def rules(self):
        def extract(body):
            match = PRICE_ROW.search(body)
            if not match:
                raise ValueError("no price row")
            return [RawValue(f"opus/{name}", "price", "per_1m_tokens", "USD", label=name, text=text)
                    for name, text in zip(("input", "output"), match.groups())]
        return types.SimpleNamespace(EXTRACTOR_VERSION="t-1", MIN_VALUES=2, VOLATILE_KEYS=[],
                                     extract=extract)

    def test_same_values_in_different_bytes(self):
        root = os.environ.get("SILENTFLATE_ARCHIVE_FIXTURE")
        local = sorted(Path(root).glob("local/opus-docs-*.html")) if root else []
        copies = sorted(Path(root).glob("captures/opus-docs-*.html")) if root else []
        if not local or not copies:
            self.skipTest("no saved capture")
        ours, theirs = (p[0].read_text(encoding="utf-8") for p in (local, copies))
        self.assertNotEqual(ours, theirs)
        stamp = re.search(r"\d{14}", copies[0].name)[0]
        for copy, linked in ((theirs, True), (theirs.replace("$4 input", "$5 input"), False)):
            h = Harness(self, archive={"enabled": True})
            a = h.deps.fetcher = FakeArchive(h)
            h.deps.load_rules = lambda name: self.rules()
            before = ours.replace("$4 input", "$3 input")   # the edit that is to be proven
            h.clock.set("2026-12-21T19:00:00+00:00")
            h.run(page(before), hours=0)
            a.held = {stamp: copy}
            a.replies = [FetchResult("", 401)]
            h.run(page(ours), page(ours), hours=1.36)       # 20:21, as fetched
            (change,) = h.rows("SELECT key, label, archive_url FROM changes")
            self.assertEqual((change["key"], change["label"]), ("opus/input", "PRICE_INCREASE"))
            self.assertEqual(change["archive_url"], link(stamp) if linked else None)
            self.assertEqual(verify(h.deps)[0], [])


class ReplyTest(unittest.TestCase):
    def test_every_way_a_reply_names_the_capture(self):
        stamp, memento = "20261221203411", archive.HOST + "/web/20261221203411/" + PAGE_URL
        first = archive.HOST + "/web/20200101000000/" + PAGE_URL
        for headers, expected in (
            ({"location": memento}, stamp), ({"content-location": f"/web/{stamp}/x"}, stamp),
            ({"link": f'<{PAGE_URL}>; rel="original", <{first}>; rel="first memento"; '
                      f'datetime="x", <{memento}>; rel="memento"; datetime="y, z"'}, stamp),
            ({"location": "https://archive.org/account/login"}, None), ({}, None),
        ):
            h = Harness(self)
            h.fetcher.add(archive.SAVE_URL + PAGE_URL, FetchResult("", 302, headers))
            self.assertEqual(archive.Client(h.deps).save(PAGE_URL)[0], expected)

    def test_unreadable_lists_and_captures(self):
        h = Harness(self)
        client = archive.Client(h.deps)
        h.deps.fetcher.get = lambda url, headers: FetchResult(url, 404) if "robots" in url \
            else FetchResult(url, 200, {"content-type": "application/pdf"}, b"<html>busy")
        client.fetcher = h.deps.fetcher
        now = h.clock.now()
        with self.assertRaises(archive.Unavailable):
            client.captures(PAGE_URL, now, now)
        self.assertIsNone(client.read(PAGE_URL, "20261221203411"))   # not HTML


if __name__ == "__main__":
    unittest.main()
