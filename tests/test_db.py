import re
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from silentflate import db as db_module
from silentflate.db import SCHEMA_PATH, SCHEMA_VERSION, Database, SchemaError

from fakes import Harness, fixture, page

FORBIDDEN = re.compile(r"\b(BEGIN|COMMIT|ROLLBACK|SAVEPOINT)\b", re.IGNORECASE)
ROOT = Path(__file__).resolve().parents[1]
RUN = "INSERT INTO runs (run_id, kind, started_at) VALUES (?, ?, ?)"


class DbTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)
        self.db = self.h.db

    def test_schema(self):
        tables = {r["name"]: r["sql"] for r in self.db.query(
            "SELECT name, sql FROM sqlite_master WHERE type = 'table'")}
        for name in ("meta", "runs", "pages", "page_state", "fetches", "snapshots",
                     "snapshot_values", "changes", "incidents", "outbox", "archive_requests",
                     "robots_cache"):
            self.assertIn("STRICT", tables[name], name)
        self.assertIn("fts5", tables["changes_fts"])
        self.assertEqual(self.db.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(self.db.conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def reopen(self):
        other = Database(self.h.dir / "data" / "silentflate.db")
        self.addCleanup(other.close)
        return other

    def columns(self, table):
        return [r[1] for r in self.db.conn.execute(f"PRAGMA table_info({table})")]

    def test_schema_version_and_migrations(self):
        # The schema had no migration path (CREATE TABLE IF NOT EXISTS only).
        self.assertEqual(self.db.schema_version(), SCHEMA_VERSION)
        self.db.batch([(RUN, (1, "full", "x"))])
        # A database from before versions were recorded is version 1.
        self.db.batch([("DELETE FROM meta", ())])
        self.assertEqual(self.reopen().schema_version(), 1)
        # Steps run in order, each with its version.
        steps = {2: ["CREATE TABLE extra (x INTEGER) STRICT"],
                 3: ["ALTER TABLE extra ADD COLUMN y INTEGER"]}
        with mock.patch.object(db_module, "SCHEMA_VERSION", 3), \
                mock.patch.object(db_module, "MIGRATIONS", steps):
            self.assertEqual(self.reopen().schema_version(), 3)
        self.assertEqual(self.columns("extra"), ["x", "y"])
        self.assertEqual(self.h.count("runs"), 1)                 # data kept
        # A failing step changes nothing.
        broken = {4: ["CREATE TABLE extra2 (x INTEGER) STRICT", "INSERT INTO nowhere VALUES (1)"]}
        with mock.patch.object(db_module, "SCHEMA_VERSION", 4), \
                mock.patch.object(db_module, "MIGRATIONS", broken):
            with self.assertRaises(sqlite3.OperationalError):
                self.reopen()
        self.assertEqual(self.db.schema_version(), 3)
        self.assertNotIn("extra2", {r["name"] for r in self.db.query(
            "SELECT name FROM sqlite_master WHERE type = 'table'")})
        # A database newer than the code is refused.
        with self.assertRaisesRegex(SchemaError, "version 3 is newer"):
            self.reopen()

    def test_concurrent_migration(self):
        # The version was read outside the step's transaction.
        # B reads version 1 and pauses; A runs the whole step meanwhile; B goes on. B used
        # to run the step again and crash ("duplicate column"); now it re-reads the version
        # under the write lock and finds the step done.
        path = self.h.dir / "data" / "silentflate.db"
        paused, resume = self.h.dir / "paused", self.h.dir / "resume"
        script = (
            "import sys, time\n"
            "from pathlib import Path\n"
            "from silentflate import db\n"
            "path, name, paused, resume = sys.argv[1], sys.argv[2], Path(sys.argv[3]), "
            "Path(sys.argv[4])\n"
            "db.SCHEMA_VERSION = 2\n"
            "db.MIGRATIONS = {2: ['ALTER TABLE runs ADD COLUMN note TEXT']}\n"
            "if name == 'B':\n"
            "    read = db.Database.schema_version\n"
            "    def first_read(self):\n"
            "        db.Database.schema_version = read\n"
            "        version = read(self)\n"
            "        paused.write_text('x')\n"
            "        for _ in range(600):\n"
            "            if resume.exists():\n"
            "                break\n"
            "            time.sleep(0.05)\n"
            "        return version\n"
            "    db.Database.schema_version = first_read\n"
            "print(db.Database(path).schema_version())\n")

        def start(name):
            return subprocess.Popen(
                [sys.executable, "-c", script, str(path), name, str(paused), str(resume)],
                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        second = start("B")
        for _ in range(600):
            if paused.exists() or second.poll() is not None:
                break
            time.sleep(0.05)
        if not paused.exists():                  # B ended early: show why
            self.fail(second.communicate()[1])
        first_out, first_err = start("A").communicate(timeout=60)
        resume.write_text("x")
        second_out, second_err = second.communicate(timeout=60)
        self.assertEqual([first_out.strip(), second_out.strip()], ["2", "2"],
                         [first_err[-500:], second_err[-500:]])
        self.assertEqual(self.columns("runs").count("note"), 1)

    def test_batch_is_atomic(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.batch([(RUN, (1, "full", "x")), (RUN, (1, "full", "x"))])
        self.assertEqual(self.h.count("runs"), 0)
        self.db.batch([(RUN, (1, "full", "x")), (RUN, (2, "watch", "x"))])
        self.assertEqual(self.h.count("runs"), 2)

    def test_limits(self):
        with self.assertRaises(ValueError):
            self.db.query("SELECT 1", tuple(range(101)))
        for word in ("BEGIN", "commit", "SAVEPOINT a", "ROLLBACK"):
            with self.assertRaises(ValueError):
                self.db.batch([(word, ())])
        with self.assertRaises(ValueError):
            self.db.query("DELETE FROM runs")

    def test_pipeline_sql_is_d1_safe(self):
        seen = []
        original = self.db._check

        def record(sql, params):
            seen.append((sql, len(params)))
            original(sql, params)

        self.db._check = record
        self.h.run(page())
        self.h.run(page(fixture("pricing.html").replace("$3.00", "$4.00")),
                   page(fixture("pricing.html").replace("$3.00", "$4.00")))
        self.assertEqual(self.h.count("changes"), 1)
        seen.append((SCHEMA_PATH.read_text(encoding="utf-8"), 0))
        for sql, params in seen:
            self.assertIsNone(FORBIDDEN.search(sql), sql)
            self.assertLessEqual(params, 100)


if __name__ == "__main__":
    unittest.main()
