"""The rule files of the two blogs, on small synthetic pages, and on saved ones when present."""

import json
import os
import unittest
from html import escape
from pathlib import Path

from extractors import exchange_blog, workspace_updates
from extractors.blog import is_ahead, segment, undated_slug
from silentflate.extract import run_extraction
from silentflate.helpers import text_blocks
from silentflate.model import Segment
from silentflate.pipeline import verify

from fakes import Harness, page

POSTED = "2026-12-14"


def workspace_post(rollout, date="December 14, 2026", heading="Rollout pace"):
    return (f"<style>.blog-post-full__date{{}}</style><p class='blog-post-full__date'>\n{date}\n</p>"
            "<h1 class='blog-post-full__title'>\nFilter faster\n</h1>"
            "<div class='blog-post-full__body'><h3>Getting started</h3><ul><li>Rapid Release "
            "domains: not here, on January 2, 2027</li></ul>"
            f"<h3>{heading}</h3><p></p><ul>{rollout}</ul><p></p><h3>Availability</h3>"
            "<ul><li>All customers from January 3, 2027</li></ul></div><p>January 4, 2027</p>")


def exchange_page(*messages, links=""):
    state = {f"BlogTopicMessage:{m['uid']}": {"__typename": "BlogTopicMessage", **m}
             for m in messages}
    data = {"props": {"pageProps": {"apolloState": {"ROOT_QUERY": {"__typename": "Query"},
                                                    **state}}}}
    return (f'{links}<script id="__NEXT_DATA__" type="application/json">'
            f"{json.dumps(data)}</script>")


def exchange_post(body, posted="2026-12-14T09:00:00.063-08:00", edited=None):
    return exchange_page({"uid": "7", "subject": "Retention  changes", "postTime": posted,
                          "lastPublishTime": edited or posted, "body": body}, {"uid": "8", "subject": "Another post"})


def values(module, body):
    return {key: value.timeline for key, value in run_extraction(module, body)[0].items()}


class TextTest(unittest.TestCase):
    def test_blocks(self):
        self.assertEqual(text_blocks(
            "<h2>A &amp; B</h2><p>one <b>two</b><br>three</p><ul><li>x<ul><li>y</li></ul>z</ul>"
            "<script>no()</script><p>on <del>May 1 </del><s>May 2</s>"
            "<span style='color:red;text-decoration: line-through'>May 3</span>May 4</p>tail"),
            [("h2", "A & B"), ("p", "one two"), ("p", "three"), ("li", "x"), ("li", "y"),
             ("li", "z"), ("p", "on May 4"), (None, "tail")])
        self.assertEqual(text_blocks("<p>a</p><div class='x y'><p>b</p></div><p>c</p>", "div.y"),
                         [("p", "b")])

    def test_bounds(self):
        for text, start, end in (
            ("Available on January 8, 2027.", "2027-01-08", None),
            ("Works until March 31, 2027.", None, "2027-03-31"),
            ("Move before March 1, 2027.", None, "2027-02-28"),
            ("Move before January 1, 2027.", None, "2026-12-31"),
            ("From January 4, 2027 through January 9, 2027.", "2027-01-04", "2027-01-09"),
            ("Began on December 11, 2026 and ends January 9, 2027.", None, "2027-01-09"),
            ("Released on December 14, 2026.", None, None),
            ("Around February 30, 2027.", None, None),
        ):
            self.assertEqual(segment(text, POSTED), Segment(text, start, end), text)

    def test_what_is_still_to_come(self):
        for text, expected in (
            ("toward the end of January 2027", True), ("In April 2025, we introduced", False),
            ("December 2026 Security Updates", False), ("by the end of December 2026", True),
            ("until December 2026", True), ("Second half of 2027", True), ("in 2027", True),
            ("in 2026", False), ("later, in Q4 2026", True), ("Exchange Server 2019", False),
            ("January 4-8, 2027", True), ("on 8 January 2027", True),
            ("on December 7, 2026", False), ("Januray 8, 2027", True), ("no date", False),
        ):
            self.assertEqual(is_ahead(text, POSTED), expected, text)

    def test_key_without_dates(self):
        keys = {undated_slug(f"Available on {day} for all") for day in (
            "January 8, 2027", "December 30, 2026", "Jan. 8, 2027")}
        self.assertEqual(keys, {"available-on-for-all"})
        self.assertEqual(undated_slug("January 2027"), "date")


class WorkspaceTest(unittest.TestCase):
    def test_tracks(self):
        found = values(workspace_updates, workspace_post(
            "<li><a href='x'>Rapid Release domains:</a> Gradual rollout started on "
            "December 14, 2026&nbsp;</li><li><a href='x'>Scheduled Release domains:</a> Gradual "
            "rollout starting on January 11, 2027</li><li>On Android in early 2027</li>"
            "<li>Nothing dated</li>"))
        self.assertEqual(found, {
            "rollout/rapid-release/pace":
                (Segment("Gradual rollout started on December 14, 2026"),),
            "rollout/scheduled-release/pace":
                (Segment("Gradual rollout starting on January 11, 2027", "2027-01-11"),),
            "rollout/notes/on-android-in": (Segment("On Android in early 2027"),)})

    def test_joined_tracks_are_two_values(self):
        for joined in ("Rapid Release and Scheduled Release domains", "Rapid and Scheduled "
                       "Release domains"):
            found = values(workspace_updates, workspace_post(f"<li>{joined}: Available now</li>"))
            self.assertEqual(found, {
                f"rollout/{track}-release/pace": (Segment("Available now"),)
                for track in ("rapid", "scheduled")})
        found = values(workspace_updates, workspace_post(
            "<li>Rapid Release and Scheduled Release domains:</li><ul><li>Gemini app: Available "
            "now</li><li>Other apps: starting on January 5, 2027</li></ul>"))
        self.assertEqual(sorted(found), [
            f"rollout/{track}-release/{part}" for track in ("rapid", "scheduled")
            for part in ("gemini-app", "other-apps")])
        self.assertEqual(workspace_updates.tiers(sorted(found)[0]), {"service": "rapid-release"})
        self.assertEqual(workspace_updates.tiers("rollout/notes/x"), {})

    def test_no_rollout_is_fine_but_no_post_is_not(self):
        self.assertEqual(values(workspace_updates, workspace_post("", heading="Resources")), {})
        for body in ("<html></html>", workspace_post("").replace("full__body", "text"),
                     workspace_post("", date="14/12/2026")):
            with self.assertRaises(Exception):
                run_extraction(workspace_updates, body)

    def test_feed(self):
        entry = ("<entry><id>tag:blogger.com,1999:blog-1.post-{0}</id><updated>u{0}</updated>"
                 "<category term='{1}'/><link rel='alternate' href='https://x/{0}'/>"
                 "<link rel='self' href='https://y'/></entry>")
        feed = ("<?xml version='1.0' encoding='UTF-8'?><feed xmlns='http://www.w3.org/2005/Atom'>"
                + entry.format(1, "Other") + entry.format(2, "Weekly Recap") + "</feed>")
        self.assertEqual([(p.id, p.url, p.revision) for p in workspace_updates.posts(feed)],
                         [("1", "https://x/1", "u1")])
        for bad in (feed.replace("<feed", "<!DOCTYPE x [<!ENTITY a 'b'>]><feed"),
                    feed.replace("post-1", "page"), "<html><p>"):
            with self.assertRaises(Exception):
                workspace_updates.posts(bad)


class ExchangeTest(unittest.TestCase):
    def test_replaced_date(self):
        found = values(exchange_blog, exchange_post(
            "<P>Retention will be available on <DEL><STRONG>December 30, 2026</STRONG>&nbsp;</DEL>"
            "<STRONG>January 8, 2027</STRONG>. It is free. In April 2025, we said so.</P>"))
        self.assertEqual(found, {"dates/retention-will-be-available-on": (Segment(
            "Retention will be available on January 8, 2027.", "2027-01-08"),)})
        before = values(exchange_blog, exchange_post(
            "<P>Retention will be available on <STRONG>December 30, 2026</STRONG>.</P>"))
        self.assertEqual(before.keys(), found.keys())    # so the move is one change

    def test_list_of_updates_is_not_an_announcement(self):
        body = ("<LI>December 16, 2026: Added a FAQ</LI><P>Updated December 17, 2026.</P>"
                "<LI>January 8, 2027: the rollout begins</LI><P>December 17, 2026 is the day.</P>")
        self.assertEqual(
            [t[0].from_ for t in values(exchange_blog, exchange_post(
                body, edited="2026-12-18T01:00:00.000-08:00")).values()],
            ["2027-01-08", "2026-12-17"])

    def test_same_words_twice(self):
        found = values(exchange_blog, exchange_post(
            "<LI>Ends March 1, 2027</LI><LI>Ends April 1, 2027</LI>"))
        self.assertEqual(list(found), ["dates/ends", "dates/ends-2"])

    def test_unknown_structure_raises(self):
        for body in ("<html></html>", exchange_page({"uid": "8", "subject": "x"}),
                     exchange_post("x", posted="yesterday")):
            with self.assertRaises(Exception):
                run_extraction(exchange_blog, body)

    def test_list(self):
        board = {"board": {"__ref": "Blog:board:Exchange"}}
        links = '<a href="/blog/exchange/some-post/7"></a>'
        body = exchange_page({"uid": "7", "revisionNum": "3", **board},
                             {"uid": "9", "revisionNum": "1"}, links=links)
        (found,) = exchange_blog.posts(body)
        self.assertEqual((found.id, found.url, found.revision), (
            "7", "https://techcommunity.microsoft.com/blog/exchange/some-post/7", "3"))
        self.assertRegex(found.url, exchange_blog.POST_URL)
        with self.assertRaises(KeyError):                # a post without its address
            exchange_blog.posts(body.replace(links, ""))

    def test_page_text_stays_data(self):
        text = "<img src=x onerror=1> starts January 9, 2027"
        (key, (found,)), = values(exchange_blog, exchange_post(f"<p>{escape(text)}</p>")).items()
        self.assertEqual(found.value, text)
        self.assertRegex(key, r"^dates/[a-z0-9._-]+$")


@unittest.skipUnless(os.environ.get("SILENTFLATE_BLOG_FIXTURES"), "no saved blog pages")
class SavedPagesTest(unittest.TestCase):
    """SILENTFLATE_BLOG_FIXTURES names a folder with pages saved in December 2026 (not
    committed, SPEC section 16)."""

    def read(self, name):
        return (Path(os.environ["SILENTFLATE_BLOG_FIXTURES"]) / name).read_text(encoding="utf-8")

    def test_lists(self):
        for module, name, count in ((workspace_updates, "ws_feed.xml", 23),
                                    (exchange_blog, "ex_cat.html", 10)):
            found = module.posts(self.read(name))
            self.assertEqual(len(found), count)
            for post in found:
                self.assertRegex(post.url, f"^{module.POST_URL}$")

    def test_dates(self):
        for module, name, dates in (
            (workspace_updates, "ws_filter.html", {("2027-01-11", None)}),
            (workspace_updates, "ws_helium.html", set()),
            (exchange_blog, "ex_new.html", {(None, "2027-03-31")}),
            (exchange_blog, "ex_trace.html", {("2027-01-08", None)}),
            (exchange_blog, "ex_post.html", set()), (exchange_blog, "ex_direct.html", set()),
        ):
            segments = [s for t in values(module, self.read(name)).values() for s in t]
            self.assertEqual({(s.from_, s.until) for s in segments if s.from_ or s.until}, dates,
                             name)

    def test_real_date_move(self):
        """Microsoft moved this date from December 30 to January 8 and struck out the old one.
        The page as it was before is rebuilt by undoing that edit."""
        now = self.read("ex_trace.html")
        moved = r"<DEL><STRONG>December 30, 2026</STRONG>&nbsp;</DEL><STRONG>January 8, 2027</STRONG>"
        # The page's JSON holds the text twice, with its markup as \\u003c escapes.
        edited, undone = (json.dumps(text)[1:-1].replace("<", r"\u003c").replace(">", r"\u003e")
                          .replace("&", r"\u0026")
                          for text in (moved, "<STRONG>December 30, 2026</STRONG>"))
        self.assertGreater(now.count(edited), 0)
        url = "https://techcommunity.microsoft.com/blog/exchange/a-post/4581133"
        h = Harness(self, page=[{"id": "post", "vendor": "microsoft", "url": url,
                                 "extractor": "extractors.exchange_blog"}])
        for body in (now.replace(edited, undone), now, now):
            h.fetcher.add(url, page(body))
        h.run()
        h.run()
        (row,) = h.rows("SELECT label, before_json, after_json FROM changes")
        self.assertEqual((row["label"], *(json.loads(row[s])["timeline"][0]["from"] for s in (
            "before_json", "after_json"))), ("SCHEDULE_CHANGED", "2026-12-30", "2027-01-08"))
        self.assertEqual(verify(h.deps)[0], [])


if __name__ == "__main__":
    unittest.main()
