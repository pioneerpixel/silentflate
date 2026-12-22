"""Rule file for the Gemini Developer API pricing page.

The page is Markdown inside <pre>, with escaped HTML tables. Keys are
model/tier/row/column, plus the wording around a price when a cell holds several.
"""

import re

from silentflate.helpers import (
    DATEISH_RE, close_timeline, markdown_sections, parse_date, pre_blocks, slug, tables,
)
from silentflate.model import RawValue, Segment

from .common import DATE, notices, plain, prices, unit_after, PRICE_RE

EXTRACTOR_VERSION = "google-1"
MIN_VALUES = 600
# The page is licensed under CC BY 4.0, which asks for credit wherever its lines are shown.
CREDITS = "https://silentflate.pages.dev/#credits"

_TIERS = ("Standard", "Batch", "Flex", "Priority")
_TABLE_RE = re.compile(r"(<table>.*?</table>)", re.DOTALL)
_BOUND_RE = re.compile(rf"\s*\b(through|until|starting|from) ({DATE})\.?", re.IGNORECASE)
# slug() drops these signs, so "prompts ≤ 200k" and "prompts ≥ 200k" would share a key.
# Two-character forms first; "<=" and ">" give the words today's keys use.
_OPERATORS = (("≤", " upto "), ("<=", " upto "), ("≥", " atleast "), (">=", " atleast "),
              ("<", " under "), (">", " over "))
# The wording of a line, for checking that one key's lines say the same thing: words,
# price marks (#) and any other sign; spaces and plain punctuation do not count.
_SHAPE_RE = re.compile(r"#|[^\W_]+|[^\w\s,.;:-]")


def extract(body):
    text = "\n".join(pre_blocks(body))
    values, prose = [], []
    intro = re.split(r"^## ", text, maxsplit=1, flags=re.MULTILINE)[0]
    prose += _paragraphs(intro)
    for heading, anchor, section in markdown_sections(text):
        heading = plain(heading)
        name = slug(anchor or heading)
        parts = _TABLE_RE.split(section)
        for i in range(0, len(parts), 2):
            prose += _paragraphs(parts[i])
        for i in range(1, len(parts), 2):
            values += _table(name, heading, parts[i - 1], parts[i])
    if not values:
        raise ValueError("no pricing tables found")
    return values + notices(prose)


def _paragraphs(markdown):
    lines = [re.sub(r"^>\s?", "", line).strip() for line in markdown.splitlines()]
    return [" ".join(p.split("\n")) for p in re.split(r"\n\s*\n", "\n".join(lines)) if p.strip()]


_SERVICE_TIERS = ("standard", "batch", "flex", "priority", "contributor")
_PLANS = ("free", "paid")


def tiers(key):
    """The tiers a value belongs to, read from its key (model/service/feature/plan/...):
    {"service": ..., "plan": ...}, or {} for notices. Metadata only: not part of any value."""
    parts = key.split("/")
    if len(parts) < 4 or parts[1] not in _SERVICE_TIERS:
        return {}
    found = {"service": parts[1]}
    if parts[3] in _PLANS:
        found["plan"] = parts[3]
    return found


def _layout(before, markup):
    """(header, tier, rows) of a price table, or None for any other table."""
    # Source line breaks separate the prices inside a cell.
    (rows,) = tables(markup.replace("\n", "<br>"))
    # A backslash at the end of a line is Markdown for a line break, not text.
    rows = [["\n".join(line.rstrip().rstrip("\\").rstrip() for line in cell.split("\n")).strip()
             for cell in row] for row in rows]
    header = [" ".join(cell.split()) for cell in rows[0]]
    if len(header) != 3 or header[1] != "Free Tier" or not header[2].startswith("Paid Tier"):
        if "$" in markup:
            raise ValueError("a table with prices has unknown columns")
        return None
    lines = [line.strip() for line in before.splitlines() if line.strip()]
    tier = lines[-1].lower() if lines and lines[-1] in _TIERS else "standard"
    if "contributor-tier" in markup:
        tier = "contributor"
    rows = [row for row in rows[1:] if not plain(row[0]).startswith("Used to improve")]
    return header, tier, rows


def sources(body):
    """Where the values come from, for the site's previews (not part of any value):
    {key prefix: {"anchor", "heading", "cells"}} with one entry per table row; "cells"
    holds [column header, [lines of the cell]] pairs as the page states them."""
    text = "\n".join(pre_blocks(body))
    found = {}
    for heading, anchor, section in markdown_sections(text):
        heading = plain(heading)
        name = slug(anchor or heading)
        parts = _TABLE_RE.split(section)
        for i in range(1, len(parts), 2):
            layout = _layout(parts[i - 1], parts[i])
            if not layout:
                continue
            header, tier, rows = layout
            for row in rows:
                cells = [[header[0] or "", [plain(row[0])]]] + [
                    [column, [plain(line) for line in cell.split("\n") if plain(line)]]
                    for column, cell in zip(header[1:], row[1:])]
                found[f"{name}/{tier}/{slug(plain(row[0]))}"] = {
                    "anchor": anchor, "heading": f"{heading}, {tier}", "cells": cells}
    return found


def _table(section, heading, before, markup):
    layout = _layout(before, markup)
    if not layout:
        return []
    header, tier, rows = layout
    default = "per_1m_tokens" if "per 1M tokens" in header[2] else \
        "per_request" if "per request" in header[2] else None

    values = []
    for row in rows:
        name = plain(row[0])
        for column, cell in zip(("free", "paid"), row[1:]):
            key = f"{section}/{tier}/{slug(name)}/{column}"
            label = f"{heading}, {tier}, {name}, {column} tier"
            if name.startswith("Grounding") or section == "pricing-for-tools":
                values += _terms(key, label, cell, default)
            else:
                values += _cell(key, label, cell, default)
    return values


def _terms(key, label, cell, default):
    """Running prose: the whole text, plus each price in order."""
    text = plain(cell)
    if not text:
        return []
    values = [RawValue(f"{key}/terms", "text", label=label, timeline=[Segment(text)])]
    for index, (amount, after) in enumerate(prices(text), 1):
        values.append(RawValue(f"{key}/price-{index}", "price", unit_after(after, default),
                               "USD", label=label, timeline=[Segment(amount)]))
    return values


def _cell(key, label, cell, default):
    """One value per price; lines that differ only in date and amount form a timeline."""
    lines = [part.strip() for line in cell.split("\n")
             for part in re.split(r"(?<=\d{4}\.)\s+(?=\$)", line)]
    lines = [plain(line) for line in lines if line.strip()]
    if not any(PRICE_RE.search(line) for line in lines):
        text = " ".join(lines)
        if not text:
            return []
        return [RawValue(key, "text", label=label, timeline=[Segment(text)])]

    found = {}   # (qualifier, position) -> [wording, unit, segments, shape]
    for line in lines:
        if not PRICE_RE.search(line):
            # A note next to the prices is not a value. A dated one ("Free of charge
            # through February 28, 2027.") is a phase of the price that would be lost.
            if DATEISH_RE.search(line):
                raise ValueError("dated text next to the prices in a cell")
            continue
        start = end = None
        for word, day in _BOUND_RE.findall(line):
            if word.lower() in ("through", "until"):
                end = _iso(day)
            else:
                start = _iso(day)
        line = _BOUND_RE.sub("", line)
        # Any date left is phrasing this file does not read ("Jan 1, 2027", "1 March 2027",
        # "effective March 1, 2027"); it would become an undated price with the date in its key.
        if DATEISH_RE.search(line):
            raise ValueError("unknown dated phrasing in a price cell")
        # The bound would apply to every price on the line, leaving none of them current.
        if (start or end) and len(PRICE_RE.findall(line)) > 1:
            raise ValueError("a date on a line with several prices")
        template = PRICE_RE.sub("#", line).strip(" .,")
        spelled = template
        for sign, word in _OPERATORS:
            spelled = spelled.replace(sign, word)
        words = re.sub(r"^\s*and ", "", spelled.replace("#", " "))
        qualifier = slug(words) if re.search(r"[A-Za-z0-9]", words) else ""
        shape = _SHAPE_RE.findall(spelled.casefold())
        if shape[:1] == ["and"]:
            shape = shape[1:]
        for position, (amount, after) in enumerate(prices(line), 1):
            item = found.setdefault((qualifier, position),
                                    [template, unit_after(after, default), [], shape])
            # Lines joined into one timeline must differ only in amount and date. Anything
            # else (an operator slug() drops, a price pair next to a single price) would
            # merge different prices into one value and fake a schedule change.
            if item[3] != shape:
                raise ValueError(f"differently worded prices share the key {qualifier or 'price'}"
                                 f"-{position}: {item[0]!r} and {template!r}")
            item[2].append(Segment(amount, start, end))

    values = []
    positions = {}
    for qualifier, position in found:
        positions[qualifier] = max(position, positions.get(qualifier, 0))
    for (qualifier, position), (wording, unit, segments, _) in found.items():
        path = f"{key}/{qualifier}" if qualifier else key + "/price"
        if positions[qualifier] > 1:
            path += f"-{position}"
        shown = label if wording == "#" else f"{label}: {wording.replace('#', '…')}"
        # An undated current price next to a dated new one is the usual way to announce it.
        values.append(RawValue(path, "price", unit, "USD", label=shown,
                               timeline=close_timeline(segments)))
    return values


def _iso(day):
    return parse_date(day)    # full or abbreviated month
