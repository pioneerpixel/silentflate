import contextlib
import dataclasses
import gzip
import io
import types
import unittest
from unittest import mock

import demo_extractor
from silentflate import notify
from silentflate.cli import main
from silentflate.model import FetchResult

from fakes import Harness, PAGE_URL, ROBOTS_URL, fake_zone, fixture, page

DEARER = fixture("pricing.html").replace("$3.00", "$3.50")
TOML = """
confirm_delay_s = 0
[[page]]
id = "demo"
vendor = "example"
url = "%s"
extractor = "demo_extractor"
[archive]
enabled = false
[webhook]
url = "%s"
"""


class CliTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)
        self.toml = self.h.dir / "silentflate.toml"
        self.write_config()

    def write_config(self, webhook=""):
        self.toml.write_text(TOML % (PAGE_URL, webhook), encoding="utf-8")

    def cli(self, *argv):
        deps = self.h.deps
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(["--config", str(self.toml), *argv], db=deps.db, rawstore=deps.rawstore,
                        fetcher=deps.fetcher, clock=deps.clock, sleeper=deps.sleeper,
                        poster=deps.poster, publisher=None, resolve=fake_zone, env=deps.env)
        return code, out.getvalue()

    def two_runs(self):
        self.h.fetcher.add(PAGE_URL, page())
        self.assertEqual(self.cli("run")[0], 0)
        self.h.clock.advance(hours=1)
        self.h.fetcher.add(PAGE_URL, page(DEARER), page(DEARER))
        self.assertEqual(self.cli("run", "--no-publish", "--page", "demo")[0], 0)

    def test_status_search_export(self):
        self.assertIn("never run", self.cli("status")[1])
        self.two_runs()
        code, out = self.cli("status")
        self.assertEqual(code, 0)
        for part in ("demo: OK", "last fetch:", "baseline:", "outbox: held 1, pending 0, dead 0"):
            self.assertIn(part, out)
        for query in ("alpha", "PRICE_INCREASE", "alpha-flash/output", '"unbalanced'):
            self.assertEqual(self.cli("search", query)[0], 0, query)
        self.assertIn("3 -> 3.5", self.cli("search", "alpha")[1])
        self.assertIn("0 change(s)", self.cli("search", "zebra")[1])
        self.assertEqual(self.cli("export", "--no-publish"), (0, "changed: nothing\n"))

    def test_status_shows_baseline_body_age(self):
        # A version bump writes a new snapshot, but its body is the one fetched earlier.
        h = self.h
        h.run(page())                                        # 13:00, the body
        h.deps.load_rules = lambda name: types.SimpleNamespace(
            EXTRACTOR_VERSION="demo-2", MIN_VALUES=1, extract=demo_extractor.extract,
            VOLATILE_KEYS=demo_extractor.VOLATILE_KEYS)
        h.run(page(), hours=5)                               # 18:00, the rebaseline snapshot
        out = self.cli("status")[1]
        self.assertIn("  baseline: body fetched 2026-12-20T13:00:00Z (5 h old); "
                      "rebaseline snapshot 2026-12-20T18:00:00Z\n", out)

    def test_status_names_a_dropped_early_tidy(self):
        """SPEC 6.2: a bump that changes a tidied value's form loses its boundary alert."""
        h = self.h
        tidied = fixture("pricing.html").replace(
            "$0.75 through December 31, 2026. / $1.50 starting January 1, 2027.", "$1.50")
        h.run(page())
        h.clock.set("2026-12-31T12:00:00+00:00")
        h.run(page(tidied), page(tidied))
        self.assertNotIn("warning", self.cli("status")[1])
        extract = demo_extractor.extract

        def rescaled(body):
            return [dataclasses.replace(v, unit="per_1k_tokens") for v in extract(body)]

        with mock.patch.object(demo_extractor, "EXTRACTOR_VERSION", "demo-2"), \
                mock.patch.object(demo_extractor, "extract", rescaled):
            with self.assertLogs("silentflate", "WARNING") as logs:
                h.run(page(tidied))
        self.assertIn("dropped the early tidy of alpha-flash/input", "\n".join(logs.output))
        self.assertIn("warning: a rule-file update dropped the early tidy of alpha-flash/input; "
                      "its boundary on 2027-01-01 will not alert", self.cli("status")[1])
        h.clock.set("2027-01-01T08:00:00+00:00")              # the boundary has passed
        self.assertNotIn("warning", self.cli("status")[1])

    def test_status_with_a_missing_fetch_row(self):
        # The baseline's age comes from its fetch row; without one, status says so.
        h = self.h
        h.run(page())
        h.db.conn.execute("PRAGMA foreign_keys=OFF")
        h.db.batch([("DELETE FROM fetches", ())])
        h.db.conn.execute("PRAGMA foreign_keys=ON")
        out = self.cli("status")[1]
        self.assertIn("  baseline: body fetch row missing; baseline snapshot "
                      "2026-12-20T13:00:00Z\n", out)

    def test_usage_errors_exit_2(self):
        for argv in ([], ["bogus"], ["replay"], ["run", "--page", "nope"],
                     ["robots-check", "http://example.test/"]):
            self.assertEqual(self.cli(*argv)[0], 2, argv)
        self.write_config("https://hooks.example.test/")
        self.assertEqual(self.cli("replay", "--since", "x")[0], 2)

    def test_status_shows_open_incidents(self):
        broken = page(fixture("redesign.html"))
        self.h.fetcher.add(PAGE_URL, broken, broken)
        with self.assertLogs("silentflate", "ERROR"):
            self.assertEqual(self.cli("run")[0], 1)
        self.assertIn("open incident: EXTRACTOR_BROKEN", self.cli("status")[1])

    def test_replay(self):
        self.two_runs()
        self.assertEqual(self.cli("replay", "--since", "2026-01-01T00:00:00Z")[0], 2)  # no URL
        self.write_config("https://hooks.example.test/")
        code, out = self.cli("replay", "--since", "2026-01-01T00:00:00Z")
        self.assertEqual((code, len(self.h.poster.posts)), (0, 1), out)
        change = self.h.rows("SELECT change_id FROM changes")[0]["change_id"]
        self.assertEqual(self.cli("replay", "--change", change)[0], 0)
        ids = [p[1]["webhook-id"] for p in self.h.poster.posts]
        self.assertEqual(ids, ["msg_" + change] * 2)
        self.assertEqual(self.cli("replay", "--change", "unknown")[0], 1)
        self.assertEqual(self.h.rows("SELECT COUNT(*) AS n FROM runs WHERE kind = 'replay'"),
                         [{"n": 3}])

    def test_replay_with_receiver_down(self):
        # A pass stops at the first network error, and
        # the untouched messages (attempts 0) were not counted: "1 not delivered" for 5.
        h = self.h
        for i in range(5):
            h.db.batch([notify.enqueue_statement(f"msg_{i}", "value.changed", {"n": i},
                                                 h.clock.now(), False)])
        self.write_config("https://hooks.example.test/")
        h.poster.replies = [OSError("connection refused")]
        code, out = self.cli("replay", "--since", "2026-01-01T00:00:00Z")
        self.assertEqual(code, 1, out)
        self.assertIn("replayed 5 message(s), 5 not delivered", out)
        self.assertEqual(len(h.poster.posts), 1)
        code, out = self.cli("replay", "--since", "2026-01-01T00:00:00Z")   # receiver back
        self.assertEqual(code, 0, out)
        self.assertIn("replayed 5 message(s), 0 not delivered", out)

    def test_robots_check(self):
        self.h.fetcher.add(ROBOTS_URL, FetchResult(
            ROBOTS_URL, 200, {}, b"User-agent: *\nDisallow: /private\n"))
        code, out = self.cli("robots-check", "https://example.test/private/x")
        self.assertEqual(code, 1)
        for part in ("group: *", "rule: Disallow: /private", "disallowed"):
            self.assertIn(part, out)
        code, out = self.cli("robots-check", PAGE_URL)
        self.assertEqual(code, 0)
        self.assertIn("allowed", out)

    def test_source_that_is_not_read(self):
        def state(name):
            self.toml.write_text((TOML % (PAGE_URL, "")).replace(
                "[archive]", f'state = "{name}"\n[archive]'), encoding="utf-8")

        state("awaiting permission")
        self.assertIn("demo: never run (awaiting permission, last checked never)",
                      self.cli("status")[1])
        self.write_config()
        self.two_runs()
        state("paused")
        sent = len(self.h.fetcher.requests)
        code, out = self.cli("status")
        self.assertEqual(code, 0)
        self.assertIn("demo: OK (paused, last checked 2026-12-20T13:00:00Z)", out)
        for argv in (["run"], ["run", "--page", "demo"], ["run", "--watch-only"], ["export"],
                     ["verify"], ["search", "alpha"]):
            self.assertEqual(self.cli(*argv)[0], 0, argv)
        code, out = self.cli("robots-check", PAGE_URL)
        self.assertEqual((code, out.strip()),
                         (2, "demo is paused: nothing is asked of example.test"))
        self.assertEqual(len(self.h.fetcher.requests), sent)

    def test_verify(self):
        self.two_runs()
        self.h.clock.advance(days=20)
        self.h.fetcher.add(PAGE_URL, page(DEARER))
        self.cli("run")                                  # adds a schedule change
        self.assertEqual(self.h.count("changes"), 2)
        self.assertEqual(self.cli("verify"), (0, "verify: 0 problem(s)\n"))
        self.assertEqual(self.cli("verify", "--page", "demo")[0], 0)

        def tampered(statement, undo):
            self.h.db.batch([(statement, ())])
            code, out = self.cli("verify")
            self.assertEqual(code, 1, statement)
            self.assertIn("FAIL", out)
            self.h.db.batch([(undo, ())])
            self.assertEqual(self.cli("verify")[0], 0, undo)

        tampered("UPDATE snapshot_values SET canonical = replace(canonical, '\"3\"', '\"9\"')",
                 "UPDATE snapshot_values SET canonical = replace(canonical, '\"9\"', '\"3\"')")
        tampered("UPDATE snapshot_values SET leaf_hash = 'x' || leaf_hash",
                 "UPDATE snapshot_values SET leaf_hash = substr(leaf_hash, 2)")
        tampered("UPDATE snapshots SET root_hash = 'x' || root_hash",
                 "UPDATE snapshots SET root_hash = substr(root_hash, 2)")
        tampered("UPDATE changes SET after_json = replace(after_json, '\"3.5\"', '\"1\"')",
                 "UPDATE changes SET after_json = replace(after_json, '\"1\"', '\"3.5\"')")
        tampered("UPDATE changes SET label = 'x' || label",
                 "UPDATE changes SET label = substr(label, 2)")

        raw = next((self.h.dir / "data" / "raw").rglob("*.gz"))
        original = raw.read_bytes()
        raw.write_bytes(gzip.compress(b"<html>rewritten</html>"))
        code, out = self.cli("verify")
        self.assertEqual(code, 1)
        self.assertIn("does not match its hash", out)
        raw.write_bytes(original)
        self.assertEqual(self.cli("verify")[0], 0)


if __name__ == "__main__":
    unittest.main()
