import dataclasses
import json
import types
import unittest

import demo_extractor
from silentflate.export import build_files
from silentflate.merkle import leaf_hash, tree_of
from silentflate.model import FetchResult
from silentflate.pipeline import load_snapshot, verify
from silentflate.records import load_value

from fakes import Harness, PAGE_URL, ROBOTS_URL, config_data, fake_zone, fixture, page

BASE = fixture("pricing.html")
DEARER = BASE.replace("$3.00", "$3.50")
DEAREST = BASE.replace("$3.00", "$4.00")
RENAMED = BASE.replace("{#alpha-flash}", "{#alpha-flash-2}").replace("{#beta-pro}", "{#beta-pro-2}")


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)

    def page_requests(self):
        return [headers for url, headers in self.h.fetcher.requests if url == PAGE_URL]

    def test_baseline_and_change(self):
        h = self.h
        self.assertEqual(h.run(page()), 0)
        self.assertEqual((h.count("snapshots"), h.count("fetches")), (1, 1))
        self.assertEqual((h.count("changes"), h.count("outbox")), (0, 0))
        self.assertEqual(h.rows("SELECT reason, value_count FROM snapshots"),
                         [{"reason": "baseline", "value_count": 6}])

        self.assertEqual(h.run(page()), 0)
        self.assertEqual((h.count("snapshots"), h.count("fetches")), (1, 2))

        batches = []
        original = h.db.batch
        h.db.batch = lambda statements: (batches.append(statements), original(statements))[1]
        self.assertEqual(h.run(page(DEARER), page(DEARER)), 0)
        h.db.batch = original
        commit = [b for b in batches if any("INTO snapshots" in sql for sql, _ in b)]
        self.assertEqual(len(commit), 1)
        text = " ".join(sql for sql, _ in commit[0])
        for part in ("INTO fetches", "INTO snapshot_values", "INTO changes_fts",
                     "INTO changes ", "INTO outbox", "UPDATE page_state"):
            self.assertIn(part, text)

        change = h.rows("SELECT * FROM changes")[0]
        self.assertEqual((change["key"], change["label"], change["cause"]),
                         ("alpha-flash/output", "PRICE_INCREASE", "page_edit"))
        self.assertEqual(len(change["change_id"]), 32)
        self.assertEqual((h.count("snapshots"), h.count("changes"), h.count("changes_fts")),
                         (2, 1, 1))
        self.assertEqual(h.events(), ["value.changed"])

        # The same input again adds nothing.
        h.run(page(DEARER))
        self.assertEqual((h.count("snapshots"), h.count("changes"), h.count("outbox")),
                         (2, 1, 1))

        # A return to an earlier value is a new change, not a duplicate of an old one.
        h.run(page(), page())
        h.run(page(DEARER), page(DEARER))
        self.assertEqual(h.count("changes"), 3)

    def test_same_input_and_clock_give_same_records(self):
        def play():
            h = Harness(self)
            h.run(page())
            h.run(page(DEARER), page(DEARER))
            return (h.rows("SELECT * FROM changes"), h.rows("SELECT * FROM snapshot_values"),
                    (h.config.export_dir / "changes.json").read_bytes())

        self.assertEqual(play(), play())

    def test_not_modified(self):
        h = self.h
        h.run(page(etag='W/"v1"', last_modified="Sat, 19 Dec 2026 10:00:00 GMT"))
        before = h.state()
        raw_files = list((h.dir / "data" / "raw").rglob("*.gz"))
        h.deps.load_rules = lambda name: types.SimpleNamespace(
            EXTRACTOR_VERSION="demo-1", MIN_VALUES=1,
            extract=lambda body: self.fail("extraction must be skipped"))
        self.assertEqual(h.run(page(b"", status=304)), 0)
        sent = self.page_requests()[-1]
        self.assertEqual(sent["If-None-Match"], 'W/"v1"')
        self.assertEqual(sent["If-Modified-Since"], "Sat, 19 Dec 2026 10:00:00 GMT")
        self.assertEqual(list((h.dir / "data" / "raw").rglob("*.gz")), raw_files)
        fetch = h.rows("SELECT * FROM fetches ORDER BY fetch_id DESC")[0]
        self.assertEqual((fetch["status_code"], fetch["outcome"]), (304, "NOT_MODIFIED"))
        self.assertEqual(fetch["raw_sha256"], before["last_raw_sha256"])
        after = h.state()
        self.assertEqual(after["baseline_snapshot_id"], before["baseline_snapshot_id"])
        self.assertNotEqual(after["last_evaluated_at"], before["last_evaluated_at"])
        self.assertEqual(after["etag"], 'W/"v1"')

    def test_confirmation(self):
        h = self.h
        h.run(page(etag='"base"'))
        self.assertEqual(h.sleeper.slept, [])

        h.run(page(DEARER, etag='"new"'), page(b"", status=304))
        self.assertEqual(h.sleeper.slept, [120])
        self.assertEqual(self.page_requests()[-1]["If-None-Match"], '"new"')
        self.assertEqual(h.count("changes"), 1)
        self.assertEqual(h.state()["etag"], '"new"')
        attempts = h.rows("SELECT attempt, outcome FROM fetches ORDER BY fetch_id DESC LIMIT 2")
        self.assertEqual(attempts, [{"attempt": 2, "outcome": "CONFIRMED"},
                                    {"attempt": 1, "outcome": "CHANGED"}])

        baseline = h.state()["baseline_snapshot_id"]
        for second in (page(DEARER), page(BASE)):       # flips back, or a third value
            h.run(page(DEAREST, etag='"flap"'), second)
            self.assertEqual(h.state()["baseline_snapshot_id"], baseline)
            # Validators of a rejected body are not kept, or a 304 would hide the change.
            self.assertEqual(h.state()["etag"], '"new"')
        self.assertEqual(h.incidents(), ["POSSIBLE_AB", "POSSIBLE_AB"])
        self.assertEqual((h.count("changes"), h.events()), (1, ["value.changed"]))
        self.assertEqual(len(self.page_requests()), 7)   # never more than two a run

    def test_degraded(self):
        h = self.h
        h.run(page(etag='"base"'))
        baseline = h.state()["baseline_snapshot_id"]
        bad = [
            page("no", status=403),
            page("no", status=500),
            page("", status=429, retry_after="60"),
            FetchResult(PAGE_URL, error="SSLError"),
            page("{}", content_type="application/json"),
            page(fixture("error.html")),                  # broken and far smaller
        ]
        for count, response in enumerate(bad, 1):
            self.assertEqual(h.run(response), int(count >= 3))   # once alerted
            state = h.state()
            self.assertEqual((state["status"], state["consecutive_degraded"]), ("DEGRADED", count))
            self.assertEqual(state["baseline_snapshot_id"], baseline)
            self.assertEqual(state["etag"], '"base"')
            self.assertEqual(h.events().count("source.degraded"), int(count >= 3))
        self.assertEqual(h.count("changes"), 0)
        self.assertEqual(h.incidents(), ["SOURCE_DEGRADED"])

        h.run(page())
        self.assertEqual((h.state()["status"], h.state()["consecutive_degraded"]), ("OK", 0))
        self.assertEqual(h.events(), ["source.degraded", "source.recovered"])

    def test_long_degraded_page_needs_attention(self):
        """Fifteen days of 403 used to exit 0 on every run."""
        h = self.h
        h.run(page())
        codes = [h.run(page("no", status=403), hours=24) for _ in range(5)]
        self.assertEqual(codes, [0, 0, 1, 1, 1])
        self.assertEqual(h.run(watch_only=True), 1)       # a run that does not fetch it, too
        self.assertEqual(h.run(page()), 0)
        # Alerted as broken, then degraded: still nobody has read it.
        redesign = fixture("redesign.html")
        self.assertEqual(h.run(page(redesign), page(redesign)), 1)
        self.assertEqual(h.run(page("no", status=403)), 1)

    def test_schedule_message_carries_page_status(self):
        """A boundary fires from the baseline even while the page cannot be read, and the
        message says so (SPEC 12.1)."""
        def messages(h):
            return [json.loads(r["payload"])["data"] for r in h.rows(
                "SELECT payload FROM outbox WHERE event_type = 'value.changed'")]

        redesign = page(fixture("redesign.html"))
        for before, at_boundary, expected in (
            ((), page(), ("OK", "2027-01-01T08:00:00Z")),
            ((redesign, redesign), redesign, ("BROKEN", "2026-12-20T13:00:00Z")),
            ((), page("no", status=403), ("DEGRADED", "2026-12-20T13:00:00Z")),
        ):
            h = Harness(self)
            h.run(page())                                     # 13:00
            if before:
                h.run(*before)
            h.clock.set("2027-01-01T07:00:00+00:00")
            h.run(at_boundary)
            (data,) = messages(h)
            self.assertEqual((data["cause"], data["label"]), ("schedule", "PRICE_INCREASE"))
            self.assertEqual((data["page_status"], data["last_read_at"]), expected)
            # Not part of the record: the stored change is the same in all three cases.
            exported = json.loads((h.config.export_dir / "changes.json").read_bytes())
            self.assertNotIn("page_status", exported["changes"][0])
            self.assertEqual(verify(h.deps)[0], [])
        self.h.run(page())
        self.h.run(page(DEARER), page(DEARER))                # a page edit: just read
        self.assertNotIn("page_status", messages(self.h)[0])

    def test_retry_after_is_honoured(self):
        h = self.h
        h.run(page())
        h.run(page("", status=503, retry_after="Sun, 20 Dec 2026 20:00:00 GMT"))
        self.assertEqual(h.state()["retry_after"], "2026-12-20T20:00:00Z")
        asked = len(self.page_requests())
        h.run()
        self.assertEqual(len(self.page_requests()), asked)
        h.run(page(), hours=10)
        self.assertEqual(len(self.page_requests()), asked + 1)
        self.assertIsNone(h.state()["retry_after"])

    def test_broken_and_recovered(self):
        h = self.h
        h.run(page(etag='"base"'))
        baseline = h.state()["baseline_snapshot_id"]
        redesign = fixture("redesign.html")
        self.assertEqual(h.run(page(redesign), page(redesign)), 1)
        self.assertEqual(h.sleeper.slept, [120])          # confirmed by a re-fetch
        self.assertEqual(h.state()["status"], "BROKEN")
        self.assertEqual(h.state()["etag"], '"base"')
        self.assertEqual(h.incidents(), ["EXTRACTOR_BROKEN"])

        self.assertEqual(h.run(page(redesign)), 1)        # once, and no further re-fetch
        self.assertEqual(h.events(), ["source.broken"])
        self.assertEqual(h.sleeper.slept, [120])
        self.assertEqual(h.state()["baseline_snapshot_id"], baseline)
        self.assertEqual(h.count("changes"), 0)

        self.assertEqual(h.run(page()), 0)
        self.assertEqual(h.events(), ["source.broken", "source.recovered"])
        self.assertEqual(h.incidents(), ["EXTRACTOR_BROKEN", "SOURCE_RECOVERED"])

    def test_every_way_to_be_broken(self):
        padding = "<!-- " + "x" * len(BASE) + " -->"
        removed = BASE.split("## Beta Pro")[0] + "</pre>" + padding
        half_gone = removed.replace("Last updated: 2026-12-20 build 41", "").replace(
            "&lt;tr&gt;&lt;td&gt;Output&lt;/td&gt;&lt;td&gt;$3.00&lt;/td&gt;&lt;/tr&gt;", "")
        below_minimum = ("<pre>## A {#a}\n&lt;table&gt;&lt;tr&gt;&lt;th&gt;i&lt;/th&gt;&lt;/tr&gt;"
                         "&lt;tr&gt;&lt;td&gt;x&lt;/td&gt;&lt;td&gt;1&lt;/td&gt;&lt;/tr&gt;"
                         "&lt;/table&gt;</pre>" + padding)
        duplicate = BASE.replace("&lt;td&gt;Output", "&lt;td&gt;Input")
        overlap = BASE.replace("starting January 1, 2027", "starting December 1, 2026")
        for body in (half_gone, below_minimum, duplicate, overlap, padding):
            h = Harness(self)
            h.run(page())
            self.assertEqual(h.run(page(body), page(body)), 1)
            self.assertEqual(h.state()["status"], "BROKEN", body[:80])
            self.assertEqual(h.count("changes"), 0)

    def test_guard_ignores_masked_keys(self):
        # last-updated is masked (volatile), so it no longer dilutes the guard. Three of
        # the five other keys gone trips it; counted with the masked key, 3 of 6 did not, and
        # the redesign became three VALUE_REMOVED records.
        h = self.h
        h.run(page())
        body = BASE.split("## Beta Pro")[0] + "</pre>" + "<!-- " + "x" * len(BASE) + " -->"
        body = body.replace("&lt;tr&gt;&lt;td&gt;Requests per minute&lt;/td&gt;"
                            "&lt;td&gt;1,000&lt;/td&gt;&lt;/tr&gt;", "")
        with self.assertLogs("silentflate", "ERROR"):
            self.assertEqual(h.run(page(body), page(body)), 1)
        self.assertEqual((h.state()["status"], h.count("changes")), ("BROKEN", 0))
        (row,) = h.rows("SELECT detail_json FROM incidents WHERE kind = 'EXTRACTOR_BROKEN'")
        self.assertEqual(json.loads(row["detail_json"])["reason"], "3 of 5 baseline keys missing")

    def test_label_only_edit_is_stored(self):
        # Labels are not hashed, so this edit used to look UNCHANGED forever, and the
        # export kept the old labels. Now it is confirmed and stored, without records.
        h = self.h
        h.run(page())
        renamed = BASE.replace("## Alpha Flash {#alpha-flash}", "## Alpha Flash Lite {#alpha-flash}")
        self.assertEqual(h.run(page(renamed), page(renamed)), 0)
        self.assertEqual(h.sleeper.slept, [120])
        self.assertEqual((h.count("changes"), h.count("outbox")), (0, 0))
        snapshot = load_snapshot(h.db, h.state()["baseline_snapshot_id"])
        self.assertEqual(snapshot.values["alpha-flash/input"].label, "Alpha Flash Lite, input")
        self.assertEqual(h.rows("SELECT reason FROM snapshots ORDER BY created_at"),
                         [{"reason": "baseline"}, {"reason": "change"}])
        self.assertEqual(verify(h.deps)[0], [])
        self.assertEqual(h.run(page(renamed)), 0)            # stored: no further re-fetch
        self.assertEqual(h.sleeper.slept, [120])

    def test_masked_label_edit_is_ignored(self):
        # Masked keys are volatile, so a renamed label on one is no edit to store.
        h = self.h
        h.run(page())

        def relabelled_stamp(body):
            return [dataclasses.replace(v, label="Build stamp")
                    if v.key.endswith("/last-updated") else v
                    for v in demo_extractor.extract(body)]

        h.deps.load_rules = lambda name: rules("demo-1", relabelled_stamp)
        self.assertEqual(h.run(page()), 0)
        self.assertEqual(h.sleeper.slept, [])                 # no re-fetch
        self.assertEqual(h.rows("SELECT outcome FROM fetches ORDER BY fetch_id DESC LIMIT 1"),
                         [{"outcome": "UNCHANGED"}])
        self.assertEqual(h.count("snapshots"), 1)

    def test_boundary_during_confirm_delay(self):
        # A change is committed as of its first fetch. A boundary that falls during
        # the confirmation delay belongs to the new snapshot, so it fires at the next run,
        # once, against that snapshot (not against the one the edit replaced).
        h = self.h
        h.clock.set("2027-01-01T06:00:00+00:00")
        h.run(page(), hours=0)
        old = h.state()["baseline_snapshot_id"]
        h.sleeper.sleep = lambda seconds: h.clock.advance(seconds=seconds)
        h.clock.set("2027-01-01T07:59:00+00:00")             # alpha-flash/input: 08:00Z
        self.assertEqual(h.run(page(DEARER), page(DEARER), hours=0), 0)
        self.assertEqual(h.rows("SELECT cause, label FROM changes"),
                         [{"cause": "page_edit", "label": "PRICE_INCREASE"}])
        new = h.state()["baseline_snapshot_id"]
        self.assertNotEqual(new, old)
        self.assertEqual(h.state()["last_evaluated_at"], "2027-01-01T07:59:00Z")
        h.run(page(DEARER))
        (crossed,) = h.rows("SELECT * FROM changes WHERE cause = 'schedule'")
        self.assertEqual((crossed["key"], crossed["effective_at"], crossed["before_snapshot_id"]),
                         ("alpha-flash/input", "2027-01-01T08:00:00Z", new))
        h.run(page(DEARER))
        self.assertEqual(h.count("changes"), 2)

    def test_broken_that_does_not_repeat(self):
        h = self.h
        h.run(page())
        self.assertEqual(h.run(page(fixture("redesign.html")), page()), 0)
        self.assertEqual(h.incidents(), ["POSSIBLE_AB"])
        self.assertEqual(h.count("outbox"), 0)

    def test_blocked_by_robots(self):
        h = self.h
        rules = FetchResult(ROBOTS_URL, 200, {}, b"User-agent: *\nDisallow: /pricing\n")
        h.fetcher.add(ROBOTS_URL, rules)
        self.assertEqual(h.run(), 1)
        self.assertEqual(h.run(), 1)
        self.assertEqual(h.fetcher.urls(), [ROBOTS_URL])   # nothing else was asked for
        self.assertEqual(h.state()["status"], "BLOCKED")
        self.assertEqual(h.incidents(), ["BLOCKED_BY_ROBOTS"])
        self.assertEqual(h.events(), ["source.blocked"])

    def test_redirect_into_a_disallowed_path(self):
        h = self.h
        h.fetcher.add(ROBOTS_URL, FetchResult(ROBOTS_URL, 200, {},
                                              b"User-agent: *\nDisallow: /private\n"))
        h.run(FetchResult(PAGE_URL, 302, {"location": "/private/pricing"}))
        self.assertEqual(h.fetcher.urls(), [ROBOTS_URL, PAGE_URL])
        self.assertEqual(h.state()["status"], "BLOCKED")

    def test_isolation_and_exit_codes(self):
        first = config_data()["page"][0]
        h = Harness(self, page=[
            {**first, "id": "missing", "extractor": "extractors.not_written_yet"},
            {**first, "id": "crash", "url": "https://crash.test/p"},
            first,
        ])
        h.fetcher.add("https://crash.test/p", RuntimeError("adapter bug"))
        h.publisher.failures.append(RuntimeError("publisher down"))
        h.deps.config = type(h.config)(**{
            **h.config.__dict__,
            "git": type(h.config.git)(enabled=True, repo_path="unused")})
        with self.assertLogs("silentflate", "ERROR"):
            self.assertEqual(h.run(page()), 1)
        self.assertEqual(h.state("demo")["status"], "OK")
        self.assertEqual(h.count("snapshots"), 1)
        self.assertEqual(h.rows("SELECT exit_code FROM runs"), [{"exit_code": 1}])

        h.deps.config = type(h.config)(**{**h.config.__dict__, "pages": h.config.pages[2:],
                                          "git": h.deps.config.git})
        self.assertEqual(h.run(page()), 0)
        self.assertEqual(len(h.publisher.published), 1)   # the failed publish was retried

    def test_page_filter_runs_one_page(self):
        first = config_data()["page"][0]
        h = Harness(self, page=[{**first, "id": "other", "url": "https://other.test/p"}, first])
        h.run(page(), page_id="demo")
        self.assertNotIn("https://other.test/p", h.fetcher.urls())


def rules(version, extract=demo_extractor.extract):
    return types.SimpleNamespace(EXTRACTOR_VERSION=version, MIN_VALUES=1, extract=extract,
                                 VOLATILE_KEYS=demo_extractor.VOLATILE_KEYS)


def without_beta_input(body):
    return [v for v in demo_extractor.extract(body) if v.key != "beta-pro/input"]


class ExtractorUpdateTest(unittest.TestCase):
    """SPEC 6.2: a rule-file edit is separated from vendor edits."""

    def setUp(self):
        self.h = Harness(self)
        self.h.run(page(etag='"base"'))
        self.first = self.h.state()["baseline_snapshot_id"]

    def detail(self):
        rows = self.h.rows("SELECT detail_json FROM incidents WHERE kind = 'EXTRACTOR_UPDATED' "
                           "ORDER BY rowid")
        return json.loads(rows[-1]["detail_json"])

    def assertVerifies(self):
        self.assertEqual(verify(self.h.deps)[0], [])

    def test_unchanged_page(self):
        h = self.h
        h.deps.load_rules = lambda name: rules("demo-2", without_beta_input)
        self.assertEqual(h.run(page()), 0)
        request = [hd for url, hd in h.fetcher.requests if url == PAGE_URL][-1]
        self.assertNotIn("If-None-Match", request)
        self.assertEqual(h.sleeper.slept, [])               # nothing to confirm
        self.assertEqual((h.count("changes"), h.count("outbox")), (0, 0))
        self.assertEqual(h.incidents(), ["EXTRACTOR_UPDATED"])
        detail = self.detail()
        self.assertEqual((detail["baseline_reextracted"], detail["disappeared"],
                          detail["changed"], detail["appeared"]),
                         (True, ["beta-pro/input"], [], []))
        snapshot = load_snapshot(h.db, h.state()["baseline_snapshot_id"])
        old = load_snapshot(h.db, self.first)
        self.assertEqual((snapshot.extractor_version, snapshot.value_count), ("demo-2", 5))
        self.assertEqual((snapshot.fetch_id, snapshot.raw_sha256), (old.fetch_id, old.raw_sha256))
        self.assertEqual(h.rows("SELECT reason FROM snapshots ORDER BY created_at, reason"),
                         [{"reason": "baseline"}, {"reason": "rebaseline"}])
        self.assertEqual(h.rows("SELECT outcome FROM fetches ORDER BY fetch_id DESC LIMIT 1"),
                         [{"outcome": "UNCHANGED"}])
        self.assertVerifies()

    def test_vendor_edit_in_the_same_run(self):
        h = self.h
        h.deps.load_rules = lambda name: rules("demo-2", without_beta_input)
        self.assertEqual(h.run(page(DEARER), page(DEARER)), 0)
        self.assertEqual(h.sleeper.slept, [120])
        change = h.rows("SELECT * FROM changes")
        self.assertEqual([(c["key"], c["label"], c["cause"]) for c in change],
                         [("alpha-flash/output", "PRICE_INCREASE", "page_edit")])
        rederived = h.rows("SELECT snapshot_id FROM snapshots WHERE reason = 'rebaseline'")
        self.assertEqual(change[0]["before_snapshot_id"], rederived[0]["snapshot_id"])
        self.assertEqual(h.events(), ["value.changed"])
        self.assertEqual(self.detail()["changed"], [])      # the rule-file edit alone
        self.assertVerifies()

    def test_edits_made_while_broken(self):
        h = self.h

        def unreadable(body):                               # demo-1 cannot read the new page
            if "$3.50" in body:
                raise ValueError("page structure changed")
            return demo_extractor.extract(body)

        h.deps.load_rules = lambda name: rules("demo-1", unreadable)
        self.assertEqual(h.run(page(DEARER), page(DEARER)), 1)
        self.assertEqual(h.state()["status"], "BROKEN")
        self.assertEqual(h.run(page(DEARER)), 1)

        h.deps.load_rules = lambda name: rules("demo-2")    # the fix, with a version bump
        self.assertEqual(h.run(page(DEARER), page(DEARER)), 0)
        self.assertEqual([(c["key"], c["label"]) for c in h.rows("SELECT * FROM changes")],
                         [("alpha-flash/output", "PRICE_INCREASE")])
        self.assertEqual(h.state()["status"], "OK")
        self.assertEqual(h.events(), ["source.broken", "value.changed", "source.recovered"])
        self.assertVerifies()

    def test_old_body_unreadable_falls_back(self):
        h = self.h

        def new_layout_only(body):
            if "$3.00" in body:
                raise ValueError("old layout")
            return demo_extractor.extract(body)

        h.deps.load_rules = lambda name: rules("demo-2", new_layout_only)
        with self.assertLogs("silentflate", "WARNING"):
            self.assertEqual(h.run(page(DEARER)), 0)
        self.assertEqual(h.sleeper.slept, [])
        self.assertEqual((h.count("changes"), h.count("outbox")), (0, 0))
        detail = self.detail()
        self.assertEqual((detail["baseline_reextracted"], detail["changed"], detail["reason"]),
                         (False, ["alpha-flash/output"], "ExtractionError: ValueError: old layout"))
        snapshot = load_snapshot(h.db, h.state()["baseline_snapshot_id"])
        self.assertEqual(snapshot.extractor_version, "demo-2")
        self.assertNotEqual(snapshot.raw_sha256, load_snapshot(h.db, self.first).raw_sha256)
        self.assertVerifies()

    def test_fallback_says_why(self):
        # A storage fault takes the same fallback as an unreadable old
        # layout, so the incident must tell them apart.
        h = self.h
        sha = load_snapshot(h.db, self.first).raw_sha256
        h.deps.rawstore.path(sha).unlink()
        h.deps.load_rules = lambda name: rules("demo-2")
        with self.assertLogs("silentflate", "WARNING"):
            self.assertEqual(h.run(page(DEARER)), 0)
        detail = self.detail()
        self.assertEqual(detail["baseline_reextracted"], False)
        self.assertEqual(detail["reason"],
                         f"RawStoreError: raw body {sha} unreadable: FileNotFoundError")
        self.assertEqual(load_snapshot(h.db, h.state()["baseline_snapshot_id"]).extractor_version,
                         "demo-2")
        self.assertEqual(verify(h.deps)[0], [f"raw body {sha} unreadable: FileNotFoundError",
                                             f"snapshot {self.first}: RawStoreError: raw body "
                                             f"{sha} unreadable: FileNotFoundError"])

    def test_fallback_reason_is_capped(self):
        # The reason keeps at most 300 characters of the failure.
        h = self.h

        def chatty(body):
            if "$3.00" in body:
                raise ValueError("old layout " + "x" * 1000)
            return demo_extractor.extract(body)

        h.deps.load_rules = lambda name: rules("demo-2", chatty)
        with self.assertLogs("silentflate", "WARNING"):
            h.run(page(DEARER))
        reason = self.detail()["reason"]
        self.assertEqual(len(reason), 300)
        self.assertTrue(reason.startswith("ExtractionError: ValueError: old layout xxx"))

    def test_reverted_rule_file(self):
        h = self.h
        h.deps.load_rules = lambda name: rules("demo-2", without_beta_input)
        h.run(page())
        h.deps.load_rules = lambda name: rules("demo-1")
        with self.assertNoLogs("silentflate", "WARNING"):   # same output: no SPEC 6.1 warning
            self.assertEqual(h.run(page()), 0)
        self.assertEqual(h.state()["baseline_snapshot_id"], self.first)   # reused, not duplicated
        self.assertEqual((h.count("snapshots"), h.count("changes")), (2, 0))
        self.assertVerifies()

    def test_reused_snapshot_is_loaded(self):
        # A rule file back at "demo-1" with other labels breaches SPEC 6.1.
        # The reused snapshot's rows are the baseline, so change records agree with them.
        h = self.h
        h.deps.load_rules = lambda name: rules("demo-2")
        h.run(page())

        def relabelled(body):
            return [dataclasses.replace(v, label=v.label.upper())
                    for v in demo_extractor.extract(body)]

        h.deps.load_rules = lambda name: rules("demo-1", relabelled)
        with self.assertLogs("silentflate", "WARNING") as logs:
            self.assertEqual(h.run(page(DEARER), page(DEARER)), 0)
        self.assertTrue(any("bump EXTRACTOR_VERSION" in line for line in logs.output))
        (change,) = h.rows("SELECT * FROM changes")
        self.assertEqual(change["before_snapshot_id"], self.first)
        self.assertEqual(load_value(change["before_json"]),
                         load_snapshot(h.db, self.first).values["alpha-flash/output"])
        problems = verify(h.deps)[0]
        self.assertTrue(problems)                     # the breach still shows, by re-extraction
        self.assertEqual([p for p in problems if p.startswith("change ")], [])

    def test_bump_with_same_output_writes_a_snapshot(self):
        # Documented in SPEC 9.2 and 12.3: the version is part of the
        # snapshot id, so a bump writes a full snapshot even when the root is unchanged,
        # and the export's as_of moves to it.
        h = self.h
        h.deps.load_rules = lambda name: rules("demo-2")
        self.assertEqual(h.run(page()), 0)
        old, new = (load_snapshot(h.db, i) for i in (self.first, h.state()["baseline_snapshot_id"]))
        self.assertNotEqual(old.snapshot_id, new.snapshot_id)
        self.assertEqual((old.root_hash, old.values), (new.root_hash, new.values))
        (created,) = h.rows("SELECT created_at FROM snapshots WHERE snapshot_id = ?",
                            (new.snapshot_id,))
        files = build_files(h.db, h.config.pages, h.clock.now(), fake_zone)
        self.assertEqual(json.loads(files["deadlines.json"])["as_of"], created["created_at"])

    def test_mass_removal_guard_applies_after_update(self):
        # Once the update has landed, the guard is back as before. In the bump run itself a
        # clean body that only trips the guard is a candidate rebaseline (SPEC 6.2 step 3,
        # test_bump_accepts_renamed_keys), so the bump gets a run of its own here.
        h = self.h
        h.deps.load_rules = lambda name: rules("demo-2")
        self.assertEqual(h.run(page()), 0)
        gone = BASE.split("## Beta Pro")[0] + "</pre>" + "<!-- " + "x" * len(BASE) + " -->"
        gone = gone.replace("Last updated: 2026-12-20 build 41", "").replace(
            "&lt;tr&gt;&lt;td&gt;Output&lt;/td&gt;&lt;td&gt;$3.00&lt;/td&gt;&lt;/tr&gt;", "")
        self.assertEqual(h.run(page(gone), page(gone)), 1)
        self.assertEqual(h.state()["status"], "BROKEN")
        self.assertEqual(h.count("changes"), 0)
        broken = h.rows("SELECT detail_json FROM incidents WHERE kind = 'EXTRACTOR_BROKEN'")
        self.assertEqual(json.loads(broken[0]["detail_json"])["reason"],
                         "3 of 5 baseline keys missing")   # last-updated is masked
        self.assertVerifies()

    def tamper(self, snapshot_id, key, old, new):
        """Rewrite one stored value, keeping its leaf hash and the snapshot root consistent."""
        h = self.h
        (item,) = h.rows("SELECT canonical FROM snapshot_values WHERE snapshot_id = ? AND key = ?",
                         (snapshot_id, key))
        canonical = item["canonical"].replace(old, new)
        self.assertNotEqual(canonical, item["canonical"])
        h.db.batch([("UPDATE snapshot_values SET canonical = ?, leaf_hash = ? "
                     "WHERE snapshot_id = ? AND key = ?",
                     (canonical, leaf_hash(key, canonical), snapshot_id, key))])
        snapshot = load_snapshot(h.db, snapshot_id)
        root = tree_of(snapshot.page_id, snapshot.values, snapshot.masked).root
        h.db.batch([("UPDATE snapshots SET root_hash = ? WHERE snapshot_id = ?",
                     (root, snapshot_id))])

    def test_verify_checks_rebaseline_roots(self):
        # verify used to skip the fetch-row root check for every
        # rebaseline snapshot; once its version is not current, nothing else checks it.
        h = self.h

        def new_layout_only(body):
            if "$3.00" in body:
                raise ValueError("old layout")
            return demo_extractor.extract(body)

        h.deps.load_rules = lambda name: rules("demo-2", new_layout_only)
        with self.assertLogs("silentflate", "WARNING"):
            h.run(page(DEARER))                              # the step 4 fallback
        fallback = h.state()["baseline_snapshot_id"]
        self.assertVerifies()
        h.deps.load_rules = lambda name: rules("demo-3")     # demo-2 is no longer current
        self.tamper(fallback, "alpha-flash/output", '"3.5"', '"0.5"')
        self.assertEqual(verify(h.deps)[0], [f"snapshot {fallback}: does not match its fetch row"])

        # A later bump that re-derives the fallback with the same
        # output gives a second snapshot with the fetch row's root. It must not cover for
        # a tampered original: only a snapshot made after the one with that root is exempt.
        self.h = h = Harness(self)
        h.run(page())
        h.deps.load_rules = lambda name: rules("demo-2", new_layout_only)
        with self.assertLogs("silentflate", "WARNING"):
            h.run(page(DEARER))                              # the step 4 fallback
        fallback = h.state()["baseline_snapshot_id"]
        h.deps.load_rules = lambda name: rules("demo-3")
        h.run(page(DEARER))                                  # re-derived: same fetch, same root
        rederived = h.state()["baseline_snapshot_id"]
        self.assertEqual(load_snapshot(h.db, rederived).root_hash,
                         load_snapshot(h.db, fallback).root_hash)
        self.assertVerifies()
        self.tamper(fallback, "alpha-flash/output", '"3.5"', '"0.5"')
        self.assertEqual(verify(h.deps)[0], [f"snapshot {fallback}: does not match its fetch row"])

        # A re-derived snapshot needs the snapshot its fetch row's root belongs to.
        self.h = h = Harness(self)
        h.run(page())
        original = h.state()["baseline_snapshot_id"]
        h.deps.load_rules = lambda name: rules("demo-2", without_beta_input)
        h.run(page())
        rederived = h.state()["baseline_snapshot_id"]
        self.assertVerifies()
        h.db.batch([("DELETE FROM snapshot_values WHERE snapshot_id = ?", (original,)),
                    ("DELETE FROM snapshots WHERE snapshot_id = ?", (original,))])
        self.assertEqual(verify(h.deps)[0],
                         [f"snapshot {rederived}: does not match its fetch row"])

    def test_rederive_drops_validators(self):
        # v1 ignores beta-pro/input, so the vendor's edit to it (B1) is
        # UNCHANGED and B1's etag is kept. v2 reads it; the bump run gets a 503 and accepts
        # no body. The next run must not send B1's etag: a 304 would stand for B1 while the
        # baseline is B0 under v2, and the edit would wait for the next 200.
        h = Harness(self)
        h.deps.load_rules = lambda name: rules("demo-1", without_beta_input)
        h.run(page(etag='"e0"'))
        edited = BASE.replace("$2.50", "$2.75")
        self.assertEqual(h.run(page(edited, etag='"e1"')), 0)
        self.assertEqual(h.count("changes"), 0)
        self.assertEqual(h.state()["etag"], '"e1"')

        h.deps.load_rules = lambda name: rules("demo-2")
        self.assertEqual(h.run(page("", status=503)), 0)
        rederived = load_snapshot(h.db, h.state()["baseline_snapshot_id"])
        self.assertEqual(rederived.extractor_version, "demo-2")
        state = h.state()
        self.assertEqual((state["etag"], state["last_modified"], state["last_raw_sha256"]),
                         (None, None, rederived.raw_sha256))

        self.assertEqual(h.run(page(edited, etag='"e1"'), page("", status=304)), 0)
        first, second = [hd for url, hd in h.fetcher.requests if url == PAGE_URL][-2:]
        self.assertNotIn("If-None-Match", first)
        self.assertEqual(second["If-None-Match"], '"e1"')      # the confirmation re-fetch
        self.assertEqual([(c["key"], c["label"]) for c in h.rows("SELECT * FROM changes")],
                         [("beta-pro/input", "PRICE_INCREASE")])
        self.assertEqual(h.state()["etag"], '"e1"')            # accepted again, with the change
        self.assertEqual(verify(h.deps)[0], [])

    def stuck_on_renamed(self):
        """Most keys renamed by the vendor: BROKEN under demo-1, and it stays so."""
        h = self.h
        self.assertEqual(h.run(page(RENAMED), page(RENAMED)), 1)
        self.assertEqual(h.run(page(RENAMED)), 1)            # already BROKEN: no re-fetch
        self.assertEqual(h.state()["status"], "BROKEN")
        self.assertEqual(h.events(), ["source.broken"])
        self.assertEqual(h.sleeper.slept, [120])
        h.deps.load_rules = lambda name: rules("demo-2")     # same code, version bumped

    def test_bump_accepts_renamed_keys(self):
        h = self.h
        self.stuck_on_renamed()
        self.assertEqual(h.run(page(RENAMED), page(RENAMED)), 0)
        self.assertEqual(h.sleeper.slept, [120, 120])        # re-fetched although BROKEN
        self.assertEqual(h.state()["status"], "OK")
        self.assertEqual(h.count("changes"), 0)
        self.assertEqual(h.events(), ["source.broken", "source.recovered"])
        first, second = h.rows("SELECT fetch_id, raw_sha256, outcome FROM fetches "
                               "ORDER BY fetch_id DESC LIMIT 2")[::-1]
        self.assertEqual((first["outcome"], second["outcome"]), ("REBASELINE", "CONFIRMED"))
        snapshot = load_snapshot(h.db, h.state()["baseline_snapshot_id"])
        self.assertEqual((snapshot.extractor_version, snapshot.fetch_id, snapshot.raw_sha256),
                         ("demo-2", first["fetch_id"], first["raw_sha256"]))
        self.assertEqual(sorted(snapshot.values), sorted(
            k.replace("alpha-flash/", "alpha-flash-2/").replace("beta-pro/", "beta-pro-2/")
            for k in load_snapshot(h.db, self.first).values))
        self.assertEqual(h.rows("SELECT reason FROM snapshots ORDER BY created_at, rowid"),
                         [{"reason": "baseline"}, {"reason": "rebaseline"},
                          {"reason": "rebaseline"}])
        self.assertEqual(h.incidents(), ["EXTRACTOR_BROKEN", "EXTRACTOR_UPDATED",
                                         "EXTRACTOR_UPDATED", "SOURCE_RECOVERED"])
        old = ["alpha-flash/input", "alpha-flash/output", "alpha-flash/requests-per-minute",
               "beta-pro/input", "beta-pro/output"]             # last-updated is masked
        self.assertEqual(self.detail(), {
            "from": "demo-1", "to": "demo-2", "baseline_reextracted": True,
            "appeared": [k.replace("-flash/", "-flash-2/").replace("-pro/", "-pro-2/")
                         for k in old],
            "disappeared": old, "changed": [],
            "guard_tripped": True, "reason": "5 of 5 baseline keys missing"})
        self.assertVerifies()

        self.assertEqual(h.run(page(RENAMED)), 0)            # out of the trap for good
        self.assertEqual(h.rows("SELECT outcome FROM fetches ORDER BY fetch_id DESC LIMIT 1"),
                         [{"outcome": "UNCHANGED"}])
        self.assertEqual(h.events(), ["source.broken", "source.recovered"])

    def test_guarded_rebaseline_keeps_validators(self):
        # The re-derive drops the validators; the body the guarded rebaseline
        # accepts brings its own, so the next request is conditional again.
        h = self.h
        self.stuck_on_renamed()
        h.run(page(RENAMED, etag='"r1"'), page(RENAMED, etag='"r1"'))
        state = h.state()
        accepted = h.rows("SELECT raw_sha256 FROM fetches ORDER BY fetch_id DESC LIMIT 1")[0]
        self.assertEqual((state["etag"], state["last_raw_sha256"]),
                         ('"r1"', accepted["raw_sha256"]))
        h.run(page(b"", status=304))
        sent = [headers for url, headers in h.fetcher.requests if url == PAGE_URL]
        self.assertEqual(sent[-1]["If-None-Match"], '"r1"')
        self.assertEqual(h.rows("SELECT outcome FROM fetches ORDER BY fetch_id DESC LIMIT 1"),
                         [{"outcome": "NOT_MODIFIED"}])

    def test_bump_rename_flaps(self):
        h = self.h
        self.stuck_on_renamed()
        self.assertEqual(h.run(page(RENAMED), page()), 1)    # the re-fetch gets the old body
        self.assertEqual(h.sleeper.slept, [120, 120])
        self.assertEqual(h.rows("SELECT outcome FROM fetches ORDER BY fetch_id DESC LIMIT 2"),
                         [{"outcome": "POSSIBLE_AB"}, {"outcome": "CANDIDATE"}])
        self.assertEqual(h.incidents(), ["EXTRACTOR_BROKEN", "EXTRACTOR_UPDATED", "POSSIBLE_AB"])
        self.assertEqual(h.count("changes"), 0)
        snapshot = load_snapshot(h.db, h.state()["baseline_snapshot_id"])  # re-derived, kept
        self.assertEqual((snapshot.extractor_version, snapshot.raw_sha256),
                         ("demo-2", load_snapshot(h.db, self.first).raw_sha256))
        self.assertNotIn("guard_tripped", self.detail())
        # Mixed evidence does not end BROKEN: no source.recovered, so no broken/recovered churn.
        self.assertEqual(h.state()["status"], "BROKEN")
        self.assertEqual(h.events(), ["source.broken"])
        self.assertVerifies()

        # The version no longer changes: still BROKEN, no re-fetch and no new alert.
        self.assertEqual(h.run(page(RENAMED)), 1)
        self.assertEqual((h.sleeper.slept, h.events()), ([120, 120], ["source.broken"]))

        # Another bump, once the vendor serves the renamed page steadily, gets it out.
        h.deps.load_rules = lambda name: rules("demo-3")
        self.assertEqual(h.run(page(RENAMED), page(RENAMED)), 0)
        self.assertEqual(h.state()["status"], "OK")
        self.assertEqual(h.events(), ["source.broken", "source.recovered"])
        self.assertEqual((self.detail()["from"], self.detail()["guard_tripped"]),
                         ("demo-2", True))
        self.assertVerifies()

    def test_bump_guard_on_shrunk_body_stays_degraded(self):
        h = self.h
        small = RENAMED[RENAMED.index("<pre"):RENAMED.index("## Beta Pro")] + "</pre>"
        self.assertLess(len(small), len(BASE) / 2)
        h.deps.load_rules = lambda name: rules("demo-2")
        self.assertEqual(h.run(page(small)), 0)
        self.assertEqual(h.sleeper.slept, [])
        self.assertEqual((h.state()["status"], h.state()["consecutive_degraded"]),
                         ("DEGRADED", 1))
        self.assertEqual(h.incidents(), ["EXTRACTOR_UPDATED"])   # step 1 only
        self.assertEqual(load_snapshot(h.db, h.state()["baseline_snapshot_id"]).raw_sha256,
                         load_snapshot(h.db, self.first).raw_sha256)
        self.assertVerifies()


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)

    def test_rule_file_that_does_not_load(self):
        h = self.h
        h.run(page())
        good = h.deps.load_rules

        def bad(name):
            raise SyntaxError("invalid syntax")

        h.deps.load_rules = bad
        with self.assertLogs("silentflate", "ERROR"):
            self.assertEqual(h.run(), 1)
            self.assertEqual(h.run(), 1)
        self.assertEqual(h.state()["status"], "BROKEN")
        self.assertEqual((h.incidents(), h.events()), (["EXTRACTOR_BROKEN"], ["source.broken"]))
        h.deps.load_rules = good
        self.assertEqual(h.run(page()), 0)
        self.assertEqual(h.events(), ["source.broken", "source.recovered"])

    def test_unblocked_page_recovers(self):
        h = self.h
        h.fetcher.add(ROBOTS_URL, FetchResult(ROBOTS_URL, 503))
        with self.assertLogs("silentflate", "WARNING"):
            self.assertEqual(h.run(), 1)
        self.assertEqual(h.run(page()), 0)
        self.assertEqual(h.events(), ["source.blocked", "source.recovered"])

    def test_retry_after_is_capped_and_utc(self):
        h = self.h
        for value, expected in (("999999999", "2026-12-21T13:00:00Z"),
                                ("Sun, 20 Dec 2026 15:00:00 -0000", "2026-12-20T15:00:00Z")):
            h.clock.set("2026-12-20T12:00:00+00:00")
            h.db.batch([("UPDATE page_state SET retry_after = NULL", ())])
            with self.assertLogs("silentflate", "WARNING"):
                h.run(page("", 429, retry_after=value))
            self.assertEqual(h.state()["retry_after"], expected)


if __name__ == "__main__":
    unittest.main()
