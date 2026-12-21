"""Loads and runs a rule file and validates its output (SPEC section 6)."""

import functools
import importlib
import re
import zoneinfo

from . import helpers
from .canon import canonicalize, is_masked
from .model import RawValue, Segment, valid_key


@functools.cache
def _zones():
    """The installed zone names. Reading them walks the tz database, so once per process."""
    return frozenset(zoneinfo.available_timezones())


class ExtractionError(Exception):
    """The extractor is broken (SPEC section 11.3)."""


class RuleFileError(Exception):
    """The rule file does not satisfy the contract."""


def load_rules(module_name):
    rules = importlib.import_module(module_name)
    version = getattr(rules, "EXTRACTOR_VERSION", None)
    minimum = getattr(rules, "MIN_VALUES", None)
    volatile = getattr(rules, "VOLATILE_KEYS", [])
    if not isinstance(version, str) or not version:
        raise RuleFileError("EXTRACTOR_VERSION must be a non-empty string")
    if type(minimum) is not int or minimum < 0:
        raise RuleFileError("MIN_VALUES must be a non-negative integer")
    if not callable(getattr(rules, "extract", None)):
        raise RuleFileError("extract(body) is missing")
    if not isinstance(volatile, (list, tuple)):
        raise RuleFileError("VOLATILE_KEYS must be a list")
    for pattern in volatile:
        re.compile(pattern)
    return rules


def _segments(raw):
    if (raw.text is None) == (raw.timeline is None):
        raise ExtractionError("a value needs exactly one of text or timeline")
    if raw.text is not None:
        return helpers.parse_timeline(raw.text)
    segments = [s if isinstance(s, Segment) else Segment.from_dict(s) for s in raw.timeline]
    if not all(isinstance(s.value, str) for s in segments):
        raise ExtractionError("segment values must be strings")
    return segments


def run_extraction(rules, body):
    """({key: Value}, masked keys). Raises ExtractionError when broken."""
    try:
        raws = list(rules.extract(body))
        values = {}
        # Windows without tzdata has no zone list to check names against.
        zones = _zones()
        for raw in raws:
            if not isinstance(raw, RawValue):
                raise ExtractionError("extract() must return RawValue objects")
            if not valid_key(raw.key):
                raise ExtractionError("invalid key")
            if raw.key in values:
                raise ExtractionError("duplicate key " + raw.key)
            value = canonicalize(raw, _segments(raw))
            if value.currency and not re.fullmatch(r"[A-Z]{3}", value.currency):
                raise ExtractionError("currency is not an ISO 4217 code")
            if value.tz and zones and value.tz not in zones:
                raise ExtractionError("unknown time zone")
            values[raw.key] = value
    except ExtractionError:
        raise
    except Exception as exc:
        raise ExtractionError(f"{type(exc).__name__}: {exc}") from None
    if len(values) < rules.MIN_VALUES:
        raise ExtractionError(f"{len(values)} values, fewer than MIN_VALUES={rules.MIN_VALUES}")
    patterns = getattr(rules, "VOLATILE_KEYS", [])
    return values, frozenset(k for k in values if is_masked(k, patterns))
