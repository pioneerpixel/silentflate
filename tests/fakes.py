"""Fakes for every adapter (SPEC section 16). No network anywhere."""

import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from silentflate import config as config_module
from silentflate.db import Database
from silentflate.model import FetchResult
from silentflate.pipeline import Deps, run
from silentflate.rawstore import FileRawStore

FIXTURES = Path(__file__).with_name("fixtures")
PAGE_URL = "https://example.test/pricing"
ROBOTS_URL = "https://example.test/robots.txt"
SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def page(body=None, status=200, content_type="text/html; charset=utf-8", **headers):
    """A scripted HTML response; underscores in header names become hyphens."""
    body = fixture("pricing.html") if body is None else body
    received = {"content-type": content_type} if content_type else {}
    received.update({k.replace("_", "-"): v for k, v in headers.items()})
    data = body.encode("utf-8") if isinstance(body, str) else body
    return FetchResult(PAGE_URL, status, received, data)


def fake_zone(name):
    """Fixed offsets, so tests do not depend on an installed tz database."""
    offsets = {None: 0, "UTC": 0, "America/Los_Angeles": -8, "Asia/Tokyo": 9}
    return timezone(timedelta(hours=offsets[name]))


class FakeClock:
    def __init__(self, start="2026-12-20T12:00:00+00:00"):
        self.moment = datetime.fromisoformat(start)

    def now(self):
        return self.moment

    def advance(self, **delta):
        self.moment += timedelta(**delta)

    def set(self, text):
        self.moment = datetime.fromisoformat(text)


class FakeSleeper:
    def __init__(self):
        self.slept = []

    def sleep(self, seconds):
        self.slept.append(seconds)


class FakeFetcher:
    """Each URL has a queue of responses; unlisted robots.txt files are 404."""

    def __init__(self):
        self.queues = {}
        self.requests = []

    def add(self, url, *responses):
        self.queues.setdefault(url, []).extend(responses)

    def urls(self):
        return [url for url, _ in self.requests]

    def get(self, url, headers):
        self.requests.append((url, dict(headers)))
        queue = self.queues.get(url)
        if queue:
            item = queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        if url.endswith("/robots.txt"):
            return FetchResult(url, 404)
        return FetchResult(url, error="TimeoutError: no scripted response")


class FakePoster:
    def __init__(self):
        self.posts = []
        self.replies = []

    def post(self, url, headers, body):
        self.posts.append((url, dict(headers), body))
        reply = self.replies.pop(0) if self.replies else (200, b"{}")
        if isinstance(reply, BaseException):
            raise reply
        return reply


class FakePublisher:
    def __init__(self):
        self.published = []
        self.failures = []

    def publish(self, files):
        if self.failures:
            raise self.failures.pop(0)
        self.published.append(dict(files))


def config_data(**extra):
    data = {
        "confirm_delay_s": 120,
        "page": [{"id": "demo", "vendor": "example", "url": PAGE_URL,
                  "extractor": "demo_extractor"}],
        "archive": {"enabled": False},
    }
    data.update(extra)
    return data


class Harness:
    def __init__(self, test, **extra):
        self.dir = Path(tempfile.mkdtemp(prefix="silentflate-test-"))
        self.config = config_module.parse(config_data(**extra), self.dir)
        self.db = Database(self.dir / "data" / "silentflate.db")
        self.clock = FakeClock()
        self.fetcher = FakeFetcher()
        self.sleeper = FakeSleeper()
        self.poster = FakePoster()
        self.publisher = FakePublisher()
        self.deps = Deps(
            self.config, self.db, FileRawStore(self.dir / "data" / "raw"), self.fetcher,
            self.clock, self.sleeper, self.poster, self.publisher, resolve=fake_zone,
            env={"SILENTFLATE_WEBHOOK_SECRET": SECRET})
        test.addCleanup(self.close)

    def close(self):
        self.db.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def run(self, *responses, hours=1, **kwargs):
        """Advance the clock, script the page responses and run the pipeline."""
        self.clock.advance(hours=hours)
        self.fetcher.add(PAGE_URL, *responses)
        return run(self.deps, **kwargs)

    def rows(self, sql, params=()):
        return self.db.query(sql, params)

    def count(self, table):
        return self.rows(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"]

    def state(self, page_id="demo"):
        return self.rows("SELECT * FROM page_state WHERE page_id = ?", (page_id,))[0]

    def incidents(self):
        return [r["kind"] for r in self.rows("SELECT kind FROM incidents ORDER BY rowid")]

    def events(self):
        return [r["event_type"] for r in self.rows("SELECT event_type FROM outbox ORDER BY rowid")]
