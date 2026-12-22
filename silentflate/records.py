"""Change and incident records: their exported form and the statements that store them."""

import json
from dataclasses import asdict, dataclass

from .canon import canonical_json
from .clock import parse_iso
from .diff import carry, pulled_forward
from .model import Change, ModelError, Segment, Value, boundary_dates, boundary_instant, zone
from .textsafe import dumps


# Fetches that gave a readable page (SPEC 11). A 304 stands for the last accepted body.
OK_OUTCOMES = ("BASELINE", "REBASELINE", "UNCHANGED", "CHANGED", "CONFIRMED")
READ_OUTCOMES = (*OK_OUTCOMES, "NOT_MODIFIED")


def last_read_at(db, page_id):
    """When the page last read as the baseline says, or None. Fetches that failed, could
    not be extracted or did not repeat (POSSIBLE_AB) do not count."""
    marks = ", ".join("?" * len(READ_OUTCOMES))
    return db.query(f"SELECT MAX(requested_at) AS at FROM fetches WHERE page_id = ? "
                    f"AND outcome IN ({marks})", (page_id, *READ_OUTCOMES))[0]["at"]


def change_record(change, tiers=None, source_url=None):
    """The shape used by changes.json and webhook payloads. `tiers` is the rule file's
    tiers(key) (SPEC 12.1), `source_url` the page: metadata, not part of the stored change."""
    return {
        "change_id": change.change_id,
        "page_id": change.page_id,
        "vendor": change.vendor,
        "source_url": source_url,
        "key": change.key,
        "label": change.label,
        "value_label": change.value_label,
        "cause": change.cause,
        "detected_at": change.detected_at,
        "effective_at": change.effective_at,
        "before": change.before.to_record() if change.before else None,
        "after": change.after.to_record() if change.after else None,
        "before_segment": change.before_segment.to_dict() if change.before_segment else None,
        "after_segment": change.after_segment.to_dict() if change.after_segment else None,
        "before_snapshot_id": change.before_snapshot_id,
        "after_snapshot_id": change.after_snapshot_id,
        "evidence": {
            "before_raw_sha256": change.before_raw_sha256,
            "after_raw_sha256": change.after_raw_sha256,
            "archive_url": change.archive_url,
        },
        "tiers": dict(tiers or {}),
    }


def incident_record(incident):
    return asdict(incident)


def load_value(text):
    if text is None:
        return None
    data = json.loads(text)
    return Value(data["key"], data["kind"], data["unit"], data["currency"], data["tz"],
                 tuple(Segment.from_dict(s) for s in data["timeline"]), data["label"])


def load_segment(text):
    return Segment.from_dict(json.loads(text)) if text else None


def change_from_row(row):
    return Change(
        row["change_id"], row["page_id"], row["vendor"], row["key"], row["label"], row["cause"],
        row["detected_at"], row["effective_at"], load_value(row["before_json"]),
        load_value(row["after_json"]), row["before_snapshot_id"], row["after_snapshot_id"],
        row["before_raw_sha256"], row["after_raw_sha256"], row["archive_url"],
        load_segment(row["before_segment_json"]), load_segment(row["after_segment_json"]),
    )


def change_statements(change):
    """FTS row first, guarded, so re-running the same input duplicates nothing."""
    def text(value):
        return " ".join(s.value for s in value.timeline) if value else ""

    def stored(item):
        if item is None:
            return None
        return dumps(item.to_record() if isinstance(item, Value) else item.to_dict())

    return [
        ("INSERT INTO changes_fts (change_id, vendor, page_id, key, value_label, change_label, "
         "before_text, after_text) SELECT ?, ?, ?, ?, ?, ?, ?, ? "
         "WHERE NOT EXISTS (SELECT 1 FROM changes WHERE change_id = ?)",
         (change.change_id, change.vendor, change.page_id, change.key, change.value_label,
          change.label, text(change.before), text(change.after), change.change_id)),
        ("INSERT OR IGNORE INTO changes (change_id, page_id, vendor, key, label, cause, "
         "detected_at, effective_at, before_json, after_json, before_segment_json, "
         "after_segment_json, before_snapshot_id, after_snapshot_id, before_raw_sha256, "
         "after_raw_sha256, archive_url) "
         "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
         (change.change_id, change.page_id, change.vendor, change.key, change.label,
          change.cause, change.detected_at, change.effective_at, stored(change.before),
          stored(change.after), stored(change.before_segment), stored(change.after_segment),
          change.before_snapshot_id, change.after_snapshot_id, change.before_raw_sha256,
          change.after_raw_sha256, change.archive_url)),
    ]


def incident_statement(incident):
    return (
        "INSERT OR IGNORE INTO incidents (incident_id, page_id, kind, at, detail_json, fetch_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (incident.incident_id, incident.page_id, incident.kind, incident.at,
         dumps(incident.detail), incident.fetch_id),
    )


@dataclass(frozen=True)
class Carried:
    """The timeline an early tidy left in force (SPEC 10.3), and the snapshot that stated
    its next boundary, `day`."""

    value: Value
    source: Value
    snapshot_id: str
    raw_sha256: str
    day: str


# The labels an early tidy can carry (SPEC 10.2 rule 3a): plain, or with a schedule change
# made in the same edit.
CARRYING = ("SCHEDULE_TIDIED", "SCHEDULE_ANNOUNCED", "SCHEDULE_CHANGED", "SCHEDULE_WITHDRAWN")


def same_value(a, b):
    """Equal canonical form, or both absent."""
    if a is None or b is None:
        return a is None and b is None
    return canonical_json(a) == canonical_json(b)


def page_edits(db, page_id):
    return db.query(
        "SELECT change_id, key, label, detected_at, before_json, after_json, "
        "before_snapshot_id, before_raw_sha256, after_snapshot_id, after_raw_sha256 "
        "FROM changes WHERE page_id = ? "
        "AND cause = 'page_edit' ORDER BY detected_at, change_id", (page_id,))


def walk_edits(rows, resolve=zone):
    """Replay a page's page_edit rows, oldest first. Returns (state, in_force):
    state {key: (after, Carried or None)} after the last edit, and in_force
    {change_id: the timeline that was in force when that edit was labelled} (SPEC 10.3),
    which is what the edit's label compares against."""
    state, in_force = {}, {}
    for row in rows:
        key = row["key"]
        before, after = load_value(row["before_json"]), load_value(row["after_json"])
        prior = state.get(key)
        # Still what the last early tidy left (also when that tidy removed the value).
        held = prior[1] if prior and prior[1] and same_value(prior[0], before) else None
        start = held.value if held else before
        in_force[row["change_id"]] = start
        carried = None
        at = parse_iso(row["detected_at"])
        day = row["label"] in CARRYING and pulled_forward(start, after, at, resolve)
        if day:
            # A second early tidy of the same value keeps the snapshot the first one cited;
            # when the edit moved the date, only the page after it states the boundary.
            if held and day in boundary_dates(held.source):
                origin = (held.source, held.snapshot_id, held.raw_sha256)
            elif before and day in boundary_dates(before):
                origin = (before, row["before_snapshot_id"], row["before_raw_sha256"])
            else:
                origin = (after, row["after_snapshot_id"], row["after_raw_sha256"])
            try:
                carried = Carried(carry(start, after, day, at, resolve), *origin, day)
            except ModelError:
                carried = None   # the timelines do not join; the page as it reads applies
        state[key] = (after, carried)
    return state, in_force


def carried_values(db, page_id, values, resolve=zone):
    """{key: Carried} for the values whose latest page edit was an early tidy (SPEC 10.2
    rule 3a) and which still hold what that edit left: in `values` (a baseline) with the
    same canonical form, or, after an early end, still absent from it."""
    state, _ = walk_edits(page_edits(db, page_id), resolve)
    return {key: carried for key, (after, carried) in state.items()
            if carried and same_value(after, values.get(key))}


def dropped_carries(db, page_id, values, now, resolve=zone):
    """{key: boundary date} for early tidies that `values` (a baseline) no longer holds
    although no page edit said so: a rule-file update renamed the key or changed the
    value's form (SPEC 6.2). A boundary still ahead of `now` will then not fire."""
    state, _ = walk_edits(page_edits(db, page_id), resolve)
    return {key: carried.day for key, (after, carried) in state.items()
            if carried and not same_value(after, values.get(key))
            and boundary_instant(carried.day, carried.value.tz, resolve) > now}
