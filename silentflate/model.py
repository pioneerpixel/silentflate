"""Data model (SPEC section 4): keys, segments, values and records."""

import hashlib
import re
import zoneinfo
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone

KINDS = ("price", "limit", "date", "text")
_SEGMENT_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


class ModelError(ValueError):
    pass


def valid_key(key):
    return isinstance(key, str) and all(_SEGMENT_RE.fullmatch(part) for part in key.split("/"))


def check_date(text):
    if not isinstance(text, str) or not _DATE_RE.fullmatch(text):
        raise ModelError("date is not YYYY-MM-DD")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ModelError("date does not exist") from None


@dataclass(frozen=True)
class Segment:
    """A value and the dates it applies on; both bounds are inclusive."""

    value: str
    from_: str | None = None
    until: str | None = None

    def to_dict(self):
        return {"value": self.value, "from": self.from_, "until": self.until}

    @classmethod
    def from_dict(cls, data):
        return cls(data["value"], data.get("from"), data.get("until"))


def order_segments(segments):
    """Sort by `from` (null first) and reject overlaps."""
    for seg in segments:
        for bound in (seg.from_, seg.until):
            if bound is not None:
                check_date(bound)
        if seg.from_ and seg.until and seg.from_ > seg.until:
            raise ModelError("segment ends before it starts")
    ordered = tuple(sorted(segments, key=lambda s: (s.from_ is not None, s.from_ or "")))
    if not ordered:
        raise ModelError("empty timeline")
    for prev, cur in zip(ordered, ordered[1:]):
        if prev.until is None or cur.from_ is None or cur.from_ <= prev.until:
            raise ModelError("segments overlap")
    return ordered


@dataclass(frozen=True)
class Post:
    """An entry of a feed's list (SPEC section 7.5). `revision` changes when it is edited."""

    id: str
    url: str
    revision: str


@dataclass(frozen=True)
class RawValue:
    """What a rule file returns: either `text` to parse or a `timeline`."""

    key: str
    kind: str
    unit: str | None = None
    currency: str | None = None
    tz: str | None = None
    label: str = ""
    text: str | None = None
    timeline: object = None


@dataclass(frozen=True)
class Value:
    key: str
    kind: str
    unit: str | None
    currency: str | None
    tz: str | None
    timeline: tuple
    label: str = ""

    def to_record(self):
        """The export form; `boundary_basis` keeps the UTC assumption visible."""
        return {
            "key": self.key,
            "kind": self.kind,
            "unit": self.unit,
            "currency": self.currency,
            "tz": self.tz,
            "boundary_basis": self.tz or "UTC",
            "timeline": [s.to_dict() for s in self.timeline],
            "label": self.label,
        }


def zone(name):
    """tzinfo for an IANA name, or UTC when the page states none."""
    if name is None:
        return timezone.utc
    return zoneinfo.ZoneInfo(name)


def local_date(tz, instant, resolve=zone):
    return instant.astimezone(resolve(tz)).date().isoformat()


def segment_on(value, day):
    for seg in value.timeline:
        if (seg.from_ is None or seg.from_ <= day) and (seg.until is None or day <= seg.until):
            return seg
    return None


def effective_segment(value, instant, resolve=zone):
    return segment_on(value, local_date(value.tz, instant, resolve))


def effective_value(value, instant, resolve=zone):
    seg = effective_segment(value, instant, resolve)
    return None if seg is None else seg.value


def boundary_dates(value):
    """Dates on which a different segment (or none) starts to apply."""
    days = set()
    for seg in value.timeline:
        if seg.from_:
            days.add(seg.from_)
        if seg.until and seg.until != "9999-12-31":
            days.add((date.fromisoformat(seg.until) + timedelta(days=1)).isoformat())
    return sorted(days)


def boundary_instant(day, tz, resolve=zone):
    """UTC instant at which local date `day` begins."""
    local = datetime.combine(date.fromisoformat(day), time(), tzinfo=resolve(tz))
    return local.astimezone(timezone.utc)


def short_hash(*parts):
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]


def change_id(page_id, key, before_leaf, after_leaf, cause, effective_at):
    return short_hash(page_id, key, before_leaf or "", after_leaf or "", cause, effective_at or "")


@dataclass(frozen=True)
class Snapshot:
    snapshot_id: str
    page_id: str
    fetch_id: int
    raw_sha256: str
    extractor_version: str
    root_hash: str
    values: dict = field(default_factory=dict)   # key -> Value
    masked: frozenset = frozenset()

    @property
    def value_count(self):
        return len(self.values)


@dataclass(frozen=True)
class Change:
    change_id: str
    page_id: str
    vendor: str
    key: str
    label: str
    cause: str
    detected_at: str
    effective_at: str
    before: Value | None
    after: Value | None
    before_snapshot_id: str | None
    after_snapshot_id: str | None
    before_raw_sha256: str | None
    after_raw_sha256: str | None
    archive_url: str | None = None
    before_segment: Segment | None = None
    after_segment: Segment | None = None

    @property
    def value_label(self):
        value = self.after or self.before
        return value.label if value else ""


@dataclass(frozen=True)
class Incident:
    incident_id: str
    page_id: str
    vendor: str
    kind: str
    at: str
    detail: dict
    fetch_id: int | None = None


@dataclass(frozen=True)
class FetchResult:
    url: str
    status: int | None = None
    headers: dict = field(default_factory=dict)   # lower-case names
    body: bytes = b""                             # decompressed
    error: str | None = None
    final_url: str | None = None
