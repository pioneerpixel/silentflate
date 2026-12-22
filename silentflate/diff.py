"""Leaf diff, labels and schedule evaluation (SPEC section 10). Pure functions."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from .canon import canonical_json
from .model import (
    ModelError, boundary_dates, boundary_instant, effective_segment, effective_value,
    local_date, order_segments, segment_on, zone,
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
    3a), else None. That is: the value in effect at `at` changed, only because the expiring
    line was removed, and the next value that `before` schedules is what `after` leaves:
    without a date, so the stated boundary stands, or with one that is still ahead, which
    is then the boundary, whether it moved or not. A value that `after` dates today or
    earlier has begun: the vendor brought it forward, which is a change.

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
        if promised is None:
            return None
        if now_after is None:
            day = next((d for d in boundary_dates(after)
                        if boundary_instant(d, after.tz, resolve) > at), None)
            instant = day and boundary_instant(day, after.tz, resolve)
        elif now_after != promised:
            return None
        return day if day and effective_value(after, instant, resolve) == promised else None
    return None


def carry(before, after, day, at, resolve=zone):
    """`after` with the segments of `before` up to the one in effect at `at` put back, that
    one until the eve of `day`: the timeline an early tidy leaves in force (SPEC 10.3).
    With `after` None (an early end), only those segments of `before`."""
    eve = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    today = local_date(before.tz, at, resolve)
    now = segment_on(before, today)
    kept = [s for s in before.timeline if s.from_ is None or s.from_ <= today]
    if now:
        # The same value can go on in further segments, but only ones that follow on directly:
        # a later one with other values in between must not bring them along as a gap.
        for s in before.timeline[len(kept):]:
            if s.value != now.value or s.from_ > eve or not kept[-1].until or \
                    date.fromisoformat(kept[-1].until) + timedelta(days=1) != date.fromisoformat(s.from_):
                break
            kept.append(s)
        kept[-1] = replace(kept[-1], until=eve)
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
        held = carry(before, after, day, at, resolve)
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


def crossings(value, last, now, resolve=zone):
    """[(boundary instant, segment before, segment after)] for each boundary after `last`
    and up to `now` at which the effective value changes, oldest first. More than one when
    several dates passed without an evaluation (a paused source, a machine that was off)."""
    found = []
    for day in boundary_dates(value):
        instant = boundary_instant(day, value.tz, resolve)
        if not last < instant <= now:
            continue
        eve = instant - SECOND
        if effective_value(value, eve, resolve) != effective_value(value, instant, resolve):
            found.append((instant, effective_segment(value, eve, resolve),
                          effective_segment(value, instant, resolve)))
    return found


def schedule_label(value, before_segment, after_segment):
    old = before_segment.value if before_segment else None
    new = after_segment.value if after_segment else None
    return _value_label(value, value, old, new)
