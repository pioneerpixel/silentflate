"""Rule file for the OpenAI API pricing page.

The complete price lists are in Astro island props. Long-context prices of the
flagship models are only in the server-rendered tables, so those are read too
and must agree with the props.
"""

import html
import re
from decimal import Decimal

from silentflate.helpers import DATEISH_RE, astro_islands, slug, tables
from silentflate.model import RawValue, Segment

from .common import notices, plain, prices, unit_after

EXTRACTOR_VERSION = "openai-2"   # Colliding notices keep both texts
MIN_VALUES = 450

_PER_TOKENS = "per_1m_tokens"
_FLAGSHIP = {3: ("input", "cached-input", "output"),
             4: ("input", "cached-input", "cache-write-30m", "output")}
_SHORT_LONG_RE = re.compile(r"Short \$([\d.]+) Long \$([\d.]+)")


_SERVICE_TIERS = ("standard", "batch", "flex", "priority", "fast", "ultrafast")


def tiers(key):
    """The service tier a value belongs to, read from its key (section/tier/...), or {}
    (tools, notices). Metadata only: not part of any value."""
    parts = key.split("/")
    if len(parts) >= 3 and parts[0] != "notices" and parts[1] in _SERVICE_TIERS:
        return {"service": parts[1]}
    return {}


def extract(body):
    found = astro_islands(body, r"/pricing\.|SwitcherSelector", "data-value", exact=True)
    islands = [props for props, _ in found]
    flagship, values, pending = {}, [], {}
    for props, pane in found:
        if "options" in props and "id" in props:
            pending[props["id"]] = [option["value"] for option in props["options"]]
        elif "tier" in props:
            flagship[props["tier"]] = props["rows"]
        elif "headings" in props:
            values += _island(props, pane, pending)
    if set(flagship) != {"standard", "fast", "ultrafast", "batch"}:
        raise ValueError("flagship price lists are missing")
    for tier, rows in flagship.items():
        for row in rows:
            name, cells = _name(row[0]), row[1:]
            for column, cell in zip(_FLAGSHIP[len(cells)], cells):
                values += _value(f"flagship/{tier}/{slug(name)}/{column}",
                                 f"{name}, {tier}, {column}", cell, _PER_TOKENS)
    values += _long_context(body, flagship)
    values += _static_tables(body)
    footnotes = [p["footnote"]["__pricingHtml"] for p in islands
                 if isinstance(p.get("footnote"), dict)]
    return values + notices(_paragraphs(body, footnotes))


def _name(cell):
    return cell["label"] if isinstance(cell, dict) else cell


def _value(key, label, cell, default):
    """A number, "$x / unit" text, "Free", or "-" (not offered: no value). Raises for one
    price with a date, or with a unit this file does not know: read as a plain price, the
    date would be lost and the amount stored per the column's unit."""
    if isinstance(cell, (int, float, Decimal)) and not isinstance(cell, bool):
        return [RawValue(key, "price", default, "USD", label=label,
                         timeline=[Segment(_fixed(cell))])]
    if cell == "-":
        return []
    found = prices(cell)
    if len(found) == 1:
        amount, after = found[0]
        if DATEISH_RE.search(cell):
            raise ValueError(f"a date in a price cell: {cell!r}")
        if re.search(r"/|\bper\b", after) and unit_after(after, None) is None:
            raise ValueError(f"unknown unit in a price cell: {cell!r}")
        return [RawValue(key, "price", unit_after(after, default), "USD", label=label,
                         timeline=[Segment(amount)])]
    return [RawValue(key, "text", label=label, timeline=[Segment(cell)])]


def _fixed(number):
    """Fixed-point text: repr(0.00005) is "5e-05", which is not a price (SPEC 5)."""
    exact = Decimal(repr(number)) if isinstance(number, float) else Decimal(number)
    return format(exact, "f")


def _columns(headings):
    return [slug(h if isinstance(h, str) else h["__pricingTooltipHeading"]["label"])
            for h in headings]


# Islands behind a Standard/Batch style switch sit in a pane that names their tier. The
# switch's option order must say the same, or the page is not laid out as expected.
_SWITCHED = {"image-pricing-expanded": "multimodal-image-pricing",
             "specialized-pricing-expanded": "specialized-pricing",
             "ft-pricing-expanded": "ft-pricing"}


def _island(props, pane, pending):
    columns = _columns(props["headings"])
    switch = _SWITCHED.get(props.get("expandedQueryParam"))
    tier = "standard"
    if switch:
        if not pending.get(switch):
            raise ValueError(f"more price lists than options for {switch}")
        option = pending[switch].pop(0)
        if pane != option:
            raise ValueError(f"pane and option order disagree for {switch}")
        tier = pane
    elif pane not in (None, "standard"):
        raise ValueError("a price list in an unknown switch")

    if columns[0] == "tool":
        return _tools(props["groups"])
    section = {"category": "specialized", "model": "models"}[columns[0]]
    if columns[:2] == ["model", "training"]:
        section = "fine-tuning"
    elif "active-audio" in columns:
        section = "live"
    elif "use-case" in columns:
        section = "transcription"
    elif "modality" in columns:
        section = "multimodal"
    elif section == "models":
        raise ValueError("unknown price list")
    default = _PER_TOKENS

    values = []
    if section == "specialized":
        names = columns[2:]
        for group in props["groups"]:
            long = group.get("longContextPrices", {})
            for row in group["rows"]:
                model = _name(row[0])
                base = f"specialized/{tier}/{slug(model)}"
                for suffix, cells in (("", row[1:]), ("-long", long.get(model, []))):
                    for column, cell in zip(names, cells, strict=bool(cells)):
                        values += _value(f"{base}/{column}{suffix}",
                                         f"{model}, {tier}, {column}{suffix}", cell, default)
        return values

    if "groups" in props:
        for group in props["groups"]:
            model = group["model"]
            for row in group["rows"]:
                kind = row[0]
                for column, cell in zip(columns[2:], row[1:], strict=True):
                    values += _value(
                        f"{section}/{tier}/{slug(model)}/{slug(kind)}/{column}",
                        f"{model}, {kind}, {tier}, {column}", cell, default)
    else:
        for row in props["rows"]:
            model = _name(row[0])
            for column, cell in zip(columns[1:], row[1:], strict=True):
                values += _value(f"{section}/{tier}/{slug(model)}/{column}",
                                 f"{model}, {tier}, {column}", cell, default)
    return values


def _strip(markup):
    text = re.sub(r"<br\s*/?>", "; ", markup)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", text)).split())


def _tools(groups):
    values = []
    for group in groups:
        for row in group["rows"]:
            cells = [_strip(c["__pricingHtml"]) if isinstance(c, dict) else c for c in row]
            key = f"tools/{slug(group['model'])}/{slug(cells[0])}"
            label = f"{group['model']}, {cells[0]}"
            text = cells[-1]
            values.append(RawValue(f"{key}/terms", "text", label=label, timeline=[Segment(text)]))
            for index, (amount, after) in enumerate(prices(text), 1):
                values.append(RawValue(f"{key}/price-{index}", "price", unit_after(after, None),
                                       "USD", label=label, timeline=[Segment(amount)]))
    return values


def _long_context(body, flagship):
    """The first four server tables with prompt caching are standard, fast, ultrafast, batch."""
    found = [t for t in tables(body) if len(t) > 2 and t[1][:1] == ["Model"]
             and "30m write" in t[1]]
    if len(found) < 4:
        raise ValueError("flagship tables are missing")
    values = []
    for tier, table in zip(("standard", "fast", "ultrafast", "batch"), found):
        short_inputs = {_name(row[0]): row[1] for row in flagship[tier]}
        columns = [slug(c).replace("30m-write", "cache-write-30m")
                   .replace("12h-write", "cache-write-12h") for c in table[1][1:]]
        for row in table[2:]:
            model = row[0]
            for column, cell in zip(columns, row[1:], strict=True):
                match = _SHORT_LONG_RE.fullmatch(" ".join(cell.split()))
                if not match:
                    raise ValueError("unknown flagship table cell")
                short, long = match.groups()
                if column == "input" and Decimal(short) != short_inputs.get(model):
                    raise ValueError("flagship table and price list disagree")
                key = f"flagship/{tier}/{slug(model)}/{column}"
                if column == "cache-write-12h":   # not in the props at all
                    values += _value(key, f"{model}, {tier}, {column}", "$" + short, _PER_TOKENS)
                values += _value(key + "-long", f"{model}, {tier}, {column}, long context",
                                 "$" + long, _PER_TOKENS)
    return values


def _static_tables(body):
    """Price tables that no island renders (audio understanding)."""
    values = []
    outside = re.sub(r"<astro-island\b.*?</astro-island>", " ", body, flags=re.DOTALL)
    for table in tables(outside):
        if not any("$" in cell for row in table for cell in row):
            continue
        if table[0][:2] != ["Model", "Modality"]:
            raise ValueError("an unknown price table")
        columns = [slug(c) for c in table[0][2:]]
        for row in table[1:]:
            model, modality = row[0], row[1]
            for column, cell in zip(columns, row[2:], strict=True):
                values += _value(
                    f"audio-understanding/{slug(model)}/{slug(modality)}/{column}",
                    f"{model}, {modality}, {column}", cell, _PER_TOKENS)
    return values


def _paragraphs(body, footnotes):
    text = re.sub(r"<(script|style|table|svg)\b.*?</\1>", " ", body, flags=re.DOTALL)
    for footnote in footnotes:
        text += "\n" + footnote.replace("<br />", "\n") + "\n"
    text = re.sub(r"</(?:p|div|li|h\d)>|<br\s*/?>", "\n", text)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return [line.strip() for line in text.split("\n") if line.strip()]
