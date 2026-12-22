"""Throwaway rule file for a feed (SPEC section 7.5). List: <a rel="post" id="7" data-rev="1"
href="...">; post: <h1>title</h1><p class="posted">2026-12-20</p><li>sentence</li>."""

import re

from extractors.blog import segment, undated_slug
from silentflate.helpers import html_text, text_blocks
from silentflate.model import Post, RawValue

EXTRACTOR_VERSION = "blog-1"
MIN_VALUES = 0
MIN_POSTS = 1
POST_URL = r"https://blog\.test/p/[a-z0-9-]+"


def posts(body):
    return [Post(*found) for found in re.findall(
        r'<a rel="post" id="([^"]*)" href="([^"]*)" data-rev="([^"]*)">', body)]


def extract(body):
    (title,), (posted,) = html_text(body, "h1"), html_text(body, "p.posted")
    return [RawValue("dates/" + undated_slug(text), "text", label=title,
                     timeline=[segment(text, posted)])
            for tag, text in text_blocks(body) if tag == "li"]
