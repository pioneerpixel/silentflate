"""Escaping for page-derived text on its way to logs, terminals and JSON files."""

import json
import logging
import re

# DEL, C1 controls, line/paragraph separators and bidirectional controls.
# json.dumps already escapes everything below U+0020.
_JSON_EXTRA = re.compile("[\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]")


def safe(value):
    """One printable ASCII line: control and non-ASCII characters are escaped."""
    return str(value).encode("unicode_escape").decode("ascii")


def dumps(obj, **kwargs):
    """json.dumps that leaves no raw control or direction character in the output."""
    kwargs.setdefault("ensure_ascii", False)
    kwargs.setdefault("sort_keys", True)
    text = json.dumps(obj, **kwargs)
    return _JSON_EXTRA.sub(lambda m: "\\u%04x" % ord(m.group()), text)


class SafeFormatter(logging.Formatter):
    """Escapes the whole formatted record, tracebacks included."""

    def format(self, record):
        return safe(super().format(record))
