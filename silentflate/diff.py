"""Leaf diff, labels and schedule evaluation (SPEC section 10). Pure functions."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from .canon import canonical_json
from .model import (
    boundary_dates, boundary_instant, effective_segment, effective_value, local_date,
    order_segments, zone,
)

SECOND = timedelta(seconds=1)


def _decimal(text):
    try:
        number = Decimal(text)
    except (InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() else None


def numeric_direction(before, after):
    """'increase', 'decrease' or None."""
    a, b = _decimal(before), _decimal(after)
    if a is None or b is None or a == b:
        return None
    return "increase" if b > a else "decrease"


def _value_label(before, after, old, new):
    """Rules 3-5 for two effective values that differ (or a kind/unit/currency change)."""
    same_units = before.unit == after.unit
    direction = numeric_direction(old, new)
    if direction and before.kind == after.kind == "price" and same_units \
            and before.currency == after.currency:
        return "PRICE_INCREASE" if direction == "increase" else "PRICE_DECREASE"
    if direction and before.kind == after.kind == "limit" and same_units:
        return "LIMIT_CHANGE"
    return "VALUE_CHANGED"


def pulled_forward(before, after, at, resolve=zone):
    """The boundary date if `after` is an early tidy of `before` at `at` (SPEC 10.2 rule
    3a), else None. That is: the value in effect at `at` changed, the next value that
    `before` schedules is in effect in `after` from that boundary on, and before the
    boundary `after` gives either that value or none (the expiring line was removed, with
    or without the date of the next one)."""
    if before is None or after is None or (before.kind, before.unit, before.currency,
                                           before.tz) != (after.kind, after.unit,
                                                          after.currency, after.tz):
        return None
    now_after = effective_value(after, at, resolve)
    if effective_value(before, at, resolve) == now_after:
        return None
    for day in boundary_dates(before):
        instant = boundary_instant(day, before.tz, resolve)
        if instant <= at:
            continue
        promised = effective_value(before, instant, resolve)
        if promised == effective_value(before, instant - SECOND, resolve):
            continue
        if promised is not None and now_after in (promised, None) \
                and effective_value(after, instant, resolve) == promised:
            return day
        return None
    return None


def carry(before, after, day):
    """`after` with the segments of `before` that apply before `day` put back, cut at the
    eve of `day`: the timeline an early tidy leaves in force (SPEC 10.3)."""
    eve = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    kept = [replace(s, until=eve if s.until is None or s.until > eve else s.until)
            for s in before.timeline if s.from_ is None or s.from_ <= eve]
    rest = [replace(s, from_=day if s.from_ is None or s.from_ < day else s.from_)
            for s in after.timeline if s.until is None or s.until >= day]
    return replace(after, timeline=order_segments(kept + rest))


def label_change(before, after, at, resolve=zone):
    """Exactly one label, by the first matching rule of SPEC section 10.2."""
    if before is None:
        return "VALUE_ADDED"
    if after is None:
        return "VALUE_REMOVED"
    if pulled_forward(before, after, at, resolve):
        return "SCHEDULE_TIDIED"
    old = effective_value(before, at, resolve)
    new = effective_value(after, at, resolve)
    if old != new or (before.kind, before.unit, before.currency) != \
            (after.kind, after.unit, after.currency):
        return _value_label(before, after, old, new)

    today = local_date(after.tz, at, resolve)
    future_before = {s for s in before.timeline if s.from_ and s.from_ > today}
    future_after = {s for s in after.timeline if s.from_ and s.from_ > today}
    added = future_after - future_before
    removed = future_before - future_after
    if len(added) > len(removed):
        return "SCHEDULE_ANNOUNCED"
    if added:
        return "SCHEDULE_CHANGED"
    if removed:
        return "SCHEDULE_WITHDRAWN"
    # The end date of what applies now, or the zone that dates are read in, moved.
    current_before = effective_segment(before, at, resolve)
    current_after = effective_segment(after, at, resolve)
    until_before = current_before.until if current_before else None
    until_after = current_after.until if current_after else None
    if until_before != until_after or before.tz != after.tz:
        return "SCHEDULE_CHANGED"
    past_after = {s for s in after.timeline if s.until and s.until < today}
    if past_after - set(before.timeline):
        return "VALUE_CHANGED"   # history was rewritten, not only removed
    return "SCHEDULE_TIDIED"


def diff_values(old, new):
    """Sorted [(key, before or None, after or None)] for keys that differ."""
    changed = []
    for key in sorted(old.keys() | new.keys()):
        before, after = old.get(key), new.get(key)
        if before is None or after is None or canonical_json(before) != canonical_json(after):
            changed.append((key, before, after))
    return changed


def crossing(value, last, now, resolve=zone):
    """(boundary instant, segment before, segment after) if the effective value
    at `now` differs from the one at `last`, else None."""
    current = effective_value(value, now, resolve)
    if effective_value(value, last, resolve) == current:
        return None
    best = None
    for day in boundary_dates(value):
        instant = boundary_instant(day, value.tz, resolve)
        if not last < instant <= now:
            continue
        earlier = effective_value(value, instant - timedelta(seconds=1), resolve)
        later = effective_value(value, instant, resolve)
        if earlier != later and later == current:
            best = instant
    if best is None:
        return None
    return (
        best,
        effective_segment(value, last, resolve),
        effective_segment(value, now, resolve),
    )


def schedule_label(value, before_segment, after_segment):
    old = before_segment.value if before_segment else None
    new = after_segment.value if after_segment else None
    return _value_label(value, value, old, new)
