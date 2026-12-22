"""Shared by the rule files for blogs: which dates in a sentence are still to come when the
post is published, and what they mean. Pure functions."""

import calendar
import re

from silentflate.helpers import DATE, HelperError, parse_date, slug
from silentflate.model import Segment

_MONTHS = ("January|February|March|April|May|June|July|August|September|October|November|"
           "December").split("|")
_MONTH = "(?:" + "|".join(_MONTHS) + "|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)"
_YEAR = r"(20\d\d)\b"
# Times of day-to-year precision, longest form first. A day or two before the year ("January
# 4-8, 2027", "8 January 2027") does not matter here: only whether it is still to come does.
_MONTH_YEAR_RE = re.compile(rf"\b({_MONTH})\b\.?(?:\s+\d[\d\s,\u2013-]*?)?,?\s+{_YEAR}")
_PART_RE = re.compile(
    rf"\b(?:first|second|1st|2nd) half of {_YEAR}|\b(?:H[12]|Q[1-4])\s+(?:of\s+)?{_YEAR}"
    rf"|\b(?:early|mid|late|end of|beginning of|start of|in|by|during|through|until|after"
    rf"|before|since)[\s-]+{_YEAR}", re.IGNORECASE)
# A day and a year with something unreadable in front, such as a misspelt month.
_UNREADABLE_RE = re.compile(rf"\b[A-Z][a-z]+\.?\s+\d{{1,2}},\s+{_YEAR}")
# Words that make the period a post is published in one that is still to come.
_AHEAD_RE = re.compile(
    r"\b(?:end of|late|later in|by|until|through|after|rest of|remainder of)\s+(?:the\s+)?$",
    re.IGNORECASE)
_LAST_DAY_RE = re.compile(
    r"\b(?:until|through|till|by|no later than|ends?(?: on)?|ending(?: on)?"
    r"|expires?(?: on)?)\s+$", re.IGNORECASE)
_BEFORE_RE = re.compile(r"\bbefore\s+$", re.IGNORECASE)


def _days(text):
    """[(match, ISO day)] for every full date that exists."""
    found = []
    for match in re.finditer(rf"\b{DATE}", text):
        try:
            found.append((match, parse_date(match[0])))
        except HelperError:
            continue
    return found


def segment(text, posted):
    """`text` with the days it applies on. Only full dates after `posted` count: the post's
    own day and the past are news, not deadlines. Without a word such as "until" in front, a
    date is the day something begins."""
    starts, ends = [], []
    for match, day in _days(text):
        if day <= posted:
            continue
        lead = text[:match.start()]
        if _LAST_DAY_RE.search(lead):
            ends.append(day)
        elif _BEFORE_RE.search(lead):
            ends.append(_eve(day))
        else:
            starts.append(day)
    start, end = min(starts, default=None), max(ends, default=None)
    if start and end and end < start:
        end = None
    return Segment(text, start, end)


def _eve(day):
    year, month, number = map(int, day.split("-"))
    if number > 1:
        return f"{year:04}-{month:02}-{number - 1:02}"
    year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    return f"{year:04}-{month:02}-{calendar.monthrange(year, month)[1]:02}"


def is_ahead(text, posted):
    """Whether the text names a time after `posted`, however roughly ("toward the end of
    January 2027"), or a date that cannot be read."""
    if any(day > posted for _, day in _days(text)):
        return True
    for match in _MONTH_YEAR_RE.finditer(text):
        number = [m[:3] for m in _MONTHS].index(match[1][:3]) + 1
        period = f"{match[2]}-{number:02}"
        if period > posted[:7] or period == posted[:7] and not re.search(r"\d", match[0][:-4]) \
                and _AHEAD_RE.search(text[:match.start()]):
            return True
    for match in _PART_RE.finditer(text):
        year = next(filter(None, match.groups()))
        if year > posted[:4] or year == posted[:4] and re.match(
                r"second|2nd|H2|Q4|late|end|by|until|through|after", match[0], re.IGNORECASE):
            return True
    return any(not re.match(rf"{_MONTH}\b", match[0]) and match[1] >= posted[:4]
               for match in _UNREADABLE_RE.finditer(text))


def undated_slug(text, length=80):
    """A key for the text that stays the same when only its dates change."""
    for pattern in (rf"\b{DATE}", _MONTH_YEAR_RE, _PART_RE, _UNREADABLE_RE):
        text = re.sub(pattern, " ", text)
    try:
        return slug(text)[:length].rstrip("._-")
    except HelperError:
        return "date"


def unique(key, taken):
    """`key`, or `key-2`, `key-3` in page order when it is taken."""
    number, name = 1, key
    while name in taken:
        number += 1
        name = f"{key}-{number}"
    return name
