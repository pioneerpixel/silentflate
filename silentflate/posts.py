"""The posts that feeds have listed (SPEC section 7.5): checks on a list, and what the
database knows about each post. Fetching them is in feeds.py."""

import re
from dataclasses import replace
from datetime import timedelta
from urllib.parse import urlsplit

from .clock import iso
from .config import ACTIVE, Page
from .extract import ExtractionError
from .model import Post

MAX_LISTED = 100
REREAD_AFTER = timedelta(hours=24)    # a post that states a coming date
RETRY_AFTER = timedelta(hours=6)      # a post whose last fetch failed

# Still followed: on the list, not read yet (unless it cannot be read), or with a date that
# has not been evaluated.
_ACTIVE = ("(p.listed = 1 OR (p.read_revision IS NOT p.revision AND s.status = 'OK') "
           "OR p.last_date >= substr(COALESCE(s.last_evaluated_at, p.last_date), 1, 10))")


def checked(feed, rules, found):
    """The list as [Post], or ExtractionError. The one place where an address from a page is
    fetched (SPEC 2.3), so it must be on the feed's own host and of the rule file's form."""
    posts = list(found)
    if not rules.MIN_POSTS <= len(posts) <= MAX_LISTED:
        raise ExtractionError(f"the list has {len(posts)} posts")
    host = urlsplit(feed.url).hostname
    for post in posts:
        if not isinstance(post, Post) or not all(
                isinstance(part, str) for part in (post.id, post.url, post.revision)):
            raise ExtractionError("posts() must return Post objects")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,59}", post.id) or not post.revision:
            raise ExtractionError("a post without a usable id or revision")
        parts = urlsplit(post.url)
        if (parts.scheme, parts.netloc) != ("https", host) or len(post.url) > 500 \
                or not re.fullmatch(rules.POST_URL, post.url):
            raise ExtractionError("a post address of an unknown form")
    if len({post.id for post in posts}) != len(posts):
        raise ExtractionError("the list names a post twice")
    return posts


def page_of(feed, post):
    return Page(f"{feed.id}.{post.id}", feed.vendor, post.url, feed.extractor, feed.state)


def is_news(db, feed, posts):
    """Whether the list differs from the one read before."""
    before = {(row["page_id"], row["revision"]) for row in db.query(
        "SELECT page_id, revision FROM posts WHERE feed_id = ? AND listed = 1", (feed.id,))}
    return before != {(page_of(feed, post).id, post.revision) for post in posts}


def list_statements(db, feed, posts, now):
    """Statements that store a list that was read. Posts of the first list are the feed's
    starting point; a post found later is news, so the dates it states are changes."""
    first = not db.query("SELECT 1 AS found FROM posts WHERE feed_id = ? LIMIT 1", (feed.id,))
    return [("UPDATE posts SET listed = 0 WHERE feed_id = ?", (feed.id,))] + [
        ("INSERT INTO posts (page_id, feed_id, revision, listed, announce, first_seen) "
         "VALUES (?, ?, ?, 1, ?, ?) ON CONFLICT (page_id) DO UPDATE SET "
         "revision = excluded.revision, listed = 1",
         (page_of(feed, post).id, feed.id, post.revision, int(not first), iso(now)))
        for post in posts]


def _pages(db, config, where, args=(), order="p.first_seen"):
    """Pages of posts, with the feed's own settings from the config."""
    feeds = {feed.id: feed for feed in config.feeds}
    marks = ", ".join("?" * len(feeds))
    rows = db.query(
        "SELECT p.page_id, p.feed_id, g.url FROM posts p JOIN pages g ON g.page_id = p.page_id "
        f"JOIN page_state s ON s.page_id = p.page_id WHERE p.feed_id IN ({marks}) AND {where} "
        f"ORDER BY {order}, p.page_id", (*feeds, *args)) if feeds else []
    return [replace(feeds[row["feed_id"]], id=row["page_id"], url=row["url"]) for row in rows]


def known(db, config):
    """Every post ever listed."""
    return _pages(db, config, "1 = 1")


def active(db, config):
    """Not those of a paused feed (SPEC 14): nothing is read or evaluated there."""
    return [post for post in _pages(db, config, _ACTIVE) if post.state == ACTIVE]


def exported(db, config, since):
    """Posts that can give a deadline no older than the date `since`."""
    return _pages(db, config, "(p.last_date >= ? OR EXISTS (SELECT 1 FROM changes c WHERE "
                  "c.page_id = p.page_id AND c.cause = 'schedule' AND c.effective_at >= ?))",
                  (since, since))


def waiting_for_copy(db, config):
    """Posts whose public copy may still have to be looked for, the least tried first."""
    found = _pages(db, config, _ACTIVE[:-1] + " OR EXISTS (SELECT 1 FROM captures c WHERE "
                   "c.page_id = p.page_id AND c.state = 'WAITING'))", order="(SELECT "
                   "TOTAL(c.attempts) FROM captures c WHERE c.page_id = p.page_id), p.first_seen")
    return [post for post in found if post.state == ACTIVE]


def due(db, feed, version, now, limit):
    """Ids of the posts to fetch in this run: new and edited ones and those read with another
    version of the rule file first, then those that state a coming date and were not read for
    a day. One that failed waits for RETRY_AFTER."""
    rows = db.query(
        "SELECT p.page_id, s.status, (p.read_revision IS NOT p.revision "
        "OR b.extractor_version IS NOT ?) AS unread, "
        "p.last_date, (SELECT MAX(f.requested_at) FROM fetches f WHERE f.page_id = p.page_id) "
        "AS at FROM posts p JOIN page_state s ON s.page_id = p.page_id "
        "LEFT JOIN snapshots b ON b.snapshot_id = s.baseline_snapshot_id "
        f"WHERE p.feed_id = ? AND {_ACTIVE} ORDER BY unread DESC, at, p.first_seen, p.page_id",
        (version, feed.id))
    today, found = iso(now)[:10], []
    for row in rows:
        if row["at"] and row["status"] != "OK" and row["at"] > iso(now - RETRY_AFTER):
            continue
        coming = row["last_date"] and row["last_date"] >= today
        if row["unread"] or (coming and row["at"] <= iso(now - REREAD_AFTER)):
            found.append(row["page_id"])
    return found[:limit]


def summary(db, feed):
    return db.query(
        "SELECT COUNT(*) AS known, COALESCE(SUM(listed), 0) AS listed, "
        "COALESCE(SUM(read_revision IS NOT revision), 0) AS unread FROM posts "
        "WHERE feed_id = ?", (feed.id,))[0]
