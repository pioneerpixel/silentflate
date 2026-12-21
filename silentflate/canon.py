"""Canonicalization (SPEC section 5). Pure functions."""

import json
import re
import unicodedata
from datetime import datetime
from decimal import Decimal

from .model import KINDS, ModelError, Segment, Value, check_date, order_segments

_TRANSLATE = {
    **{ord(c): "'" for c in "\u2018\u2019\u201a\u201b"},
    **{ord(c): '"' for c in "\u201c\u201d\u201e\u201f"},
    **{cp: "-" for cp in range(0x2010, 0x2016)},
    0x2212: "-",
}
_NUMBER_RE = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)")
_GROUPED_RE = re.compile(r"[+-]?\d{1,3}(,\d{3})+(\.\d*)?")
_SYMBOL_RE = re.compile(r"^([+-]?)\s*(?:US\$|[$\u20ac\u00a3\u00a5\u20b9\u20a9])\s*|\s*[\u20ac\u00a3]$")


def canon_text(text):
    text = unicodedata.normalize("NFKC", text)
    text = text.translate(_TRANSLATE)
    text = "".join(
        " " if unicodedata.category(c) == "Zs" else "\ufffd" if "\ud800" <= c <= "\udfff" else c
        for c in text
    )
    return " ".join(text.split())


def canon_number(text):
    """Normalized fixed-point decimal string, or None if `text` is not a number."""
    bare = _SYMBOL_RE.sub(lambda m: m.group(1) or "", text)
    if _GROUPED_RE.fullmatch(bare):
        bare = bare.replace(",", "")
    if not _NUMBER_RE.fullmatch(bare):
        return None
    out = format(Decimal(bare), "f")
    if "." in out:
        out = out.rstrip("0").rstrip(".")
    return "0" if out == "-0" else out


def canon_date(text):
    try:
        check_date(text)
        return text
    except ModelError:
        pass
    for pattern in ("%B %d, %Y", "%b %d, %Y", "%d %B %Y"):
        try:
            return datetime.strptime(text, pattern).date().isoformat()
        except ValueError:
            continue
    return None


def canonicalize(raw, segments):
    """Build a Value from a RawValue and its (already parsed) segments."""
    if raw.kind not in KINDS:
        raise ModelError("unknown kind")
    values = [canon_text(s.value) for s in segments]
    kind = raw.kind
    convert = {"price": canon_number, "limit": canon_number, "date": canon_date}.get(kind)
    if convert:
        converted = [convert(v) for v in values]
        if None in converted:
            kind = "text"   # kept, never dropped
        else:
            values = converted

    def optional(text):
        return canon_text(text) or None if text is not None else None

    def bound(day):
        if day is None:
            return None
        rendered = canon_date(canon_text(day))
        if rendered is None:
            raise ModelError("segment bound is not a date")
        return rendered

    timeline = order_segments(
        [Segment(v, bound(s.from_), bound(s.until)) for v, s in zip(values, segments)]
    )
    currency = optional(raw.currency)
    return Value(
        raw.key, kind, optional(raw.unit), currency.upper() if currency else None,
        optional(raw.tz), timeline, canon_text(raw.label or ""),
    )


def canonical_json(value):
    """The hashed form of a Value; `label` and `key` are excluded."""
    return json.dumps(
        {
            "currency": value.currency,
            "kind": value.kind,
            "timeline": [s.to_dict() for s in value.timeline],
            "tz": value.tz,
            "unit": value.unit,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def value_from_canonical(key, canonical, label):
    data = json.loads(canonical)
    return Value(
        key, data["kind"], data["unit"], data["currency"], data["tz"],
        tuple(Segment.from_dict(s) for s in data["timeline"]), label,
    )


def is_masked(key, patterns):
    return any(re.search(p, key) for p in patterns)
