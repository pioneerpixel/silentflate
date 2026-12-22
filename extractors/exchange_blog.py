"""Rule file for the Exchange Team blog: the sentences of a post that name a time still to
come when it was published. The category page lists the latest 10 posts, with a revision
number each; both pages carry their data as JSON."""

import json
import re

from silentflate.helpers import DATE, HelperError, parse_date, text_blocks
from silentflate.model import Post, RawValue

from .blog import is_ahead, segment, undated_slug, unique

EXTRACTOR_VERSION = "exchange-1"
MIN_VALUES = 0            # most posts announce nothing with a date
MIN_POSTS = 5
_SITE = "https://techcommunity.microsoft.com"
POST_URL = re.escape(_SITE) + r"/blog/exchange/[a-z0-9-]+/\d+"

_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z\"\u201c])")
# "December 9, 2026: Added a FAQ section", "Updated December 10, 2026."
_LOGGED_RE = re.compile(
    rf"(?:(?:last )?(?:updated?|edit(?:ed)?)\b(?: on)?[:\s]*)?({DATE})\s*(?:[:.\u2013-]|$)",
    re.IGNORECASE)


def _is_log(sentence, edited):
    """Whether the sentence opens with a day that was over at the last edit: a line of the
    post's own list of updates, not an announcement."""
    match = _LOGGED_RE.match(sentence)
    try:
        return bool(match) and parse_date(match[1]) <= edited
    except HelperError:
        return False


def _messages(body):
    data = json.loads(_DATA_RE.search(body)[1])
    state = data["props"]["pageProps"]["apolloState"]
    return [item for item in state.values()
            if isinstance(item, dict) and item.get("__typename") == "BlogTopicMessage"]


def posts(body):
    paths = {path.rpartition("/")[2]: path
             for path in re.findall(r'href="(/blog/exchange/[a-z0-9-]+/\d+)"', body)}
    return [Post(str(item["uid"]), _SITE + paths[str(item["uid"])], str(item["revisionNum"]))
            for item in _messages(body)
            if (item.get("board") or {}).get("__ref") == "Blog:board:Exchange"]


def extract(body):
    # The post is the one message with its whole text; others are only named.
    (post,) = [item for item in _messages(body) if isinstance(item.get("body"), str)]
    title, posted = " ".join(post["subject"].split()), post["postTime"][:10]
    if not title or not re.fullmatch(r"\d{4}-\d\d-\d\d", posted):
        raise ValueError("a post without a title or a date")
    edited = (post.get("lastPublishTime") or posted)[:10]
    values = {}
    for _, text in text_blocks(post["body"]):
        for sentence in _SENTENCE_RE.split(text):
            if not is_ahead(sentence, posted) or _is_log(sentence, edited):
                continue
            key = unique("dates/" + undated_slug(sentence), values)
            values[key] = RawValue(key, "text", label=title,
                                   timeline=[segment(sentence, posted)])
    return list(values.values())
