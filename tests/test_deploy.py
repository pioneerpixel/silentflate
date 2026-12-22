import configparser
import contextlib
import dataclasses
import importlib.util
import io
import unittest
from pathlib import Path
from unittest import mock

import demo_extractor
from silentflate import config, pipeline

from fakes import Harness, PAGE_URL, fake_zone, fixture, page

ROOT = Path(__file__).resolve().parents[1]
EXTRACT = demo_extractor.extract


def unit(name):
    parser = configparser.ConfigParser(interpolation=None, strict=True)
    parser.optionxform = str
    parser.read_string((ROOT / "deploy" / name).read_text(encoding="utf-8"))
    return parser


class DeployTest(unittest.TestCase):
    def test_hourly_timer(self):
        timer = unit("silentflate.timer")["Timer"]
        self.assertEqual(timer["OnCalendar"], "*-*-* *:17:00")
        self.assertEqual(timer["RandomizedDelaySec"], "5m")
        self.assertEqual(timer["Persistent"], "true")
        self.assertEqual(timer["Unit"], "silentflate.service")

    def test_watch_timer(self):
        timer = unit("silentflate-watch.timer")["Timer"]
        self.assertEqual(timer["OnCalendar"], "*-*-* *:00/15:00")
        self.assertEqual(timer["Unit"], "silentflate-watch.service")

    def test_services(self):
        for name, ending in (("silentflate.service", "-m silentflate run"),
                             ("silentflate-watch.service", "-m silentflate run --watch-only")):
            service = unit(name)["Service"]
            self.assertEqual(service["Type"], "oneshot")
            self.assertTrue(service["ExecStart"].endswith(ending), name)

    def test_example_config(self):
        self.assertEqual(len(config.load(ROOT / "silentflate.example.toml").pages), 5)


def _load_dryrun():
    spec = importlib.util.spec_from_file_location("dryrun", ROOT / "deploy" / "dryrun.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dryrun = _load_dryrun()
DRY_TOML = """
confirm_delay_s = 0
[[page]]
id = "demo"
vendor = "example"
url = "%s"
extractor = "demo_extractor"
[archive]
enabled = false
"""


class DryRunTest(unittest.TestCase):
    """The dry run checks each change against the baseline
    timelines, so a wrong or missing schedule change makes it exit 1."""

    def setUp(self):
        self.h = Harness(self)
        self.toml = self.h.dir / "silentflate.toml"
        self.toml.write_text(DRY_TOML % PAGE_URL, encoding="utf-8")
        self.h.run(page())          # baseline at 2026-12-20T13:00Z
        # The fixture's alpha-flash/input goes 0.75 -> 1.5 on 2027-01-01, Pacific time.
        self.instants = ["2027-01-01T07:00:00Z", "2027-01-01T09:00:00Z"]

    def dry(self, *instants):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = dryrun.main(["--config", str(self.toml), *instants], resolve=fake_zone)
        return code, out.getvalue()

    def test_dryrun_checks_expectations(self):
        code, out = self.dry(*self.instants)
        self.assertEqual(code, 0, out)
        self.assertIn("demo schedule PRICE_INCREASE alpha-flash/input: 0.75 -> 1.5 "
                      "(effective 2027-01-01T08:00:00Z)", out)
        self.assertIn("differences from the baseline timelines: 0", out)
        self.assertEqual(self.h.count("changes"), 0)          # the real database is untouched

    def test_sources_that_are_not_read_are_left_out(self):
        waiting = ('state = "paused"\n[[page]]\nid = "other"\nvendor = "example"\n'
                   'url = "https://other.test/"\nstate = "awaiting permission"\n[archive]')
        self.toml.write_text((DRY_TOML % PAGE_URL).replace("[archive]", waiting),
                             encoding="utf-8")
        code, out = self.dry(*self.instants)
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("exit 0, 0 new change(s)"), 2)
        self.assertIn("demo: OK (paused, last checked 2026-12-20T13:00:00Z)", out)
        self.assertIn("verify: 0 problem(s)", out)

    def test_wrong_label_is_reported(self):
        real = pipeline.schedule_label

        def swapped(value, before, after):
            label = real(value, before, after)
            return {"PRICE_INCREASE": "PRICE_DECREASE"}.get(label, label)

        with mock.patch.object(pipeline, "schedule_label", swapped):
            code, out = self.dry(*self.instants)
        self.assertEqual(code, 1, out)
        self.assertIn("DIFFERENCE demo alpha-flash/input: recorded", out)
        self.assertIn("differences from the baseline timelines: 1", out)

    def test_missing_change_is_reported(self):
        real = pipeline.crossings

        def dropped(value, last, now, resolve):
            return [] if value.key == "alpha-flash/input" else real(value, last, now, resolve)

        with mock.patch.object(pipeline, "crossings", dropped):
            code, out = self.dry(*self.instants)
        self.assertEqual(code, 1, out)
        self.assertIn("DIFFERENCE demo alpha-flash/input: missing PRICE_INCREASE "
                      "effective 2027-01-01T08:00:00Z", out)

    def test_early_tidy_is_predicted(self):
        # The tidied page no longer shows the boundary; the timeline the early tidy
        # left in force still predicts the schedule change.
        tidied = fixture("pricing.html").replace(
            "$0.75 through December 31, 2026. / $1.50 starting January 1, 2027.", "$1.50")
        self.h.clock.set("2026-12-31T22:00:00+00:00")
        self.h.run(page(tidied), page(tidied))      # 23:00Z, still December 31 in the zone
        code, out = self.dry(*self.instants)
        self.assertEqual(code, 0, out)
        self.assertIn("demo schedule PRICE_INCREASE alpha-flash/input: 0.75 -> 1.5 "
                      "(effective 2027-01-01T08:00:00Z)", out)
        self.assertIn("differences from the baseline timelines: 0", out)

    def test_early_end_is_predicted(self):
        # A notice removed before its end date is no longer in the baseline; the line it
        # left in force still predicts its end.
        with_notice = fixture("pricing.html").replace(
            "All dates are in Pacific time.", "All dates are in Pacific time.\n\n"
            "NOTICE: The Law model is available until December 31, 2026.")
        self.h.run(page(with_notice), page(with_notice))
        self.h.clock.set("2026-12-31T12:00:00+00:00")
        self.h.run(page(), page())
        self.assertEqual([r["label"] for r in self.h.rows(
            "SELECT label FROM changes WHERE key LIKE 'notices/%' ORDER BY rowid")],
            ["VALUE_ADDED", "SCHEDULE_TIDIED"])
        code, out = self.dry(*self.instants)
        self.assertEqual(code, 0, out)
        self.assertIn("demo schedule VALUE_CHANGED notices/", out)
        self.assertIn("-> - (effective 2027-01-01T00:00:00Z)", out)
        self.assertIn("differences from the baseline timelines: 0", out)

    def test_dropped_early_tidy_is_reported(self):
        tidied = fixture("pricing.html").replace(
            "$0.75 through December 31, 2026. / $1.50 starting January 1, 2027.", "$1.50")
        self.h.clock.set("2026-12-31T12:00:00+00:00")
        self.h.run(page(tidied), page(tidied))

        def renamed(body):
            return [dataclasses.replace(v, key=v.key.replace("alpha-flash/", "alpha/"))
                    for v in EXTRACT(body)]

        with mock.patch.object(demo_extractor, "EXTRACTOR_VERSION", "demo-2"), \
                mock.patch.object(demo_extractor, "extract", renamed):
            self.h.run(page(tidied))
            code, out = self.dry(*self.instants)
        self.assertEqual(code, 1, out)
        self.assertIn("DIFFERENCE demo alpha-flash/input: a rule-file update dropped its early "
                      "tidy; the boundary on 2027-01-01 will not alert", out)

    def test_stale_instant_warns(self):
        code, out = self.dry("2026-12-01T00:00:00Z")
        self.assertIn("2026-12-01T00:00:00Z is not after the last evaluation of demo", out)

    def test_dryrun_leaves_data_folder_alone(self):
        # The read-only open left -wal and -shm files behind.
        self.h.db.close()                  # no real run has the database open
        data = self.h.config.data_dir

        def files():
            return {p.relative_to(data).as_posix(): p.read_bytes()
                    for p in sorted(data.rglob("*")) if p.is_file()}

        before = files()
        self.assertNotIn("silentflate.db-wal", before)
        code, out = self.dry(*self.instants)
        self.assertEqual(code, 0, out)
        self.assertEqual(files(), before)

    def test_bad_config_exits_2(self):
        self.toml.write_text("data_dir = 1\n", encoding="utf-8")
        code, out = self.dry()
        self.assertEqual(code, 2)
        self.assertIn("config error", out)

    def test_default_instants_cross_the_pacific_boundary(self):
        self.assertIn("2027-03-01T07:00:00Z", dryrun.INSTANTS)
        self.assertIn("2027-03-01T09:00:00Z", dryrun.INSTANTS)


if __name__ == "__main__":
    unittest.main()
