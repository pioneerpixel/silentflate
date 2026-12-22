"""Shared by the two rule files: price units and dated notices. Pure functions."""

import re

from silentflate.helpers import DATE, parse_date, slug
from silentflate.model import RawValue, Segment

PRICE_RE = re.compile(r"\$(\d[\d,]*(?:\.\d+)?)")
# A notice that is kept whatever it says about dates (see notices()).
PROMOTION_RE = re.compile(r"\bpromotion(?:al)?\b|\bdiscounted\b|\bintroductory\b", re.IGNORECASE)

_UNITS = (
    (r"\s*/\s*1,000,000 tokens per hour", "per_1m_tokens_per_hour"),
    (r"\s*(?:/\s*|per )min(?:ute)?\b", "per_minute"),
    (r"\s*per (?:\S+ )?(?:resolution )?image\b", "per_image"),
    (r"\s*per 10s\b", "per_10s_audio"),
    (r"\s*per second\b", "per_second"),
    (r"\s*per frame\b", "per_frame"),
    (r"\s*per song\b", "per_song"),
    (r"\s*(?:/|per) 1,000\b", "per_1000"),
    (r"\s*/\s*1k calls\b", "per_1000_calls"),
    (r"\s*(?:/|per) 1M tokens\b", "per_1m_tokens"),
    (r"\s*/\s*1M characters\b", "per_1m_characters"),
    (r"\s*/\s*GB(?: per |-)day\b", "per_gb_day"),
)


def unit_after(text, default):
    """The unit named right after a price, else the column's unit."""
    for pattern, unit in _UNITS:
        if re.match(pattern, text, re.IGNORECASE):
            return unit
    return default


def prices(text):
    """[(amount, text following it)] for every dollar amount."""
    found = list(PRICE_RE.finditer(text))
    ends = [m.start() for m in found[1:]] + [len(text)]
    return [(m.group(1), text[m.end():end]) for m, end in zip(found, ends)]


def plain(text):
    """Markdown links to their text, emphasis marks and footnote stars removed."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return " ".join(text.replace("*", "").split())


def notices(paragraphs):
    """A value for each paragraph that states a date, or a percentage surcharge.
    A stated start or end date becomes a timeline bound; of several end dates the latest
    counts ("the offer that ran until December 31 now runs until January 31").

    A paragraph about a promotion is kept without a readable date too. When the
    vendor extends it "through the end of January" or "until further notice", dropping it
    would look like the notice was removed, and its old end date would then be recorded.

    The key is the first 80 characters of the slug, so two notices can share it. The
    same text repeated is one notice. A different text gets "-2", "-3" in page order;
    before, the later one silently replaced the earlier."""
    found = {}
    for paragraph in paragraphs:
        text = plain(paragraph)
        dated = re.search(DATE, text)
        surcharge = re.search(r"\d%", text) and re.search(r"\b(?:adds?|uplift|premium)\b", text)
        if not dated and not surcharge and not PROMOTION_RE.search(text):
            continue
        start = re.search(rf"\b(?:Starting|shut down on) ({DATE})", text)
        ends = [_iso(m) for m in re.finditer(rf"\b(?:ends|through|until) ({DATE})", text)]
        tz = "America/Los_Angeles" if "Pacific time" in text else None
        segment = Segment(text, _iso(start), None if start else max(ends, default=None))
        base = key = "notices/" + slug(text)[:80].rstrip("._-")
        number = 1
        while key in found and found[key].timeline != [segment]:
            number += 1
            key = f"{base}-{number}"
        if key not in found:
            found[key] = RawValue(key, "text", tz=tz, label=text[:120], timeline=[segment])
    return list(found.values())


def _iso(match):
    return parse_date(match.group(1)) if match else None
