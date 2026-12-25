import json
import unittest
from datetime import timedelta
from unittest import mock

import demo_blog
from silentflate import archive, config as config_module, feeds, posts
from silentflate.extract import ExtractionError
from silentflate.model import FetchResult, Post
from silentflate.pipeline import run, verify

from fakes import Harness, config_data, page
from test_archive import FakeArchive

LIST = "https://blog.test/list"
FEED = {"id": "blog", "vendor": "example", "url": LIST, "extractor": "demo_blog"}
ROLLOUT = "The rollout starts on January 11, 2027."
LATER = "The rollout starts on January 25, 2027."


def post_url(number):
    return f"https://blog.test/p/post-{number}"


def post(*sentences, posted="2026-12-20", title="An update"):
    items = "".join(f"<li>{s}</li>" for s in sentences)
    return f'<h1>{title}</h1><p class="posted">{posted}</p><ul>{items}</ul>'


class Blog:
    """Answers the list and the posts from `posts` {number: (revision, body)}; `listed` are
    the numbers on the list. A body can be a FetchResult."""

    def __init__(self, harness):
        self.h, self.site = harness, harness.deps.fetcher
        self.posts, self.listed, self.requests, self.answer = {}, None, [], None

    def get(self, url, headers):
        if not url.startswith("https://blog.test/") or url.endswith("robots.txt"):
            return self.site.get(url, headers)
        self.requests.append(url)
        if url == LIST:
            return self.answer or page("<html>" + "".join(
                f'<a rel="post" id="{n}" href="{post_url(n)}" data-rev="{self.posts[n][0]}">'
                for n in (self.listed if self.listed is not None else self.posts)) + "</html>",
                content_type="application/atom+xml; charset=UTF-8")
        body = self.posts[int(url.rpartition("-")[2])][1]
        return body if isinstance(body, FetchResult) else page(body)


class FeedTest(unittest.TestCase):
    def setUp(self):
        self.start()

    def start(self, **extra):
        self.h = Harness(self, page=[], feed=[FEED], **extra)
        self.b = self.h.deps.fetcher = Blog(self.h)

    def run_(self, hours=1, **kwargs):
        self.b.requests.clear()
        self.h.clock.advance(hours=hours)
        code = run(self.h.deps, **kwargs)
        self.fetched = [int(u.rpartition("-")[2]) for u in self.b.requests if u != LIST]
        self.assertEqual(verify(self.h.deps)[0], [])
        return code

    def changes(self):
        return [(r["page_id"], r["label"], r["cause"]) for r in self.h.rows(
            "SELECT * FROM changes ORDER BY detected_at, page_id, key")]

    def file(self, name):
        return json.loads((self.h.config.export_dir / name).read_bytes())

    def test_first_list_is_the_starting_point(self):
        self.b.posts = {n: (1, post(ROLLOUT)) for n in range(1, 6)}
        self.assertEqual(self.run_(), 0)
        self.assertEqual(self.fetched, [1, 2, 3])                 # at most 3 in a run
        self.assertEqual(self.h.sleeper.slept, [feeds.PAUSE_S] * 3)
        self.run_()
        self.assertEqual(self.fetched, [4, 5])
        self.run_()
        self.assertEqual((self.fetched, self.b.requests), ([], [LIST]))   # nothing new: one request
        self.assertEqual((self.changes(), self.h.events()), ([], []))
        items = self.file("deadlines.json")["items"]
        self.assertEqual([(i["source_url"], i["effective_date"], i["label"], i["after"])
                          for i in items],
                         [(post_url(n), "2027-01-11", "An update", ROLLOUT) for n in range(1, 6)])
        self.assertEqual([p["page_id"] for p in self.file("deadlines.json")["pages"]], ["blog"])

    def test_new_post_announces_its_coming_dates(self):
        self.b.posts = {1: (1, post(ROLLOUT))}
        self.run_()
        self.b.posts[2] = (1, post("It began on December 1, 2026.", LATER, "No date here."))
        self.run_()
        self.assertEqual(self.changes(), [("blog.2", "VALUE_ADDED", "page_edit")])
        (row,) = self.h.rows("SELECT payload FROM outbox")
        data = json.loads(row["payload"])["data"]
        self.assertEqual((data["source_url"], data["before"], data["value_label"]),
                         (post_url(2), None, "An update"))
        self.assertEqual(data["after"]["timeline"][0]["from"], "2027-01-25")
        self.assertEqual(self.file("changes.json")["changes"][0]["source_url"], post_url(2))
        # An announcement without its own first snapshot does not verify.
        self.h.db.batch([("UPDATE posts SET announce = 0", ())])
        self.assertIn("before snapshot is missing", verify(self.h.deps)[0][0])

    def test_edited_post_is_a_change(self):
        self.b.posts = {1: (1, post(ROLLOUT)), 2: (1, post(ROLLOUT))}
        self.run_()
        self.h.sleeper.slept.clear()
        self.b.posts[1] = (2, post(LATER))
        self.run_()
        self.assertEqual(self.fetched, [1, 1])                    # read twice before it counts
        self.assertEqual(self.h.sleeper.slept, [feeds.PAUSE_S, feeds.CONFIRM_DELAY_S])
        self.assertEqual(self.changes(), [("blog.1", "SCHEDULE_CHANGED", "page_edit")])
        (row,) = self.h.rows("SELECT before_json, after_json FROM changes")
        self.assertEqual([json.loads(row[side])["timeline"][0]["from"]
                          for side in ("before_json", "after_json")],
                         ["2027-01-11", "2027-01-25"])
        # Everything a post states can go in one edit: not a broken page.
        self.b.posts[1] = (3, post("Cancelled."))
        self.assertEqual(self.run_(), 0)
        self.assertEqual({label for _, label, _ in self.changes()[1:]},
                         {"VALUE_ADDED", "VALUE_REMOVED"})

    def test_new_rule_version_reads_the_listed_posts_again(self):
        self.b.posts = {n: (1, post(ROLLOUT)) for n in range(1, 5)}
        self.run_()
        self.run_()
        with mock.patch.object(demo_blog, "EXTRACTOR_VERSION", "blog-2"):
            self.run_()
            self.assertEqual(self.fetched, [1, 2, 3])
            self.run_()
            self.assertEqual(self.fetched, [4])
            self.run_()
            self.assertEqual((self.fetched, self.changes()), ([], []))

    def test_post_that_leaves_the_list(self):
        self.b.posts = {1: (1, post(ROLLOUT)), 2: (1, post("No date."))}
        self.run_()
        self.b.posts[3] = (1, post("Nothing."))
        self.b.listed = [3]
        self.run_()
        self.assertEqual(self.changes(), [])                      # nothing was removed
        self.assertEqual([p.id for p in posts.active(self.h.db, self.h.config)],
                         ["blog.1", "blog.3"])
        self.run_(hours=22)
        self.assertEqual(self.fetched, [])
        self.run_(hours=2)                                        # a coming date: once a day
        self.assertEqual(self.fetched, [1])
        self.b.posts[1] = (1, post(LATER))                        # edited off the list
        self.run_(hours=24)
        self.assertEqual(self.changes(), [("blog.1", "SCHEDULE_CHANGED", "page_edit")])
        # The date arrives; from then on the post is left alone.
        self.h.clock.set("2027-01-25T06:00:00+00:00")
        self.run_()
        self.assertEqual(self.changes()[1:], [("blog.1", "VALUE_CHANGED", "schedule")])
        self.run_(hours=48)
        self.assertEqual(self.fetched, [])
        self.assertEqual([p.id for p in posts.active(self.h.db, self.h.config)], ["blog.3"])
        self.assertEqual([i["status"] for i in self.file("deadlines.json")["items"]
                          if i["effective_date"] == "2027-01-25"], ["in_effect"])
        self.run_(hours=24 * 120)
        self.assertEqual(self.file("deadlines.json")["items"], [])
        self.assertEqual(len(self.file("changes.json")["changes"]), 2)

    def test_date_passes_while_the_box_is_off(self):
        self.b.posts = {1: (1, post(ROLLOUT)), 2: (1, post("Nothing."))}
        self.run_()
        self.b.listed = [2]
        self.run_()
        self.h.clock.set("2027-02-20T06:00:00+00:00")
        self.run_()
        self.assertEqual(self.changes(), [("blog.1", "VALUE_CHANGED", "schedule")])

    def test_watch_run_only_evaluates_dates(self):
        self.b.posts = {1: (1, post(ROLLOUT))}
        self.run_()
        self.h.clock.set("2027-01-10T23:30:00+00:00")
        self.run_(watch_only=True)
        self.assertEqual((self.b.requests, self.changes()),
                         ([], [("blog.1", "VALUE_CHANGED", "schedule")]))

    def test_unreadable_list(self):
        self.b.posts = {1: (1, post(ROLLOUT))}
        self.run_()
        self.b.posts[1] = (2, post(LATER))
        self.b.answer = page("busy", status=503)
        for code in (0, 0, 1):
            self.assertEqual(self.run_(), code)
            self.assertEqual(self.fetched, [])                    # the host is left alone
        self.assertEqual(self.h.events(), ["source.degraded"])
        self.assertEqual([(p["page_id"], p["status"]) for p in self.file("deadlines.json")["pages"]],
                         [("blog", "DEGRADED")])
        self.b.answer = page("<html>a new design" + " " * 500 + "</html>")
        self.assertEqual(self.run_(), 1)
        self.assertEqual(self.h.state("blog")["status"], "BROKEN")
        self.h.clock.set("2027-01-11T06:00:00+00:00")             # its posts' dates still apply
        self.run_()
        self.assertEqual(self.changes(), [("blog.1", "VALUE_CHANGED", "schedule")])
        self.b.answer = None
        self.assertEqual(self.run_(), 0)
        self.assertEqual(self.h.events()[-1], "value.changed")
        self.assertIn("source.recovered", self.h.events())

    def test_unreadable_post(self):
        self.b.posts = {1: (1, page("gone", status=404)), 2: (1, post(ROLLOUT))}
        self.assertEqual(self.run_(), 1)
        self.assertEqual(self.h.events(), ["source.broken"])
        self.assertEqual([p["page_id"] for p in self.file("deadlines.json")["pages"]],
                         ["blog", "blog.1"])
        self.assertEqual([(p["page_id"], bool(p["last_read_at"]))      # the post never was
                          for p in self.file("status.json")["pages"]],
                         [("blog", True), ("blog.1", False)])
        self.run_()
        self.assertEqual(self.fetched, [])                        # not every hour
        self.run_(hours=6)
        self.assertEqual(self.fetched, [1])
        self.b.listed = [2]                                       # deleted by its author
        self.assertEqual(self.run_(hours=7), 0)
        self.assertEqual(self.fetched, [])
        # A host that refuses one post is not asked for the next.
        self.start()
        self.b.posts = {n: (1, page("slow down", status=429)) for n in (1, 2, 3)}
        self.run_()
        self.assertEqual(self.fetched, [1])

    def test_addresses_are_checked(self):
        feed = config_module.parse(config_data(page=[], feed=[FEED])).feeds[0]
        good = Post("7", post_url(7), "1")
        self.assertEqual(posts.checked(feed, demo_blog, [good]), [good])
        for bad in ([], [good, good], [("7", post_url(7), "1")], [Post("7", post_url(7), "")],
                    [Post("7/x", post_url(7), "1")], [Post("7", post_url(7), 1)],
                    [Post("7", "https://evil.test/p/post-7", "1")],
                    [Post("7", "http://blog.test/p/post-7", "1")],
                    [Post("7", "https://blog.test:8443/p/post-7", "1")],
                    [Post("7", "https://blog.test@evil.test/p/post-7", "1")],
                    [Post("7", "https://blog.test/admin?x=1", "1")],
                    [Post(str(n), post_url(n), "1") for n in range(posts.MAX_LISTED + 1)]):
            with self.assertRaises(ExtractionError, msg=str(bad)[:80]):
                posts.checked(feed, demo_blog, bad)
        # Even when the rule file's own pattern is too loose.
        with mock.patch.object(demo_blog, "POST_URL", ".*"):
            for url in ("https://evil.test/p/post-7", "http://blog.test/p/post-7",
                        "https://blog.test@evil.test/", "https://blog.test/" + "a" * 500):
                with self.assertRaises(ExtractionError, msg=url[:80]):
                    posts.checked(feed, demo_blog, [Post("7", url, "1")])

    def test_list_bodies_are_kept_only_with_news(self):
        self.b.posts = {1: (1, post(ROLLOUT))}
        kept = "SELECT raw_sha256 FROM fetches WHERE page_id = 'blog' ORDER BY fetch_id"
        for _ in range(3):
            self.run_()
        self.b.posts[1] = (2, post(ROLLOUT))
        self.run_()
        self.assertEqual([bool(r["raw_sha256"]) for r in self.h.rows(kept)],
                         [True, False, False, True])

    def test_public_copies(self):
        self.start(archive={"enabled": True})
        a = self.h.deps.fetcher = FakeArchive(self.h)
        a.site = self.b
        self.b.posts = {n: (1, post("Nothing.")) for n in range(1, 4)}
        self.run_()
        self.assertEqual(a.requests, [])                          # nothing to prove
        self.b.posts.update({n: (1, post(ROLLOUT)) for n in range(4, 7)})
        a.get = lambda url, headers, get=a.get: self.b.get(url, headers) \
            if not url.startswith(archive.HOST) or url.endswith("robots.txt") \
            else (a.requests.append((url, {})) or FetchResult(url, 200, {}, b"[]"))
        self.run_()
        self.assertEqual(self.h.rows("SELECT COUNT(*) AS n FROM captures WHERE state = 'WAITING'"),
                         [{"n": 2}])                              # two posts in a run
        self.run_()
        self.assertEqual(self.h.rows("SELECT COUNT(*) AS n FROM captures WHERE state = 'WAITING'"),
                         [{"n": 3}])

    def test_new_post_gets_a_public_copy(self):
        self.start(archive={"enabled": True})
        a = self.h.deps.fetcher = FakeArchive(self.h)
        a.site, a.url = self.b, post_url(2)
        self.b.posts = {1: (1, post("Nothing."))}
        self.run_()
        self.b.posts[2] = (1, post(ROLLOUT))
        a.replies = [post(ROLLOUT)]
        self.run_()
        link = f"https://web.archive.org/web/{a.stamp()}/{post_url(2)}"
        self.assertEqual([c["evidence"]["archive_url"] for c in
                          self.file("changes.json")["changes"]], [link])
        self.assertEqual([i["evidence"]["archive_url"] for i in
                          self.file("deadlines.json")["items"]], [link])

    def test_config(self):
        parse = lambda **extra: config_module.parse(config_data(**extra))   # noqa: E731
        self.assertEqual(parse(feed=[FEED]).feeds[0].id, "blog")
        for bad in ({"page": []}, {"feed": [{**FEED, "id": "demo"}]}, {"feed": [FEED, FEED]},
                    {"feed": [FEED, {**FEED, "id": "blog.x"}]}, {"feed": {"id": "x"}},
                    {"feed": [{**FEED, "url": "http://blog.test/"}]}):
            with self.assertRaises(config_module.ConfigError, msg=str(bad)):
                parse(**bad)


if __name__ == "__main__":
    unittest.main()
