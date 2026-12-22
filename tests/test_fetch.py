import email.message
import gzip
import io
import unittest
import urllib.error

from silentflate.fetch import (
    MAX_BODY, USER_AGENT, NoRedirect, UrllibFetcher, decode_body, follow,
)
from silentflate.model import FetchResult

from fakes import FakeFetcher

URL = "https://example.test/a"


def headers(**fields):
    message = email.message.Message()
    for name, value in fields.items():
        message[name.replace("_", "-")] = value
    return message


class Response(io.BytesIO):
    def __init__(self, body=b"", code=200, **fields):
        super().__init__(body)
        self.code, self.headers = code, headers(**fields)


class Trickle(Response):
    """Sends one byte per read, each a second after the last."""

    def __init__(self, body):
        super().__init__(body)
        self.seconds = 0

    def read1(self, size=-1):
        self.seconds += 1
        return super().read1(1)


class Opener:
    def __init__(self, reply):
        self.reply = reply

    def open(self, request, timeout):
        self.request, self.timeout = request, timeout
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply


def get(reply, request_headers=None):
    opener = Opener(reply)
    return UrllibFetcher(opener).get(URL, request_headers or {}), opener


class FetchTest(unittest.TestCase):
    def test_identity_gzip_and_timeout(self):
        body = gzip.compress(b"<p>hi</p>")
        result, opener = get(Response(body, Content_Encoding="gzip", Content_Type="text/html"),
                             {"Accept": "text/html", "If-None-Match": 'W/"abc"'})
        self.assertEqual((result.status, result.body), (200, b"<p>hi</p>"))
        self.assertEqual(result.headers["content-type"], "text/html")
        self.assertEqual(opener.timeout, 30)
        sent = dict(opener.request.header_items())
        self.assertEqual(sent["User-agent"], USER_AGENT)
        self.assertRegex(USER_AGENT, r"^silentflate/\d\S* "
                                     r"\(\+https://github\.com/pioneerpixel/silentflate\)$")
        self.assertEqual(sent["Accept-encoding"], "gzip")
        self.assertEqual(sent["If-none-match"], 'W/"abc"')   # echoed byte for byte

    def test_status_errors_are_results(self):
        for code in (304, 403, 429, 500):
            error = urllib.error.HTTPError(URL, code, "x", headers(Retry_After="5"),
                                           io.BytesIO(b"body"))
            result, _ = get(error)
            self.assertEqual(result.status, code)
            self.assertIsNone(result.error)
            self.assertEqual(result.headers["retry-after"], "5")

    def test_failures(self):
        for reply in (TimeoutError(), urllib.error.URLError("tls"),
                      Response(b"x" * (MAX_BODY + 1)),
                      Response(gzip.compress(b"x" * (MAX_BODY + 1)), Content_Encoding="gzip"),
                      Response(b"not gzip", Content_Encoding="gzip")):
            result, _ = get(reply)
            self.assertIsNotNone(result.error)
            self.assertIsNone(result.status)
        self.assertIsNotNone(UrllibFetcher(Opener(None)).get("http://example.test/", {}).error)

    def test_trickling_body_is_given_up(self):
        """The socket timeout starts again with every byte, so a server that sends one now
        and then could use up the whole run, and the pages after it were not read."""
        for size, given_up in ((50, False), (3600, True)):
            reply = Trickle(b"x" * size)
            result = UrllibFetcher(Opener(reply), timer=lambda r=reply: r.seconds).get(URL, {})
            self.assertEqual(result.error is not None, given_up)
            self.assertLess(reply.seconds, 63)
        self.assertEqual(result.error, "TimeoutError: body not complete after 60 s")
        self.assertIsNone(result.status)

    def test_urllib_does_not_follow_redirects_itself(self):
        self.assertIsNone(NoRedirect().redirect_request(None, None, 302, "", {}, URL))

    def test_redirects(self):
        def moved(to, code=302):
            return FetchResult(URL, code, {"location": to})

        fetcher = FakeFetcher()
        fetcher.add(URL, moved("/b"))
        fetcher.add("https://example.test/b", moved("https://other.test/c", 301))
        fetcher.add("https://other.test/c", FetchResult(URL, 200, {}, b"done"))
        checked = []
        result = follow(fetcher, URL, {}, allowed=lambda u: checked.append(u) or True)
        self.assertEqual((result.status, result.body), (200, b"done"))
        self.assertEqual((result.url, result.final_url), (URL, "https://other.test/c"))
        self.assertEqual(checked, ["https://example.test/b", "https://other.test/c"])

        fetcher.add(URL, moved("/blocked"))
        self.assertEqual(follow(fetcher, URL, {}, allowed=lambda u: False).error, "robots")
        self.assertNotIn("https://example.test/blocked", fetcher.urls())

        fetcher.add(URL, moved("http://example.test/plain"))
        self.assertIn("non-HTTPS", follow(fetcher, URL, {}).error)

        fetcher = FakeFetcher()
        fetcher.add(URL, *[moved(URL)] * 10)
        self.assertEqual(follow(fetcher, URL, {}).error, "too many redirects")
        self.assertEqual(len(fetcher.requests), 6)   # the request and 5 redirects

    def test_validators_stay_with_their_url(self):
        # A validator from the page's last 200 must not be sent to a redirect target,
        # which may answer 304 for a body it never served.
        fetcher = FakeFetcher()
        fetcher.add(URL, FetchResult(URL, 301, {"location": "https://example.test/moved"}))
        fetcher.add("https://example.test/moved", FetchResult(URL, 200, {}, b"new"))
        headers = {"Accept": "text/html", "If-None-Match": '"e1"',
                   "If-Modified-Since": "Sun, 20 Dec 2026 12:00:00 GMT"}
        self.assertEqual(follow(fetcher, URL, headers).body, b"new")
        (first_url, first), (second_url, second) = fetcher.requests
        self.assertEqual(first, headers)
        self.assertEqual((second_url, second), ("https://example.test/moved",
                                               {"Accept": "text/html"}))

    def test_charsets(self):
        self.assertEqual(decode_body(b"caf\xe9", "text/html; charset=latin-1"), "caf\u00e9")
        self.assertEqual(decode_body("caf\u00e9".encode(), "text/html"), "caf\u00e9")
        self.assertEqual(decode_body(b"a\xffb", "text/html; charset=nonsense"), "a\ufffdb")


if __name__ == "__main__":
    unittest.main()
