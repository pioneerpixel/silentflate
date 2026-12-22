import contextlib
import io
import tempfile
import tomllib
import unittest
from pathlib import Path

from silentflate import config
from silentflate.cli import main
from silentflate.clock import iso

from fakes import config_data

EXAMPLE = Path(__file__).resolve().parents[1] / "silentflate.example.toml"
SPEC = EXAMPLE.with_name("SPEC.md")


class ConfigTest(unittest.TestCase):
    def test_example_loads(self):
        loaded = config.load(EXAMPLE)
        self.assertEqual([(p.id, p.state) for p in loaded.pages], [
            ("openai-pricing", "paused"), ("google-pricing", "active"),
            ("anthropic-pricing", "awaiting permission"), ("xai-pricing", "awaiting permission"),
            ("xai-release-notes", "awaiting permission")])
        self.assertEqual(loaded.confirm_delay_s, 120)
        self.assertEqual(loaded.webhook_url, "")
        self.assertTrue(loaded.archive_enabled)
        self.assertFalse(loaded.git.enabled)
        # From the evening before, not from midnight: a postponement published after the last
        # hourly read of December 31 would come too late.
        self.assertEqual([[iso(moment) for moment in window] for window in loaded.watch_windows],
                         [["2026-12-31T20:00:00Z", "2027-01-01T09:00:00Z"]])
        self.assertEqual(loaded.data_dir, EXAMPLE.parent / "data")

    def test_sample_in_the_spec(self):
        """SPEC 14 shows a sample to copy: it must not start a source that the example keeps
        paused, and both have the same watch window."""
        text = SPEC.read_text(encoding="utf-8").split("## 14. Configuration")[1]
        sample = config.parse(tomllib.loads(text.split("```toml\n")[1].split("```")[0]))
        example = config.load(EXAMPLE)
        known = {source.id: source for source in example.pages + example.feeds}
        for source in sample.pages + sample.feeds:
            self.assertEqual(source, known[source.id])
        self.assertEqual({s.state for s in sample.pages + sample.feeds}, {"active", "paused"})
        self.assertEqual(sample.watch_windows, example.watch_windows)

    def assertBad(self, **change):
        with self.assertRaises(config.ConfigError):
            config.parse(config_data(**change))

    def test_validation(self):
        page = config_data()["page"][0]
        self.assertBad(page=[])
        self.assertBad(page=[page, page])
        self.assertBad(page=[page, {**page, "id": "demo.notes"}])
        self.assertBad(feed=[{**page, "id": "ms.blog"}])
        self.assertBad(page=[{**page, "url": "http://example.test/"}])
        self.assertBad(page=[{**page, "id": "Bad Id"}])
        self.assertBad(page=[{**page, "extractor": "../evil"}])
        self.assertBad(page=[{**page, "state": "Paused"}])
        self.assertBad(page=[{**page, "state": True}])
        self.assertBad(page=[{**page, "extractor": "../evil", "state": "awaiting permission"}])
        unwritten = {k: v for k, v in page.items() if k != "extractor"}
        self.assertBad(page=[unwritten])          # only a source that was never read needs none
        self.assertBad(page=[{**unwritten, "state": "paused"}])
        self.assertEqual(config.parse(config_data(
            page=[{**unwritten, "state": "awaiting permission"}])).pages[0].extractor, "")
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
