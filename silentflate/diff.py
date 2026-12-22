"""Leaf diff, labels and schedule evaluation (SPEC section 10). Pure functions."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from .canon import canonical_json
from .model import (
    ModelError, boundary_dates, boundary_instant, effective_segment, effective_value,
    local_date, order_segments, zone,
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
    or without the date of the next one). A value that `after` itself dates, today or
    earlier, has begun: the vendor brought it forward, which is a change.

    `after` None is an early end: the value was removed, and `before` schedules nothing
    from its next boundary on (a notice that ends). Whether a removal may count as a tidy
    at all is up to the caller (see `label_change`)."""
    if before is None:
        return None
    if after is not None and (before.kind, before.unit, before.currency, before.tz) != \
            (after.kind, after.unit, after.currency, after.tz):
        return None
    now_after = effective_value(after, at, resolve) if after is not None else None
    if effective_value(before, at, resolve) == now_after:
        return None
    stated = effective_segment(after, at, resolve) if after is not None else None
    if stated and stated.from_:
        return None
    for day in boundary_dates(before):
        instant = boundary_instant(day, before.tz, resolve)
        if instant <= at:
            continue
        promised = effective_value(before, instant, resolve)
        if promised == effective_value(before, instant - SECOND, resolve):
            continue
        if after is None:
            return day if promised is None else None
        if promised is not None and now_after in (promised, None) \
                and effective_value(after, instant, resolve) == promised:
            return day
        return None
    return None


def carry(before, after, day):
    """`after` with the segments of `before` that apply before `day` put back, cut at the
    eve of `day`: the timeline an early tidy leaves in force (SPEC 10.3). With `after`
    None (an early end), only those segments of `before`."""
    eve = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    kept = [replace(s, until=eve if s.until is None or s.until > eve else s.until)
            for s in before.timeline if s.from_ is None or s.from_ <= eve]
    rest = [replace(s, from_=day if s.from_ is None or s.from_ < day else s.from_)
            for s in (after.timeline if after is not None else ())
            if s.until is None or s.until >= day]
    return replace(after if after is not None else before,
                   timeline=order_segments(kept + rest))


def section(key):
    """The key without its last segment (SPEC 4.1)."""
    return key.rpartition("/")[0]


def _tidy_label(before, after, at, resolve):
    """The label of an early tidy (SPEC 10.2 rule 3a), or None if `after` is none. Plain
    SCHEDULE_TIDIED when the timeline left in force is `before`'s own; when the edit
    also changed what comes after the boundary, rules 6-8 on that timeline, so that a
    schedule change made in the same edit still alerts."""
    day = pulled_forward(before, after, at, resolve)
    if not day:
        return None
    try:
        held = carry(before, after, day)
    except ModelError:
        return None
    if held.timeline == before.timeline:
        return "SCHEDULE_TIDIED"
    return label_change(before, held, at, resolve)


def label_change(before, after, at, resolve=zone, alone=False):
    """Exactly one label, by the first matching rule of SPEC section 10.2. `before` is the
    timeline in force (SPEC 10.3), not only the page as it last read. `alone`: the edit
    adds no value in the same section as this key, so that a removal can be an early end
    rather than a reworded or renamed value."""
    if before is None:
        return "VALUE_ADDED"
    if after is None:
        return (alone and _tidy_label(before, None, at, resolve)) or "VALUE_REMOVED"
    tidied = _tidy_label(before, after, at, resolve)
    if tidied:
        return tidied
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
    # Only what is over differs: old lines removed, or back after the vendor served an
    # older page again. Nothing in force or still to come changed.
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
