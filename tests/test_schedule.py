import subprocess
import sys
import unittest
from datetime import timedelta
from pathlib import Path

from silentflate.clock import iso
from silentflate.pipeline import in_watch_window, run, run_lock

from fakes import Harness, PAGE_URL, fixture, page

ROOT = Path(__file__).resolve().parents[1]


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self, watch_window=[
            {"start": "2026-12-25T10:00:00Z", "end": "2026-12-25T11:00:00Z"}])

    def inside(self, text):
        self.h.clock.set(text + "+00:00")
        return in_watch_window(self.h.deps, "demo", self.h.clock.now())

    def test_windows(self):
        self.assertFalse(self.inside("2027-01-01T00:00:00"))   # no baseline yet
        self.h.clock.set("2026-12-20T12:00:00+00:00")
        self.h.run(page())
        self.assertFalse(self.inside("2026-12-31T23:59:00"))
        self.assertTrue(self.inside("2027-01-01T00:00:00"))
        self.assertTrue(self.inside("2027-01-01T08:59:00"))    # covers midnight Pacific
        self.assertFalse(self.inside("2027-01-01T09:00:00"))
        self.assertFalse(self.inside("2027-01-02T01:00:00"))
        self.assertTrue(self.inside("2026-12-25T10:30:00"))    # manual

    def test_window_after_an_early_tidy(self):
        """The tidied page no longer shows the boundary; the watch still covers its day."""
        self.h.run(page())
        tidied = fixture("pricing.html").replace(
            "$0.75 through December 31, 2026. / $1.50 starting January 1, 2027.", "$1.50")
        self.h.clock.set("2026-12-31T12:00:00+00:00")
        self.h.run(page(tidied), page(tidied))
        self.assertTrue(self.inside("2027-01-01T03:00:00"))
        self.assertFalse(self.inside("2027-01-02T03:00:00"))

    def test_watch_only_fetches_inside_a_window_only(self):
        h = self.h
        h.run(page())
        asked = h.fetcher.urls().count(PAGE_URL)
        h.run(watch_only=True)
        self.assertEqual(h.fetcher.urls().count(PAGE_URL), asked)
        h.clock.set("2027-01-01T08:05:00+00:00")
        h.run(page(), hours=0, watch_only=True)
        self.assertEqual(h.fetcher.urls().count(PAGE_URL), asked + 1)
        self.assertEqual(h.rows("SELECT kind FROM runs ORDER BY run_id DESC LIMIT 1"),
                         [{"kind": "watch"}])

    def test_watch_run_still_evaluates_the_schedule(self):
        h = self.h
        h.run(page())
        h.clock.set("2027-01-02T12:00:00+00:00")      # outside every window
        h.run(hours=0, watch_only=True)
        self.assertEqual(h.rows("SELECT cause FROM changes"), [{"cause": "schedule"}])

    def test_runs_never_overlap(self):
        lock = self.h.config.data_dir / "run.lock"
        probe = ("import sys; from silentflate.pipeline import run_lock\n"
                 "with run_lock(sys.argv[1]) as ok: print(ok)")

        def other_process():
            return subprocess.run([sys.executable, "-c", probe, str(lock)], cwd=ROOT,
                                  capture_output=True, text=True, check=True).stdout.strip()

        with run_lock(lock) as locked:
            self.assertTrue(locked)
            self.assertEqual(other_process(), "False")
            with self.assertLogs("silentflate", "WARNING"):
                self.assertEqual(run(self.h.deps), 0)
            self.assertEqual(self.h.fetcher.requests, [])
        self.assertEqual(other_process(), "True")


    def test_stuck_lock_holder_needs_attention(self):
        # A run that hung while holding the lock used to make every later run exit 0
        # with an info line, so pages silently stopped being fetched.
        h = self.h
        lock = h.config.data_dir / "run.lock"
        for minutes, code, level in ((10, 0, "WARNING"), (61, 1, "ERROR")):
            started = iso(h.clock.now() - timedelta(minutes=minutes))
            h.db.batch([("INSERT OR REPLACE INTO runs (run_id, kind, started_at) "
                         "VALUES (1, 'full', ?)", (started,))])
            with run_lock(lock) as locked:
                self.assertTrue(locked)
                with self.assertLogs("silentflate", level) as logs:
                    self.assertEqual(run(h.deps), code, minutes)
            self.assertTrue(all(r.levelname == level for r in logs.records), logs.output)
        self.assertEqual(h.fetcher.requests, [])


if __name__ == "__main__":
    unittest.main()
