import unittest
import zoneinfo
from datetime import datetime, timezone

from silentflate.model import (
    ModelError, Segment, Value, boundary_dates, effective_value, order_segments, valid_key,
)

from fakes import fake_zone


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def value(tz=None):
    return Value("a/b", "price", None, "USD", tz, order_segments(
        [Segment("1.5", "2027-01-01"), Segment("0.75", None, "2026-12-31")]), "A")


class ModelTest(unittest.TestCase):
    def test_keys(self):
        self.assertTrue(valid_key("gemini-3.8-flash/standard/paid/input"))
        for bad in ("", "A", "a//b", "/a", "a/", "-a", "a b", "a/.b", None):
            self.assertFalse(valid_key(bad), bad)

    def test_ordering_and_overlap(self):
        self.assertEqual([s.value for s in value().timeline], ["0.75", "1.5"])
        for bad in (
            [Segment("1"), Segment("2")],
            [Segment("1", None, "2027-01-01"), Segment("2", "2027-01-01")],
            [Segment("1", "2026-01-01"), Segment("2", "2027-01-01")],
            [Segment("1", "2027-01-02", "2027-01-01")],
            [Segment("1", "2027-02-30")],
            [],
        ):
            with self.assertRaises(ModelError):
                order_segments(bad)

    def test_effective_value_utc_basis(self):
        self.assertEqual(effective_value(value(), at("2026-12-31T23:59:59")), "0.75")
        self.assertEqual(effective_value(value(), at("2027-01-01T00:00:00")), "1.5")
        self.assertEqual(value().to_record()["boundary_basis"], "UTC")
        self.assertIsNone(value().to_record()["tz"])

    def test_effective_value_in_page_zone(self):
        zoned = value("America/Los_Angeles")
        self.assertEqual(effective_value(zoned, at("2027-01-01T07:59:59"), fake_zone), "0.75")
        self.assertEqual(effective_value(zoned, at("2027-01-01T08:00:00"), fake_zone), "1.5")

    @unittest.skipUnless(zoneinfo.available_timezones(), "no time zone database")
    def test_effective_value_with_real_zone(self):
        zoned = value("America/Los_Angeles")
        self.assertEqual(effective_value(zoned, at("2027-01-01T07:59:59")), "0.75")
        self.assertEqual(effective_value(zoned, at("2027-01-01T08:00:00")), "1.5")

    def test_boundaries(self):
        self.assertEqual(boundary_dates(value()), ["2027-01-01"])


if __name__ == "__main__":
    unittest.main()
