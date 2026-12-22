"""Generic extraction helpers for rule files (SPEC section 6.3). Pure functions."""

import json
import re
import unicodedata
from datetime import date, timedelta
from decimal import Decimal
from html.parser import HTMLParser

from .model import Segment

_VOID = frozenset(
    "area base br col embed hr img input link meta source track wbr".split()
)


class HelperError(ValueError):
    pass


def _parse(parser, markup):
    parser.feed(markup)
    parser.close()
    return parser


# -- html_text ---------------------------------------------------------------

_SELECTOR_RE = re.compile(r"([a-zA-Z][\w-]*)?(?:([.#])([\w-]+))?")


class _Select(HTMLParser):
    def __init__(self, tag, mark, name):
        super().__init__(convert_charrefs=True)
        self.tag, self.mark, self.name = tag, mark, name
        self.stack = []      # (tag, index into results or None)
        self.results = []

    def _matches(self, tag, attrs):
        if self.tag and tag != self.tag:
            return False
        if self.mark == "#":
            return attrs.get("id") == self.name
        if self.mark == ".":
            return self.name in (attrs.get("class") or "").split()
        return True

    def handle_starttag(self, tag, attrs):
        if tag == "br":
            self.handle_data("\n")
        if tag in _VOID:
            return
        index = None
        if self._matches(tag, dict(attrs)):
            index = len(self.results)
            self.results.append([])
        self.stack.append((tag, index))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        for _, index in self.stack:
            if index is not None:
                self.results[index].append(data)


def html_text(body, selector):
    """Text of each element matching `tag`, `#id`, `.class` or `tag.class`."""
    match = _SELECTOR_RE.fullmatch(selector)
    if not selector or not match:
        raise HelperError("unsupported selector")
    tag, mark, name = match.groups()
    parser = _Select(tag.lower() if tag else None, mark, name)
    return ["".join(chunks).strip() for chunks in _parse(parser, body).results]


def pre_blocks(body):
    """Unescaped text of every <pre> element."""
    parser = _Pre()
    _parse(parser, body)
    if parser.depth:
        parser.blocks.append("".join(parser.current))
    return parser.blocks


class _Pre(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.current = []
        self.blocks = []

    def handle_starttag(self, tag, attrs):
        if tag == "pre":
            self.depth += 1
        elif tag == "br" and self.depth:
            self.current.append("\n")

    def handle_endtag(self, tag):
        if tag == "pre" and self.depth:
            self.depth -= 1
            if not self.depth:
                self.blocks.append("".join(self.current))
                self.current = []

    def handle_data(self, data):
        if self.depth:
            self.current.append(data)


# -- text blocks -------------------------------------------------------------

_BLOCK = frozenset(
    "address article blockquote dd div dl dt figcaption figure h1 h2 h3 h4 h5 h6 hr li ol p "
    "section table td th tr ul".split())
_STRUCK = frozenset(("del", "s", "strike"))
_LINE_THROUGH_RE = re.compile(r"text-decoration[^;]*line-through", re.IGNORECASE)


class _Blocks(HTMLParser):
    def __init__(self, selector=None):
        super().__init__(convert_charrefs=True)
        self.select = _Select(*selector) if selector else None
        self.stack = []      # (tag, selected, text left out)
        self.blocks = []
        self.chunks = []
        self.tag = None      # the block element the current text began in

    def _flush(self):
        text = " ".join("".join(self.chunks).split())
        if text:
            self.blocks.append((self.tag, text))
        self.chunks, self.tag = [], None

    def handle_starttag(self, tag, attrs):
        if tag in _BLOCK or tag == "br":
            self._flush()
        if tag in _VOID:
            return
        attrs = dict(attrs)
        self.stack.append((
            tag, bool(self.select) and self.select._matches(tag, attrs),
            tag in _STRUCK or tag in ("script", "style")
            or bool(_LINE_THROUGH_RE.search(attrs.get("style") or ""))))

    def handle_endtag(self, tag):
        if tag in _BLOCK:
            self._flush()
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if any(left_out for _, _, left_out in self.stack) or (
                self.select and not any(selected for _, selected, _ in self.stack)):
            return
        if self.tag is None and data.strip():
            self.tag = next((t for t, _, _ in reversed(self.stack) if t in _BLOCK), None)
        self.chunks.append(data)


def text_blocks(markup, selector=None):
    """[(tag, text)] for every paragraph, list item, heading and so on, in page order; text
    that is struck out (replaced by the author) is left out. `selector`, as in html_text,
    limits it to the matching elements."""
    match = _SELECTOR_RE.fullmatch(selector) if selector else None
    if selector is not None and not match:
        raise HelperError("unsupported selector")
    parser = _parse(_Blocks(match and match.groups()), markup)
    parser._flush()
    return parser.blocks


# -- tables ------------------------------------------------------------------

class _Tables(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self.stack = []      # open tables: [rows, row or None, cell chunks or None]

    def _end_cell(self):
        top = self.stack[-1]
        if top[2] is not None:
            text = "".join(top[2])
            top[1].append("\n".join(" ".join(line.split()) for line in text.split("\n")).strip())
            top[2] = None

    def _end_row(self):
        self._end_cell()
        top = self.stack[-1]
        if top[1] is not None:
            top[0].append(top[1])
            top[1] = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            rows = []
            self.tables.append(rows)
            self.stack.append([rows, None, None])
        elif not self.stack:
            return
        elif tag == "tr":
            self._end_row()
            self.stack[-1][1] = []
        elif tag in ("td", "th"):
            self._end_cell()
            if self.stack[-1][1] is None:
                self.stack[-1][1] = []
            self.stack[-1][2] = []
        elif tag == "br" and self.stack[-1][2] is not None:
            self.stack[-1][2].append("\n")

    def handle_endtag(self, tag):
        if not self.stack:
            return
        if tag == "table":
            self._end_row()
            self.stack.pop()
        elif tag == "tr":
            self._end_row()
        elif tag in ("td", "th"):
            self._end_cell()

    def handle_data(self, data):
        if self.stack and self.stack[-1][2] is not None:
            self.stack[-1][2].append(data.replace("\n", " "))


def tables(markup):
    """Each <table> as a list of rows of cell text; header cells are kept."""
    parser = _parse(_Tables(), markup)
    while parser.stack:
        parser._end_row()
        parser.stack.pop()
    return parser.tables


# -- markdown ----------------------------------------------------------------

_HEADING_RE = re.compile(r"^##[ \t]+(.+?)(?:[ \t]*\{#([^}\s]+)\})?[ \t]*$", re.MULTILINE)


def markdown_sections(text):
    """(heading, anchor, body) for each `## Title {#anchor}`; anchor may be None."""
    found = list(_HEADING_RE.finditer(text))
    ends = [m.start() for m in found[1:]] + [len(text)]
    return [(m.group(1), m.group(2), text[m.end():end].strip("\r\n")) for m, end in zip(found, ends)]


# -- Astro -------------------------------------------------------------------

class _Islands(HTMLParser):
    def __init__(self, pattern, wrapper=None):
        super().__init__(convert_charrefs=True)
        self.pattern = pattern
        self.wrapper = wrapper
        self.stack = []      # (tag, attrs) of the open elements
        self.props = []
        self.wrappers = []   # per island: the wrapper attribute's value, or None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "astro-island" and re.search(
                self.pattern, attrs.get("component-url") or ""):
            self.props.append(attrs.get("props"))
            self.wrappers.append(next(
                (a[self.wrapper] for _, a in reversed(self.stack) if self.wrapper in a), None))
        if tag not in _VOID:
            self.stack.append((tag, attrs))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return


def _astro_value(pair):
    if not (isinstance(pair, list) and len(pair) in (1, 2) and type(pair[0]) is int):
        raise HelperError("not an Astro [tag, value] pair")
    tag = pair[0]
    value = pair[1] if len(pair) == 2 else None
    if tag == 0:
        if isinstance(value, dict):
            return {k: _astro_value(v) for k, v in value.items()}
        if isinstance(value, list):
            raise HelperError("unexpected list under Astro tag 0")
        return value
    if tag == 1 and isinstance(value, list):
        return [_astro_value(v) for v in value]
    raise HelperError("unsupported Astro tag")


def _decode_props(raw, exact=False):
    # exact: numbers with a fraction or exponent become Decimal, not float, so that a rule
    # file can write them in fixed point (repr(0.00005) is "5e-05").
    data = json.loads(raw or "{}", parse_float=Decimal if exact else None)
    if not isinstance(data, dict):
        raise HelperError("Astro props are not an object")
    return {k: _astro_value(v) for k, v in data.items()}


def astro_props(body, component_pattern, exact=False):
    """Decoded props of each <astro-island> whose component-url matches. With `exact`,
    JSON numbers with a fraction or exponent are Decimal instead of float."""
    return [_decode_props(raw, exact)
            for raw in _parse(_Islands(component_pattern), body).props]


def astro_islands(body, component_pattern, wrapper, exact=False):
    """(props, value) per matching island; value is the `wrapper` attribute of the
    nearest enclosing element that has it, or None. `exact` as in astro_props."""
    parser = _parse(_Islands(component_pattern, wrapper), body)
    return [(_decode_props(raw, exact), value)
            for raw, value in zip(parser.props, parser.wrappers)]


# -- timelines ---------------------------------------------------------------

_MONTHS = (
    "January|February|March|April|May|June|July|August|September|October|November|December"
)
_MONTH = rf"(?:{_MONTHS}|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)"
_MONTH_NUMBERS = {name[:3].lower(): n for n, name in enumerate(_MONTHS.split("|"), 1)}
# A full or abbreviated month name ("January 1, 2027", "Jan 1, 2027", "Sept. 30, 2027").
DATE = rf"{_MONTH}\.?\s+\d{{1,2}},\s+\d{{4}}"
_PHRASE_RE = re.compile(
    rf"\s*(?P<value>.+?)\s+(?P<word>through|until|starting|from)\s+(?P<date>{DATE})"
    rf"(?!\d)\.?(?:\s*/(?=\s)|(?=\s)|$)",
    re.IGNORECASE | re.DOTALL,
)
# " / " before a currency amount separates two values in one cell ("$0.30 / $0.50 starting
# March 1, 2027."). Other slashes belong to a value: "$1 / 1M tokens", "(text / image)".
_VALUES_RE = re.compile(r"\s+/\s+(?=[$\u20ac\u00a3\u00a5])")
# Anything that looks date-related outside a recognised phrase is unknown phrasing.
_DATE_WORD = (
    r"(?:through|until|starting|from|beginning|effective|ending|expires?|after|before|since"
    r"|by|in|early|mid|late|Q[1-4])"
)
# A bare number or keyword is a plain value ("2000", "Starting at $0.30"); it takes
# something date-shaped to count. Public: rule files that read their own date phrases
# use it to refuse dated wording they do not recognise.
DATEISH_RE = re.compile(
    rf"\b{_MONTH}\b\.?\s+\d"                                     # January 1, Jan 2027
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}\b"                    # 1 January
    rf"|\b\d{{4}}-\d{{2}}-\d{{2}}\b|\b\d{{1,2}}/\d{{1,2}}/\d{{2,4}}\b"
    rf"|\b{_DATE_WORD}[\s-]+(?:the\s+)?(?:{_MONTH}\b|20\d{{2}}\b(?!\s*(?:tokens|requests)))",
    re.IGNORECASE,
)


def parse_date(text):
    """ISO date from a DATE match. Month names are matched here, not by strptime, whose
    names depend on the locale."""
    match = re.fullmatch(r"([A-Za-z]+)\.?\s+(\d{1,2}),\s+(\d{4})", " ".join(text.split()))
    try:
        month = _MONTH_NUMBERS[match[1][:3].lower()]
        return date(int(match[3]), month, int(match[2])).isoformat()
    except (TypeError, KeyError, ValueError):
        raise HelperError("date does not exist") from None


def _undated(piece):
    piece = piece.strip()
    if not piece or DATEISH_RE.search(piece):
        raise HelperError("unknown dated phrasing")
    return Segment(piece)


def parse_timeline(text):
    """Segments from 'X through <date>.', 'X starting <date>.', until, from or plain X.
    An undated value may come before a dated one ('X / Y starting D.') or after one
    ('Y through D. / X'), separated by ' / ' before a currency amount; close_timeline
    then closes it against the date."""
    text = unicodedata.normalize("NFKC", text).strip()
    if not text:
        raise HelperError("empty value")
    segments = []
    pos = 0
    separated = False          # the last phrase ended with " / "
    while pos < len(text):
        match = _PHRASE_RE.match(text, pos)
        if not match:
            break
        *before, value = _VALUES_RE.split(match["value"].strip())
        segments += [_undated(piece) for piece in before]
        if DATEISH_RE.search(value):
            raise HelperError("unknown dated phrasing")
        day = parse_date(match["date"])
        if match["word"].lower() in ("through", "until"):
            segments.append(Segment(value, None, day))
        else:
            segments.append(Segment(value, day, None))
        separated = match.group(0).rstrip().endswith("/")
        pos = match.end()
    rest = text[pos:].strip()
    if segments:
        if rest:
            if not (separated and re.match(r"[$\u20ac\u00a3\u00a5]", rest)):
                raise HelperError("unknown dated phrasing")
            segments += [_undated(piece) for piece in _VALUES_RE.split(rest)]
        return close_timeline(segments)
    if DATEISH_RE.search(text):
        raise HelperError("unknown dated phrasing")
    return [Segment(text)]


def _shift(day, days):
    try:
        return (date.fromisoformat(day) + timedelta(days=days)).isoformat()
    except (TypeError, ValueError, OverflowError):   # OverflowError: past 0001-01-01 or 9999-12-31
        raise HelperError("date does not exist") from None


def close_timeline(segments):
    """Close the one undated segment against dated neighbours that only start
    ('X' + 'Y starting D' gives X until D-1) or only end ('Y through D' + 'X'
    gives X from D+1). Anything else is returned unchanged, so a real overlap
    still fails validation."""
    segments = list(segments)
    undated = [i for i, s in enumerate(segments) if s.from_ is None and s.until is None]
    dated = [s for s in segments if s.from_ is not None or s.until is not None]
    if len(undated) != 1 or not dated:
        return segments
    index = undated[0]
    value = segments[index].value
    if all(s.from_ is not None and s.until is None for s in dated):
        closed = Segment(value, None, _shift(min(s.from_ for s in dated), -1))
    elif all(s.until is not None and s.from_ is None for s in dated):
        closed = Segment(value, _shift(max(s.until for s in dated), 1), None)
    else:
        return segments
    segments[index] = closed
    return segments


# -- keys --------------------------------------------------------------------

def slug(text):
    """A key segment: [a-z0-9][a-z0-9._-]*"""
    text = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", text))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = re.sub(r"[^a-z0-9._-]+", "-", text)
    text = re.sub(r"-{2,}", "-", text).strip("._-")
    if not text:
        raise HelperError("nothing to build a key from")
    return text
