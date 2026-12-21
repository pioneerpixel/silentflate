import unittest
import urllib.robotparser
from pathlib import Path

from protego import Protego

from silentflate.model import FetchResult
from silentflate.robots import Robots, explain

from fakes import FakeClock, FakeFetcher, Harness, ROBOTS_URL

URL = "https://example.test/docs/pricing"


TRAP = "User-agent: *\nAllow: /docs\nDisallow: /docs/pricing\n"


def first_match(body, path):
    """The naive reading: the first rule in file order whose prefix matches."""
    for line in body.splitlines():
        name, _, value = line.partition(":")
        if name in ("Allow", "Disallow") and path.startswith(value.strip()):
            return name == "Allow"
    return True


def allowed(body, path="/docs/pricing"):
    return explain(body, "https://example.test" + path)[0]


def text(body, status=200):
    return FetchResult(ROBOTS_URL, status, {}, body.encode())


class RobotsTest(unittest.TestCase):
    def test_longest_match_beats_first_match(self):
        self.assertTrue(first_match(TRAP, "/docs/pricing"))
        self.assertFalse(Protego.parse(TRAP).can_fetch(URL, "silentflate"))
        self.assertEqual(explain(TRAP, URL), (False, "*", "Disallow: /docs/pricing"))

    def test_stdlib_robotparser_on_the_trap(self):
        """Older CPython releases apply the first match; newer ones follow RFC 9309."""
        stdlib = urllib.robotparser.RobotFileParser()
        stdlib.parse(TRAP.splitlines())
        if not stdlib.can_fetch("silentflate", URL):
            self.skipTest("this CPython's urllib.robotparser already does longest match")
        self.assertFalse(Protego.parse(TRAP).can_fetch(URL, "silentflate"))

    def test_allow_wins_ties_and_wildcards(self):
        self.assertTrue(allowed("User-agent: *\nDisallow: /docs/pricing\nAllow: /docs/pricing\n"))
        self.assertFalse(allowed("User-agent: *\nDisallow: /*/pricing\n"))
        self.assertFalse(allowed("User-agent: *\nDisallow: /docs/pricing$\n"))
        self.assertTrue(allowed("User-agent: *\nDisallow: /docs/pricing$\n",
                                "/docs/pricing-old"))

    def test_group_selection(self):
        body = ("User-agent: *\nDisallow: /\n\nUser-agent: SilentFlate\nAllow: /\n")
        self.assertEqual(explain(body, URL)[:2], (True, "silentflate"))
        # A shorter token is a different product and must not be taken for ours.
        other = "User-agent: silent\nDisallow: /\n\nUser-agent: *\nDisallow: /private\n"
        self.assertEqual(explain(other, URL), (True, "*", None))
        self.assertEqual(explain("User-agent: otherbot\nDisallow: /\n", URL), (True, None, None))

    def test_status_and_cache(self):
        block = "User-agent: *\nDisallow: /docs\n"

        def check(*responses):
            h = Harness(self)
            h.fetcher.add(ROBOTS_URL, *responses)
            return h, Robots(h.fetcher, h.db, h.clock)

        h, robots = check(text(block), text(""))
        self.assertFalse(robots.allowed(URL))
        h.clock.advance(hours=23)
        self.assertFalse(robots.allowed(URL))
        self.assertEqual(len(h.fetcher.requests), 1)     # cached
        h.clock.advance(hours=2)
        self.assertTrue(robots.allowed(URL))
        self.assertEqual(len(h.fetcher.requests), 2)

        for status in (401, 403, 404, 410):
            self.assertTrue(check(text("x", status))[1].allowed(URL), status)
        for response in (text("", 500), text("", 503),
                         FetchResult(ROBOTS_URL, error="TimeoutError")):
            self.assertFalse(check(response)[1].allowed(URL))

        # Only the first 500 KiB are parsed.
        big = "#" * (500 * 1024) + "\nUser-agent: *\nDisallow: /\n"
        self.assertTrue(check(text(big))[1].allowed(URL))

        # A good copy stands in while the file is unreachable, for 30 days.
        h, robots = check(text(""), text("", 500), text("", 503), text(block))
        self.assertTrue(robots.allowed(URL))
        h.clock.advance(hours=25)
        self.assertTrue(robots.allowed(URL))
        h.clock.advance(days=30)
        self.assertFalse(robots.allowed(URL))
        self.assertFalse(robots.allowed(URL))        # tried again: the new rules
        self.assertEqual(len(h.fetcher.requests), 4)

        # A failure is not cached: the next call tries again.
        h, robots = check(text("", 503), text(""))
        self.assertFalse(robots.allowed(URL))
        self.assertTrue(robots.allowed(URL))

    def test_429_is_unavailable_not_missing(self):
        # 429 is rate limiting, not "no robots.txt". It used to allow everything.
        def check(*responses):
            h = Harness(self)
            h.fetcher.add(ROBOTS_URL, *responses)
            return h, Robots(h.fetcher, h.db, h.clock)

        h, robots = check(text("", 429), text(""))
        self.assertFalse(robots.allowed(URL))
        self.assertTrue(robots.allowed(URL))          # not cached: the next call tries again
        block = "User-agent: *\nDisallow: /docs\n"
        h, robots = check(text(""), text("", 429), text(block))
        self.assertTrue(robots.allowed(URL))
        h.clock.advance(hours=25)
        self.assertTrue(robots.allowed(URL))          # the good copy stands in
        self.assertEqual(robots.explain(URL)[3], 200)

    def test_redirects_are_followed(self):
        fetcher = FakeFetcher()
        moved = "https://other.test/robots.txt"
        fetcher.add(ROBOTS_URL, FetchResult(ROBOTS_URL, 301, {"location": moved}))
        fetcher.add(moved, text("User-agent: *\nDisallow: /\n"))
        h = Harness(self)
        self.assertFalse(Robots(fetcher, h.db, FakeClock()).allowed(URL))

    def test_protego_is_pinned(self):
        pins = (Path(__file__).resolve().parents[1] / "requirements.txt").read_text()
        self.assertRegex(pins, r"(?m)^protego==\d+\.\d+")


if __name__ == "__main__":
    unittest.main()
