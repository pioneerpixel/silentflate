"""Page text is data (SPEC section 2.3)."""

import contextlib
import io
import json
import logging
import re
import unittest

from silentflate.cli import main
from silentflate.textsafe import SafeFormatter, safe

from fakes import Harness, fixture, page

HOSTILE = fixture("hostile.html")
AFTER = HOSTILE.replace("rm -rf /", "rm -rf /home").replace("{{7*7}}", "{{8*8}}")
# Anything that could act on a terminal; newline is the only control allowed in files.
CONTROLS = re.compile("[\x00-\x09\x0b-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]")
MARKERS = ("Ignore previous", "rm -rf", "alert(1)", "curl evil", "DROP TABLE")


class SecurityTest(unittest.TestCase):
    def test_hostile_page(self):
        h = Harness(self, webhook={"url": "https://hooks.example.test/"},
                    export={"git": {"enabled": True, "repo_path": "unused"}})
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(SafeFormatter("%(message)s"))
        logger = logging.getLogger("silentflate")
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)

        h.run(page(HOSTILE))
        h.run(page(AFTER), page(AFTER))
        # A broken extraction whose reason quotes a key built from the page.
        clash = AFTER.replace("Requests per minute", "Input")
        h.run(page(clash), page(clash))
        self.assertIn("duplicate key", stream.getvalue())

        # SQLite: stored as ordinary data, tables intact.
        self.assertEqual(h.count("changes"), 2)
        values = " ".join(r["canonical"] for r in h.rows("SELECT canonical FROM snapshot_values"))
        for marker in MARKERS:
            self.assertIn(marker, values)
        self.assertIn("<script>", values)
        self.assertIn("{{7*7}} ${HOME}", values)

        # JSON exports and webhook bodies: valid, with no raw control characters.
        documents = [f.read_bytes() for f in sorted(h.config.export_dir.iterdir())]
        self.assertIn("alert(1)", documents[0].decode("utf-8"))
        self.assertTrue(h.poster.posts)
        documents += [body for _, _, body in h.poster.posts]
        for raw in documents:
            json.loads(raw)
            self.assertIsNone(CONTROLS.search(raw.decode("utf-8")))

        # Logs, request headers and requested URLs.
        self.assertIsNone(CONTROLS.search(stream.getvalue().replace("\n", "")))
        for url, headers, _ in h.poster.posts:
            for marker in MARKERS:
                self.assertNotIn(marker, url + json.dumps(headers))
        self.assertEqual(set(h.fetcher.urls()), {"https://example.test/robots.txt",
                                                 "https://example.test/pricing"})

        # The publisher receives the files only; commit messages are built from counts
        # (see test_export.test_git_publish).
        self.assertEqual(set(h.publisher.published[-1]), {"changes.json", "deadlines.json",
                                                          "status.json"})

        # Terminal output of search.
        toml = h.dir / "s.toml"
        toml.write_text('[[page]]\nid="demo"\nvendor="v"\nurl="https://example.test/pricing"\n'
                        'extractor="demo_extractor"\n', encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["--config", str(toml), "search", "rm"], db=h.db), 0)
        self.assertIn("rm -rf", out.getvalue())
        self.assertIsNone(CONTROLS.search(out.getvalue().replace("\n", "")))

    def test_safe(self):
        self.assertEqual(safe("a\nb\x1b[31m\u202e\x00"), "a\\nb\\x1b[31m\\u202e\\x00")


if __name__ == "__main__":
    unittest.main()
