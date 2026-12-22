"""Rule file for the Google Workspace Updates blog: how each update rolls out, per release
track. The feed lists the latest 25 posts; every value comes from the post's own page."""

import re
import xml.etree.ElementTree as ElementTree

from silentflate.helpers import html_text, parse_date, slug, text_blocks
from silentflate.model import Post, RawValue

from .blog import is_ahead, segment, undated_slug, unique

EXTRACTOR_VERSION = "workspace-1"
MIN_VALUES = 0            # some posts have no rollout
MIN_POSTS = 5
POST_URL = r"https://workspaceupdates\.googleblog\.com/20\d\d/\d\d/[\w.-]+\.html"

_ATOM = "{http://www.w3.org/2005/Atom}"
_TRACK_RE = re.compile(
    r"((?:Rapid|Scheduled)(?: Release)?(?:,? (?:and|&) (?:Rapid|Scheduled)(?: Release)?)?)"
    r"(?: domains?| track)?\s*:\s*(.*)", re.IGNORECASE)


def posts(body):
    # Only the five built-in entities are needed; a document type could define more.
    if re.search(r"<!(?:DOCTYPE|ENTITY)", body, re.IGNORECASE):
        raise ValueError("a feed with a document type")
    found = []
    for entry in ElementTree.fromstring(body.lstrip("\ufeff")).findall(_ATOM + "entry"):
        if "Weekly Recap" in [c.get("term") for c in entry.findall(_ATOM + "category")]:
            continue   # repeats other posts, without dates
        number = re.fullmatch(r"tag:blogger\.com,1999:blog-\d+\.post-(\d+)",
                              entry.findtext(_ATOM + "id") or "")
        links = [link.get("href") for link in entry.findall(_ATOM + "link")
                 if link.get("rel") == "alternate"]
        if not number or len(links) != 1:
            raise ValueError("an entry without an id or a link")
        found.append(Post(number[1], links[0], entry.findtext(_ATOM + "updated") or ""))
    return found


def _only(body, selector):
    (text,) = html_text(body, selector)
    return " ".join(text.split())


def extract(body):
    title = _only(body, "h1.blog-post-full__title")
    posted = parse_date(_only(body, "p.blog-post-full__date"))
    blocks = text_blocks(body, "div.blog-post-full__body")
    if not title or not blocks:
        raise ValueError("no post on the page")

    lines, inside = [], False
    for tag, text in blocks:
        if re.fullmatch(r"h[1-6]", tag or ""):
            inside = bool(re.match(r"Rollout\b", text, re.IGNORECASE))
        elif inside:
            lines.append(text)

    values, tracks = {}, ()
    for line in lines:
        match = _TRACK_RE.fullmatch(line)
        if match:
            named = match[1].lower()
            tracks = [f"{word}-release" for word in ("rapid", "scheduled") if word in named]
            line = match[2].strip()
            if not line:
                continue   # the lines below belong to these tracks
            # Both tracks in one line are two values, so that splitting the line later is
            # an edit of the same values.
            keys = [(f"rollout/{track}/pace", track) for track in tracks]
            tracks = ()
        elif tracks:
            part = re.match(r"([^:]{1,60}):\s", line)
            name = slug(part[1]) if part else undated_slug(line, 60)
            keys = [(f"rollout/{track}/{name}", track) for track in tracks]
        elif is_ahead(line, posted):
            keys = [(f"rollout/notes/{undated_slug(line)}", None)]
        else:
            continue
        for key, track in keys:
            key = unique(key, values)
            label = f"{title}, {track}, rollout" if track else f"{title}, rollout"
            values[key] = RawValue(key, "text", label=label, timeline=[segment(line, posted)])
    return list(values.values())


def tiers(key):
    """The release track, so that both tracks of an update can be shown together."""
    parts = key.split("/")
    return {"service": parts[1]} if parts[1:2] and parts[1].endswith("-release") else {}
