import json
import unittest
from urllib.parse import parse_qs

from silentflate import archive
from silentflate.model import FetchResult

from fakes import Harness, PAGE_URL, fixture, page

DEARER = fixture("pricing.html").replace("$3.00", "$3.50").replace("$10.00", "$11.00")
STATUS = archive.STATUS_URL + "spn2-abc"
ACCEPTED = (200, b'{"url": "x", "job_id": "spn2-abc"}')


def status(state, **extra):
    return FetchResult(STATUS, 200, {}, json.dumps({"status": state, **extra}).encode())


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self, archive={"enabled": True})

    def change(self, *replies):
        self.h.run(page())
        self.h.poster.replies = list(replies)
        return self.h.run(page(DEARER), page(DEARER))

    def saves(self):
        return [p for p in self.h.poster.posts if p[0] == archive.SAVE_URL]

    def test_one_request_per_page_and_success(self):
        h = self.h
        h.fetcher.add(STATUS, status("pending"), status("success", timestamp="20261220140000",
                                                       original_url="https://evil.test/"))
        self.assertEqual(self.change(ACCEPTED), 0)
        self.assertEqual(h.count("changes"), 2)
        self.assertEqual(len(self.saves()), 1)
        _, headers, body = self.saves()[0]
        self.assertEqual(parse_qs(body.decode()), {
            "url": [PAGE_URL], "skip_first_archive": ["1"], "if_not_archived_within": ["10m"]})
        self.assertNotIn("Authorization", headers)
        self.assertIn(10, h.sleeper.slept)
        expected = f"https://web.archive.org/web/20261220140000/{PAGE_URL}"
        self.assertEqual({r["archive_url"] for r in h.rows("SELECT archive_url FROM changes")},
                         {expected})
        exported = json.loads((h.config.export_dir / "changes.json").read_bytes())
        self.assertEqual(exported["changes"][0]["evidence"]["archive_url"], expected)

        h.run(page(DEARER))                                  # unchanged: no request
        self.assertEqual(len(self.saves()), 1)

    def test_optional_keys(self):
        self.h.deps.env = {**self.h.deps.env, "SILENTFLATE_IA_ACCESS": "a",
                           "SILENTFLATE_IA_SECRET": "b"}
        self.h.fetcher.add(STATUS, status("error"))
        self.change(ACCEPTED)
        self.assertEqual(self.saves()[0][1]["Authorization"], "LOW a:b")

    def test_failures_are_recorded_and_never_block(self):
        for reply in ((429, b""), (401, b""), (200, b"<html>"),
                      (200, b'{"job_id": "../../x"}'), OSError("down")):
            self.h = Harness(self, archive={"enabled": True})
            with self.assertLogs("silentflate", "WARNING"):
                self.assertEqual(self.change(reply), 0)
            rows = self.h.rows("SELECT state, error FROM archive_requests")
            self.assertEqual({r["state"] for r in rows}, {"FAILED"})
            self.assertTrue(all(r["error"] for r in rows))

    def test_polling_is_bounded(self):
        h = self.h
        h.fetcher.add(STATUS, *[status("pending")] * 20)
        self.change(ACCEPTED)
        self.assertEqual(h.fetcher.urls().count(STATUS), 3)
        h.run(page(DEARER))
        h.run(page(DEARER))
        h.run(page(DEARER))
        self.assertEqual(h.fetcher.urls().count(STATUS), 9)   # three runs, then give up
        self.assertEqual({r["state"] for r in h.rows("SELECT state FROM archive_requests")},
                         {"GAVE_UP"})

    def test_schedule_changes_are_not_archived(self):
        h = self.h
        h.run(page())
        h.run(page(), hours=24 * 20)
        self.assertEqual(h.rows("SELECT cause FROM changes"), [{"cause": "schedule"}])
        self.assertEqual(self.saves(), [])


if __name__ == "__main__":
    unittest.main()
