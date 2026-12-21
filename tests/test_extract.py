import types
import unittest
from unittest import mock

from silentflate import extract
from silentflate.extract import ExtractionError, RuleFileError, load_rules, run_extraction
from silentflate.model import RawValue, Segment

from fakes import fixture


def rules(values, minimum=1, volatile=()):
    return types.SimpleNamespace(EXTRACTOR_VERSION="1", MIN_VALUES=minimum,
                                 VOLATILE_KEYS=list(volatile), extract=lambda body: values)


class ExtractTest(unittest.TestCase):
    def test_zone_list_is_read_once(self):
        # available_timezones() walks the tz database; it ran on every extraction.
        extract._zones.cache_clear()
        self.addCleanup(extract._zones.cache_clear)
        demo = load_rules("demo_extractor")
        real = extract.zoneinfo.available_timezones
        with mock.patch.object(extract.zoneinfo, "available_timezones", wraps=real) as spy:
            for _ in range(3):
                run_extraction(demo, fixture("pricing.html"))
        self.assertEqual(spy.call_count, 1)

    def test_demo_extractor_on_fixtures(self):
        demo = load_rules("demo_extractor")
        values, masked = run_extraction(demo, fixture("pricing.html"))
        self.assertEqual(len(values), 6)
        self.assertEqual(masked, {"alpha-flash/last-updated"})
        entry = values["alpha-flash/input"]
        self.assertEqual(entry.tz, "America/Los_Angeles")
        self.assertEqual([s.to_dict() for s in entry.timeline], [
            {"value": "0.75", "from": None, "until": "2026-12-31"},
            {"value": "1.5", "from": "2027-01-01", "until": None}])
        self.assertEqual(values["alpha-flash/requests-per-minute"].timeline[0].value, "1000")
        plans, _ = run_extraction(demo, fixture("astro.html"))
        self.assertEqual(sorted(plans),
                         ["plans/scale-co", "plans/starter-plan", "plans/team-plus-plan"])
        for name in ("redesign.html", "error.html"):
            with self.assertRaises(ExtractionError):
                run_extraction(demo, fixture(name))

    def test_output_is_validated(self):
        good = RawValue("a", "price", text="1")
        for bad in (
            [RawValue("A b", "price", text="1")],
            [good, good],
            [RawValue("a", "price", timeline=[Segment("1"), Segment("2")])],
            [RawValue("a", "price")],
            [RawValue("a", "price", text="1", timeline=[Segment("1")])],
            [RawValue("a", "colour", text="1")],
            [RawValue("a", "price", currency="dollars", text="1")],
            [RawValue("a", "price", timeline=[Segment(1.5)])],
            ["not a value"],
            [],
        ):
            with self.assertRaises(ExtractionError):
                run_extraction(rules(bad), "")

    def test_rule_file_that_raises(self):
        def boom(body):
            raise KeyError("missing")

        broken = rules([])
        broken.extract = boom
        with self.assertRaises(ExtractionError):
            run_extraction(broken, "")

    def test_contract(self):
        with self.assertRaises(RuleFileError):
            load_rules("fakes")
        with self.assertRaises(ImportError):
            load_rules("extractors.not_written_yet")


if __name__ == "__main__":
    unittest.main()
