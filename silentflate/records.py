"""Change and incident records: their exported form and the statements that store them."""

import json
from dataclasses import asdict, dataclass

from .canon import canonical_json
from .clock import parse_iso
from .diff import carry, pulled_forward
from .model import Change, ModelError, Segment, Value, zone
from .textsafe import dumps


def change_record(change, tiers=None):
    """The shape used by changes.json and webhook payloads. `tiers` is the rule file's
    tiers(key) (SPEC 12.1): metadata, not part of the stored change."""
    return {
        "change_id": change.change_id,
        "page_id": change.page_id,
        "vendor": change.vendor,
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
    the segments the page no longer shows."""

    value: Value
    source: Value
    snapshot_id: str
    raw_sha256: str
    day: str          # the boundary the early tidy pulled forward


def carried_values(db, page_id, values, resolve=zone):
    """{key: Carried} for the values in `values` (a baseline) whose latest page edit was
    an early tidy (SPEC 10.2 rule 3a) and which still hold what that edit left."""
    state = {}
    for row in db.query(
            "SELECT key, label, detected_at, before_json, after_json, before_snapshot_id, "
            "before_raw_sha256 FROM changes WHERE page_id = ? AND cause = 'page_edit' "
            "ORDER BY detected_at, change_id", (page_id,)):
        key = row["key"]
        before, after = load_value(row["before_json"]), load_value(row["after_json"])
        day = row["label"] == "SCHEDULE_TIDIED" and pulled_forward(
            before, after, parse_iso(row["detected_at"]), resolve)
        carried = None
        prior = state.get(key)
        try:
            if day and prior and prior[1] and \
                    canonical_json(prior[0]) == canonical_json(before):
                # A second early tidy of the same value: keep what the first one carried.
                first = prior[1]
                carried = Carried(carry(first.value, after, day), first.source,
                                  first.snapshot_id, first.raw_sha256, day)
            elif day:
                carried = Carried(carry(before, after, day), before,
                                  row["before_snapshot_id"], row["before_raw_sha256"], day)
        except ModelError:
            carried = None   # the timelines do not join; fall back to the page as it reads
        state[key] = (after, carried)
    return {
        key: carried for key, (after, carried) in state.items()
        if carried and key in values and canonical_json(after) == canonical_json(values[key])
    }
