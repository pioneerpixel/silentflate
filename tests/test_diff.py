import json
import unittest
from datetime import datetime, timezone

from silentflate.diff import carry, crossings, diff_values, label_change, pulled_forward
from silentflate.model import Segment, Value

from fakes import Harness, page

NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)


def v(*segments, kind="price", unit="u", currency="USD", tz=None):
    built = tuple(Segment(s) if isinstance(s, str) else Segment(*s) for s in segments)
    return Value("k", kind, unit, currency, tz, built)


def label(before, after):
    return label_change(before, after, NOW)


NOW_AND_NEXT = v(("1", None, "2026-12-31"), ("2", "2027-01-01"))


class DiffTest(unittest.TestCase):
    def test_diff_by_key(self):
        old = {"a": v("1"), "b": v("1"), "c": v("1")}
        new = {"a": v("1"), "b": v("2"), "d": v("1")}
        self.assertEqual([(k, b is None, a is None) for k, b, a in diff_values(old, new)],
                         [("b", False, False), ("c", False, True), ("d", True, False)])

    def test_rules_1_to_5(self):
        self.assertEqual(label(None, v("1")), "VALUE_ADDED")
        self.assertEqual(label(v("1"), None), "VALUE_REMOVED")
        self.assertEqual(label(v("9"), v("10")), "PRICE_INCREASE")   # Decimal, not text order
        self.assertEqual(label(v("0.75"), v("0.5")), "PRICE_DECREASE")
        self.assertEqual(label(v("1"), v("2", unit="other")), "VALUE_CHANGED")
        self.assertEqual(label(v("1"), v("2", currency="EUR")), "VALUE_CHANGED")
        self.assertEqual(label(v("1"), v("1", currency="EUR")), "VALUE_CHANGED")
        self.assertEqual(label(v("5", kind="limit"), v("9", kind="limit")), "LIMIT_CHANGE")
        self.assertEqual(label(v("5", kind="limit"), v("9", kind="limit", unit="x")),
                         "VALUE_CHANGED")
        self.assertEqual(label(v("1"), v("free", kind="text")), "VALUE_CHANGED")
        self.assertEqual(label(v("a", kind="text"), v("b", kind="text")), "VALUE_CHANGED")

    def test_rules_6_to_9(self):
        self.assertEqual(label(v("1"), NOW_AND_NEXT), "SCHEDULE_ANNOUNCED")
        changed = v(("1", None, "2026-12-31"), ("3", "2027-01-01"))
        self.assertEqual(label(NOW_AND_NEXT, changed), "SCHEDULE_CHANGED")
        moved = v(("1", None, "2027-01-31"), ("2", "2027-02-01"))
        self.assertEqual(label(NOW_AND_NEXT, moved), "SCHEDULE_CHANGED")
        self.assertEqual(label(NOW_AND_NEXT, v("1")), "SCHEDULE_WITHDRAWN")
        self.assertEqual(label(v(("1", None, "2026-12-31")), v(("1", None, "2027-06-30"))),
                         "SCHEDULE_CHANGED")
        with_past = v(("9", None, "2026-01-01"), ("1", "2026-01-02"))
        self.assertEqual(label(with_past, v(("1", "2026-01-02"))), "SCHEDULE_TIDIED")
        self.assertEqual(label(with_past, v("1")), "SCHEDULE_TIDIED")

    def test_past_segments_restored(self):
        """Rule 9 both ways: the old line goes after its end, or comes back. No price moved."""
        later = datetime(2027, 1, 2, tzinfo=timezone.utc)
        self.assertEqual(label_change(NOW_AND_NEXT, v("2"), later), "SCHEDULE_TIDIED")
        self.assertEqual(label_change(v("2"), NOW_AND_NEXT, later), "SCHEDULE_TIDIED")
        # A real change in the same edit is still labelled as one.
        dearer = v(("1", None, "2026-12-31"), ("3", "2027-01-01"))
        self.assertEqual(label_change(v("2"), dearer, later), "PRICE_INCREASE")
        more = v(("1", None, "2026-12-31"), ("2", "2027-01-01", "2027-01-31"),
                 ("3", "2027-02-01"))
        self.assertEqual(label_change(v("2"), more, later), "SCHEDULE_ANNOUNCED")

    def test_first_rule_wins(self):
        # The price rises now and a new step is announced: one label, both timelines kept.
        self.assertEqual(label(v("1"), v(("2", None, "2026-12-31"), ("3", "2027-01-01"))),
                         "PRICE_INCREASE")

    def test_early_tidy_label(self):
        # Rule 3a: before 2027-01-01 the expiring line goes and the promised value stays.
        stepped = v(("2", "2027-01-01", "2027-05-31"), ("3", "2027-06-01"))
        for after in (v("2"), v(("2", "2027-01-01")), stepped):
            self.assertEqual(pulled_forward(NOW_AND_NEXT, after, NOW), "2027-01-01")
        for after in (v("2"), v(("2", "2027-01-01"))):
            self.assertEqual(label(NOW_AND_NEXT, after), "SCHEDULE_TIDIED")
        # The same edit also changed what comes after the boundary: still a tidy (the old
        # line stays in force), but labelled by rules 6-8 so that the change alerts.
        self.assertEqual(label(NOW_AND_NEXT, stepped), "SCHEDULE_ANNOUNCED")
        three = v(("1", None, "2026-12-31"), ("2", "2027-01-01", "2027-05-31"),
                  ("3", "2027-06-01"))
        self.assertEqual(label(three, v(("2", None, "2027-05-31"), ("4", "2027-06-01"))),
                         "SCHEDULE_CHANGED")
        self.assertEqual(label(three, v(("2", None, "2027-05-31"))), "SCHEDULE_WITHDRAWN")
        # A boundary that does not change the value is not the next one.
        split = v(("1", None, "2026-12-24"), ("1", "2026-12-25", "2026-12-31"),
                  ("2", "2027-01-01"))
        self.assertEqual(pulled_forward(split, v("2"), NOW), "2027-01-01")
        # A tidy that also skips a phase is a price change now, not a tidy.
        self.assertEqual(label(three, v("3")), "PRICE_INCREASE")
        self.assertEqual(carry(NOW_AND_NEXT, v("2"), "2027-01-01", NOW).timeline,
                         NOW_AND_NEXT.timeline)
        self.assertEqual(carry(NOW_AND_NEXT, stepped, "2027-01-01", NOW).timeline,
                         NOW_AND_NEXT.timeline[:1] + stepped.timeline)
        # A kept segment that runs past the boundary is cut at its eve.
        self.assertEqual(carry(v("1"), v("2"), "2027-01-01", NOW).timeline,
                         NOW_AND_NEXT.timeline)
        # Not an early tidy: another value, another unit or zone, or the boundary has passed.
        self.assertEqual(label(NOW_AND_NEXT, v("3")), "PRICE_INCREASE")
        # The price in effect now changed too, though the scheduled one is kept.
        self.assertEqual(label(NOW_AND_NEXT, v(("3", None, "2026-12-31"), ("2", "2027-01-01"))),
                         "PRICE_INCREASE")
        self.assertEqual(label(NOW_AND_NEXT, v(("3", "2027-01-01"))), "VALUE_CHANGED")
        self.assertEqual(label(NOW_AND_NEXT, v("2", unit="w")), "VALUE_CHANGED")
        self.assertIsNone(pulled_forward(NOW_AND_NEXT, v("2", tz="Etc/UTC"), NOW))
        later = datetime(2027, 1, 2, tzinfo=timezone.utc)
        self.assertIsNone(pulled_forward(NOW_AND_NEXT, v("2"), later))
        self.assertIsNone(pulled_forward(NOW_AND_NEXT, NOW_AND_NEXT, NOW))

    def test_dated_early_start_is_a_change(self):
        """The page dates the scheduled price today or earlier: it was brought forward. It
        used to pass for an early tidy, which hid the increase until the old date."""
        today = v(("1", None, "2026-12-19"), ("2", "2026-12-20"))
        for after in (today, v(("2", "2026-12-20")), v(("2", "2026-12-01"))):
            self.assertIsNone(pulled_forward(NOW_AND_NEXT, after, NOW))
            self.assertEqual(label(NOW_AND_NEXT, after), "PRICE_INCREASE")
        # Announced a day ahead, only the schedule moved.
        self.assertEqual(label(NOW_AND_NEXT, v(("1", None, "2026-12-20"), ("2", "2026-12-21"))),
                         "SCHEDULE_CHANGED")

    def test_brought_forward_without_the_old_line(self):
        """The page keeps only the new price, with another date that is still ahead. The old
        price applies until then. An earlier date used to be passed over, so the increase
        was recorded late; at a later one the price read as none until then."""
        for day, eve in (("2026-12-28", "2026-12-27"), ("2027-02-01", "2027-01-31")):
            moved = v(("2", day))
            self.assertEqual(pulled_forward(NOW_AND_NEXT, moved, NOW), day)
            self.assertEqual(label(NOW_AND_NEXT, moved), "SCHEDULE_CHANGED")
            self.assertEqual(carry(NOW_AND_NEXT, moved, day, NOW).timeline,
                             v(("1", None, eve), ("2", day)).timeline)
        # The steps between the old and the new date are gone; past ones stay.
        steps = v(("0", None, "2026-12-01"), ("1", "2026-12-02", "2026-12-24"),
                  ("1", "2026-12-25", "2026-12-31"), ("2", "2027-01-01", "2027-01-09"),
                  ("3", "2027-01-10"))
        self.assertEqual(
            carry(steps, v(("2", "2027-02-01")), "2027-02-01", NOW).timeline,
            v(("0", None, "2026-12-01"), ("1", "2026-12-02", "2026-12-24"),
              ("1", "2026-12-25", "2027-01-31"), ("2", "2027-02-01")).timeline)
        # The same price again after other ones is not carried along: it would leave a gap.
        window = v(("1", None, "2026-12-31"), ("2", "2027-01-01", "2027-01-31"), ("1", "2027-02-01"))
        moved = v(("2", "2027-02-10", "2027-03-10"), ("1", "2027-03-11"))
        self.assertEqual(carry(window, moved, "2027-02-10", NOW).timeline, v(
            ("1", None, "2027-02-09"), ("2", "2027-02-10", "2027-03-10"), ("1", "2027-03-11")).timeline)
        # Nothing applies yet, and the page drops the date: it still begins on that day.
        begins = v(("0", None, "2026-12-01"), ("2", "2027-01-01"))
        self.assertEqual(carry(begins, v("2"), "2027-01-01", NOW).timeline, begins.timeline)
        # A line that ended before today says nothing about what comes.
        self.assertEqual(pulled_forward(
            NOW_AND_NEXT, v(("5", None, "2026-12-10"), ("2", "2027-01-01")), NOW), "2027-01-01")
        # Another price before the promised one is no early start of it.
        other = v(("3", "2026-12-28", "2026-12-31"), ("2", "2027-01-01"))
        self.assertIsNone(pulled_forward(NOW_AND_NEXT, other, NOW))
        self.assertEqual(label(NOW_AND_NEXT, other), "VALUE_CHANGED")

    def test_early_end(self):
        """SPEC 10.2 rule 3a: a value removed before its own end date, with nothing added
        in its section, is an early end; anything else stays VALUE_REMOVED."""
        notice = v(("Ends soon", None, "2026-12-31"), kind="text", unit=None, currency=None)
        self.assertEqual(label_change(notice, None, NOW, alone=True), "SCHEDULE_TIDIED")
        self.assertEqual(pulled_forward(notice, None, NOW), "2027-01-01")
        self.assertEqual(carry(notice, None, "2027-01-01", NOW).timeline, notice.timeline)
        # Something added in the same section: maybe the same notice reworded or extended.
        self.assertEqual(label_change(notice, None, NOW), "VALUE_REMOVED")
        # The value had more to come: removing it also withdraws that.
        later = v(("a", None, "2026-12-31"), ("b", "2027-03-01"), kind="text", unit=None,
                  currency=None)
        self.assertEqual(label_change(later, None, NOW, alone=True), "SCHEDULE_WITHDRAWN")
        # No end date, a scheduled next value, or the end already passed: removed.
        for gone in (v("1"), NOW_AND_NEXT):
            self.assertEqual(label_change(gone, None, NOW, alone=True), "VALUE_REMOVED")
        after_end = datetime(2027, 1, 2, tzinfo=timezone.utc)
        self.assertEqual(label_change(notice, None, after_end, alone=True), "VALUE_REMOVED")
        # An end date moved earlier on the eve is a change, not a tidy.
        eve = datetime(2026, 12, 31, tzinfo=timezone.utc)
        earlier = v(("Ends soon", None, "2026-12-20"), kind="text", unit=None, currency=None)
        self.assertEqual(label_change(notice, earlier, eve), "VALUE_CHANGED")

    def test_schedule_crossing(self):
        h = Harness(self)
        h.clock.set("2026-12-31T22:00:00+00:00")
        h.run(page(etag='"1"'))                       # baseline at 23:00
        unchanged = page("", status=304)

        h.run(unchanged, hours=8)                     # 07:00, still December 31 in the zone
        self.assertEqual(h.count("changes"), 0)

        h.run(unchanged, hours=2)                     # 09:00, past local midnight
        rows = h.rows("SELECT * FROM changes")
        self.assertEqual(len(rows), 1)
        change = rows[0]
        self.assertEqual(
            (change["cause"], change["label"], change["key"]),
            ("schedule", "PRICE_INCREASE", "alpha-flash/input"))
        self.assertEqual(change["effective_at"], "2027-01-01T08:00:00Z")
        self.assertEqual(change["before_json"], change["after_json"])
        self.assertEqual(json.loads(change["before_segment_json"])["value"], "0.75")
        self.assertEqual(json.loads(change["after_segment_json"])["value"], "1.5")
        self.assertEqual(h.events(), ["value.changed"])

        h.run(unchanged)                              # no second record
        self.assertEqual(h.count("changes"), 1)

        tidied = page().body.decode().replace(
            "$0.75 through December 31, 2026. / $1.50 starting January 1, 2027.", "$1.50")
        h.run(page(tidied), page(tidied))
        latest = h.rows("SELECT cause, label FROM changes ORDER BY detected_at DESC")[0]
        self.assertEqual((latest["cause"], latest["label"]), ("page_edit", "SCHEDULE_TIDIED"))
        self.assertEqual(h.count("changes"), 2)

    def test_every_date_passed_at_once_is_recorded(self):
        """A price for January only: after a gap that spans both dates it is as before."""
        window = v(("1", None, "2026-12-31"), ("2", "2027-01-01", "2027-01-31"), ("1", "2027-02-01"))
        found = crossings(window, datetime(2026, 12, 20, tzinfo=timezone.utc),
                          datetime(2027, 3, 1, tzinfo=timezone.utc))
        self.assertEqual([(at.date().isoformat(), old.value, new.value) for at, old, new in found],
                         [("2027-01-01", "1", "2"), ("2027-02-01", "2", "1")])

    def test_crossing_is_not_lost_when_the_page_is_edited_in_the_same_run(self):
        h = Harness(self)
        h.clock.set("2026-12-31T22:00:00+00:00")
        h.run(page())
        tidied = page().body.decode().replace(
            "$0.75 through December 31, 2026. / $1.50 starting January 1, 2027.", "$1.50")
        h.run(page(tidied), page(tidied), hours=12)
        self.assertEqual(
            sorted((r["cause"], r["label"]) for r in h.rows("SELECT * FROM changes")),
            [("page_edit", "SCHEDULE_TIDIED"), ("schedule", "PRICE_INCREASE")])


if __name__ == "__main__":
    unittest.main()
