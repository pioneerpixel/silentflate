"""Sources that are not read (SPEC 14): paused, or waiting for a vendor's permission."""

import json
import unittest

from silentflate import config as config_module, notify
from silentflate.pipeline import run, verify

from fakes import Harness, PAGE_URL, config_data, fixture, page
from test_archive import BASE, DEARER, FakeArchive, link
from test_feeds import FEED, LIST, ROLLOUT, Blog, post

HOOK = {"url": "https://hook.test/"}
OTHER = {"id": "other", "vendor": "example", "url": "https://other.test/pricing",
         "extractor": "demo_extractor"}
# In order: a full run, a watch run and one asked for by hand, up to after the date that the
# page states (January 1, Pacific time) and in its watch window.
TIMES = ("2026-12-20T15:00", "2026-12-25T09:17", "2027-01-01T00:30", "2027-01-01T08:15",
         "2027-01-01T12:00", "2027-01-20T09:17")


class PausedTest(unittest.TestCase):
    def start(self, **extra):
        self.extra = {"archive": {"enabled": True}, "webhook": HOOK, **extra}
        self.h = Harness(self, **self.extra)
        self.a = self.h.deps.fetcher = FakeArchive(self.h)

    def set_state(self, state, kind="page"):
        sources = self.extra.get(kind) or config_data()[kind]
        changed = [{**sources[0], "state": state}, *sources[1:]]
        self.h.deps.config = config_module.parse(
            config_data(**{**self.extra, kind: changed}), self.h.dir)

    def stored(self):
        """Every row but those of the runs themselves."""
        names = [r["name"] for r in self.h.rows(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND sql NOT LIKE '%VIRTUAL%'")]
        self.assertIn("changes", names)
        return {n: self.h.rows(f"SELECT * FROM {n}") for n in names if n != "runs"}

    def sent(self):
        return len(self.h.fetcher.requests), len(self.a.requests), len(self.h.poster.posts)

    def file(self, name):
        return json.loads((self.h.config.export_dir / name).read_bytes())

    def assertAsleep(self, times=TIMES, source="demo"):
        """No run of any kind sends, stores or reports anything."""
        rows, sent = self.stored(), self.sent()
        for moment in times:
            self.h.clock.set(moment + ":00+00:00")
            for watch_only in (False, True):
                with self.assertNoLogs("silentflate", "WARNING"):
                    self.assertEqual(run(self.h.deps, watch_only), 0)
                with self.assertLogs("silentflate", "WARNING") as logs:
                    self.assertEqual(run(self.h.deps, watch_only, source), 0)
                self.assertEqual([r.getMessage() for r in logs.records],
                                 [source + " is not active: nothing is fetched"])
                self.assertEqual(self.sent(), sent, moment)
        self.assertEqual(self.stored(), rows)
        self.assertEqual(verify(self.h.deps)[0], [])

    def test_paused_page(self):
        """A baseline, a recorded change whose public copy is still wanted, a stated date."""
        self.start()
        h = self.h
        h.run(page())
        self.a.down = page("", status=503)
        with self.assertLogs("silentflate", "WARNING"):
            h.run(page(DEARER), page(DEARER))
        self.assertEqual({r["state"] for r in h.rows("SELECT state FROM captures")}, {"WAITING"})
        self.a.down = None
        read = h.rows("SELECT MAX(requested_at) AS at FROM fetches WHERE outcome != 'POSSIBLE_AB'")
        before, changes = self.file("deadlines.json"), self.file("changes.json")
        self.assertEqual((len(before["items"]), len(changes["changes"])), (1, 2))
        self.assertEqual(len(h.poster.posts), 2)

        self.set_state("paused")
        self.assertAsleep(TIMES[:3])
        after = self.file("deadlines.json")
        self.assertEqual(after["pages"], [{
            "page_id": "demo", "vendor": "example", "source_url": PAGE_URL, "status": "PAUSED",
            "last_read_at": read[0]["at"]}])
        self.assertEqual({**after, "pages": None}, {**before, "pages": None})
        self.assertEqual(self.file("changes.json"), changes)
        # The day comes that the page stated: the list says so, but nothing is recorded.
        self.assertAsleep(TIMES[3:])
        (item,) = self.file("deadlines.json")["items"]
        self.assertEqual(item, {**before["items"][0], "status": "in_effect"})
        self.assertEqual(self.file("changes.json"), changes)

        # Read again: what the date changed is recorded now, once, with its own date.
        self.set_state("active")
        self.a.replies = [DEARER]
        self.assertEqual(h.run(page(DEARER)), 0)
        self.assertEqual(h.run(page(DEARER)), 0)
        self.assertEqual(h.rows("SELECT label, effective_at FROM changes WHERE cause = 'schedule'"),
                         [{"label": "PRICE_INCREASE", "effective_at": "2027-01-01T08:00:00Z"}])
        self.assertEqual(len(h.poster.posts), 3)
        self.assertEqual(self.file("deadlines.json")["pages"][0]["status"], "OK")
        self.assertEqual({c["evidence"]["archive_url"] for c in self.file("changes.json")["changes"]
                          if c["cause"] == "page_edit"}, {link(self.a.stamp(hours=1))})
        self.assertEqual(verify(h.deps)[0], [])

    def test_messages_wait(self):
        """Neither one from before there was a URL, nor one whose delivery failed."""
        for hook, state in (({"url": ""}, "HELD"), (HOOK, "PENDING")):
            self.start(webhook=hook, archive={"enabled": False})
            h = self.h
            h.run(page())
            h.poster.replies = [(500, b"")] * 2
            h.run(page(DEARER), page(DEARER))
            self.assertEqual(h.rows("SELECT DISTINCT state FROM outbox"), [{"state": state}])
            h.poster.posts.clear()
            self.extra["webhook"] = HOOK
            self.set_state("paused")
            self.assertAsleep(TIMES[:2])
            self.set_state("active")
            h.clock.set("2026-12-21T09:00:00+00:00")
            h.run(page(DEARER))
            self.assertEqual(len(h.poster.posts), 2)

    def test_dead_and_replayed_messages(self):
        """One that was given up does not fail every run, and replay leaves them alone."""
        self.start(archive={"enabled": False})
        h = self.h
        h.run(page())
        h.run(page(DEARER), page(DEARER))
        h.db.batch([("UPDATE outbox SET state = 'DEAD' WHERE rowid = 1", ())])
        rows = h.rows("SELECT * FROM outbox")
        self.set_state("paused")
        self.assertEqual(h.run(), 0)
        self.assertEqual(notify.requeue(h.db, h.clock, since="2026-01-01T00:00:00Z",
                                        stopped=["demo"]), 0)
        self.assertEqual(notify.undelivered(h.db, since="2026-01-01T00:00:00Z",
                                            stopped=["demo"]), 0)
        self.assertEqual(h.rows("SELECT * FROM outbox"), rows)
        self.set_state("active")
        h.clock.set("2026-12-21T09:00:00+00:00")
        self.assertEqual(h.run(page(DEARER)), 1)

    def test_messages_of_a_paused_feed_wait(self):
        self.start(page=[], feed=[FEED, {**FEED, "id": "blog-2"}], webhook={"url": ""})
        now = self.h.clock.now()
        self.h.db.batch([notify.enqueue_statement(f"msg_{n}", "value.changed", {"page_id": name},
                                                  now, False)
                         for n, name in enumerate(("blog", "blog.1", "blog-2", "blog-2.1"))])
        notify.deliver(self.h.db, self.h.clock, self.h.poster, HOOK["url"], b"key",
                       stopped=["blog", "none"])
        self.assertEqual([headers["webhook-id"] for _, headers, _ in self.h.poster.posts],
                         ["msg_2", "msg_3"])

    def test_page_that_could_not_be_read_when_it_was_paused(self):
        redesign = fixture("redesign.html")
        for replies, status in (([page(redesign)] * 2, "BROKEN"),
                                ([page("no", status=403)] * 3, "DEGRADED")):
            self.start()
            h = self.h
            h.run(page())
            with self.assertLogs("silentflate", "WARNING"):
                for _ in range(3 if status == "DEGRADED" else 1):
                    h.run(*(replies[:1] if status == "DEGRADED" else replies))
            self.assertEqual(self.file("deadlines.json")["pages"][0]["status"], status)
            self.set_state("paused")
            self.assertAsleep()
            (state,) = self.file("deadlines.json")["pages"]
            self.assertEqual((state["status"], state["last_read_at"]),
                             ("PAUSED", "2026-12-20T13:00:00Z"))
            self.set_state("active")
            h.run(page())
            self.assertEqual(h.incidents()[-1], "SOURCE_RECOVERED")

    def test_other_pages_go_on(self):
        self.start(page=[config_data()["page"][0], OTHER], archive={"enabled": False})
        h = self.h
        h.fetcher.add(OTHER["url"], *[page()] * 2, *[page(DEARER)] * 3)
        h.run(page())
        self.set_state("paused")
        h.fetcher.requests.clear()
        self.assertEqual(h.run(), 0)
        self.assertEqual(h.run(), 0)
        self.assertEqual({url for url in h.fetcher.urls() if "robots" not in url}, {OTHER["url"]})
        self.assertEqual({r["page_id"] for r in h.rows("SELECT page_id FROM changes")}, {"other"})
        h.clock.set("2027-01-01T09:00:00+00:00")
        h.run()
        self.assertEqual(h.rows("SELECT page_id FROM changes WHERE cause = 'schedule'"),
                         [{"page_id": "other"}])
        self.assertEqual({i["page_id"] for i in self.file("deadlines.json")["items"]},
                         {"demo", "other"})

    def test_paused_feed(self):
        """Neither the list nor a post is read, also not one that is new or whose public copy
        is wanted. The export names the feed, not each of its posts."""
        self.start(page=[], feed=[FEED])
        blog = Blog(self.h)
        blog.site, self.a.site = self.h.fetcher, blog
        blog.posts = {n: (1, post(ROLLOUT)) for n in range(1, 6)}
        self.a.down = page("", status=503)
        with self.assertLogs("silentflate", "WARNING"):
            self.assertEqual(run(self.h.deps), 0)        # reads three of the five posts
        self.a.down = None
        items = self.file("deadlines.json")["items"]
        self.assertEqual(len(items), 3)
        self.assertGreater(self.h.count("captures"), 0)
        blog.requests.clear()
        self.set_state("paused", "feed")
        self.assertAsleep(("2026-12-20T20:00", "2026-12-23T09:17", "2027-01-11T00:15",
                           "2027-01-12T09:17"), "blog")
        self.assertEqual(blog.requests, [])
        after = self.file("deadlines.json")
        self.assertEqual([(p["page_id"], p["status"], p["source_url"]) for p in after["pages"]],
                         [("blog", "PAUSED", LIST)])
        self.assertEqual(after["items"], [{**i, "status": "in_effect"} for i in items])
        post_id = self.h.rows("SELECT page_id FROM posts ORDER BY page_id")[0]["page_id"]
        self.h.db.batch([("UPDATE page_state SET alerted_status = 'DEGRADED' WHERE page_id = ?",
                          (post_id,))])
        self.set_state("paused", "feed")
        run(self.h.deps)
        self.assertEqual([p["page_id"] for p in self.file("deadlines.json")["pages"]],
                         ["blog", post_id])
        self.h.db.batch([("UPDATE page_state SET alerted_status = NULL WHERE page_id = ?",
                          (post_id,))])
        self.set_state("active", "feed")
        self.a.down = page("", status=503)
        with self.assertLogs("silentflate", "WARNING"):
            run(self.h.deps)
        self.assertEqual({r["cause"] for r in self.h.rows("SELECT cause FROM changes")},
                         {"schedule"})

    def test_one_of_two_feeds_is_paused(self):
        """The copies that posts of the paused one still want are not looked for."""
        second = {**FEED, "id": "news", "url": "https://news.test/list"}
        self.start(page=[], feed=[FEED, second])
        blog = Blog(self.h)
        blog.site, self.a.site = self.h.fetcher, blog
        blog.posts = {1: (1, post(ROLLOUT))}
        self.h.fetcher.add(second["url"], *[page("no", status=403)] * 2)
        self.a.down = page("", status=503)
        with self.assertLogs("silentflate", "WARNING"):
            run(self.h.deps)
        self.assertEqual(self.h.rows("SELECT page_id, state FROM captures"),
                         [{"page_id": "blog.1", "state": "WAITING"}])
        self.a.requests.clear()
        blog.requests.clear()
        self.set_state("paused", "feed")
        self.h.clock.advance(days=2)
        with self.assertLogs("silentflate", "WARNING"):      # the other feed is still read
            run(self.h.deps)
        self.assertEqual((self.a.requests, blog.requests), ([], []))
        self.assertEqual(self.h.fetcher.urls().count(second["url"]), 2)

    def test_awaiting_permission(self):
        """Never read, so there is no rule file, nothing stored and nothing published."""
        waiting = {k: v for k, v in OTHER.items() if k != "extractor"}
        self.start(page=[{**waiting, "state": "awaiting permission"}, config_data()["page"][0]])
        h = self.h
        self.assertEqual(h.run(page()), 0)
        self.assertEqual(h.run(page()), 0)
        with self.assertLogs("silentflate", "WARNING") as logs:
            self.assertEqual(h.run(page_id="other"), 0)
        self.assertIn("other is not active: nothing is fetched", logs.output[0])
        self.assertFalse([url for url in h.fetcher.urls() if "other.test" in url])
        self.assertEqual({r["page_id"] for r in h.rows("SELECT page_id FROM pages")}, {"demo"})
        self.assertEqual([p["page_id"] for p in self.file("deadlines.json")["pages"]], ["demo"])
        self.assertEqual(verify(h.deps)[0], [])


if __name__ == "__main__":
    unittest.main()
