import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from silentflate import config
from silentflate.cli import main

from fakes import config_data

EXAMPLE = Path(__file__).resolve().parents[1] / "silentflate.example.toml"


class ConfigTest(unittest.TestCase):
    def test_example_loads(self):
        loaded = config.load(EXAMPLE)
        self.assertEqual([p.id for p in loaded.pages], ["openai-pricing", "google-pricing"])
        self.assertEqual(loaded.confirm_delay_s, 120)
        self.assertEqual(loaded.webhook_url, "")
        self.assertTrue(loaded.archive_enabled)
        self.assertFalse(loaded.git.enabled)
        self.assertEqual(len(loaded.watch_windows), 1)
        self.assertEqual(loaded.data_dir, EXAMPLE.parent / "data")

    def assertBad(self, **change):
        with self.assertRaises(config.ConfigError):
            config.parse(config_data(**change))

    def test_validation(self):
        page = config_data()["page"][0]
        self.assertBad(page=[])
        self.assertBad(page=[page, page])
        self.assertBad(page=[{**page, "url": "http://example.test/"}])
        self.assertBad(page=[{**page, "id": "Bad Id"}])
        self.assertBad(page=[{**page, "extractor": "../evil"}])
        self.assertBad(confirm_delay_s=-1)
        self.assertBad(webhook={"url": "ftp://x"})
        self.assertBad(archive={"enabled": "yes"})
        self.assertBad(export={"git": {"enabled": True}})
        self.assertBad(export={"git": {"target_dir": "../outside"}})
        self.assertBad(export={"git": {"branch": "--force"}})
        self.assertBad(watch_window=[{"start": "2027-01-02T00:00:00Z",
                                      "end": "2027-01-01T00:00:00Z"}])
        self.assertBad(colour="blue")

    def test_secrets_are_rejected(self):
        self.assertBad(webhook={"secret": "x"})
        self.assertBad(webhook={"url": "", "secret_file": "whsec_abcdefgh"})
        self.assertBad(archive={"enabled": True, "access_key": "x"})

    def test_bad_config_exits_2(self):
        with tempfile.TemporaryDirectory() as folder:
            bad = Path(folder) / "silentflate.toml"
            bad.write_text("not = [toml", encoding="utf-8")
            for path in (bad, Path(folder) / "missing.toml"):
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(main(["--config", str(path), "status"]), 2)
                self.assertIn("config error", err.getvalue())


if __name__ == "__main__":
    unittest.main()
