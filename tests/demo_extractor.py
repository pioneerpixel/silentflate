"""Throwaway rule file for the synthetic fixtures (SPEC section 16). Not a vendor extractor."""

import re

from extractors.common import notices
from silentflate.helpers import astro_props, markdown_sections, pre_blocks, slug, tables
from silentflate.model import RawValue, Segment

EXTRACTOR_VERSION = "demo-1"
MIN_VALUES = 3
VOLATILE_KEYS = [r"/last-updated$"]


def extract(body):
    values = []
    for block in pre_blocks(body):
        tz = "America/Los_Angeles" if "Pacific time" in block else None
        for heading, anchor, section in markdown_sections(block):
            section_key = anchor or slug(heading)
            for table in tables(section):
                for name, text in (row[:2] for row in table[1:]):
                    limit = "per minute" in name.lower()
                    values.append(RawValue(
                        f"{section_key}/{slug(name)}", "limit" if limit else "price",
                        "per_minute" if limit else "per_1m_tokens",
                        None if limit else "USD", tz, f"{heading}, {name.lower()}", text=text))
            stamp = re.search(r"^Last updated: (.+)$", section, re.MULTILINE)
            if stamp:
                values.append(RawValue(f"{section_key}/last-updated", "text",
                                       label="Last updated", timeline=[Segment(stamp[1])]))
        # Dated notices, read like the real rule files read theirs (keys from the wording).
        values += notices(re.findall(r"^NOTICE: .+$", block, re.MULTILINE))
    for props in astro_props(body, r"PlanTable"):
        for row in props["rows"]:
            values.append(RawValue(f"plans/{slug(row['name'])}", "price", "per_month", "USD",
                                   None, row["name"], text=row["price"]))
    if not values:
        raise ValueError("no pricing structure found")
    return values


def tiers(key):
    """Every demo price is on the standard tier; the page has no plans."""
    return {} if key.endswith("/last-updated") else {"service": "standard"}


def sources(body):
    """Section previews for the export: one entry per table row."""
    found = {}
    for block in pre_blocks(body):
        for heading, anchor, section in markdown_sections(block):
            for table in tables(section):
                header = table[0]
                for row in table[1:]:
                    found[f"{anchor or slug(heading)}/{slug(row[0])}"] = {
                        "anchor": anchor, "heading": heading,
                        "cells": [[h, [c]] for h, c in zip(header, row)]}
    return found
