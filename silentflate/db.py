"""SQLite adapter with D1-style batch writes (SPEC section 9.2)."""

import re
import sqlite3
from pathlib import Path

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
# The version schema.sql describes. Raise it with each schema change and add the step:
# MIGRATIONS[n] holds the statements that take a version n-1 database to version n.
SCHEMA_VERSION = 1
MIGRATIONS = {}
_META = "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT"
MAX_PARAMS = 100
MAX_SQL_BYTES = 100_000
# Transaction control belongs to batch(); it may not appear in statement text.
_WORDS = ("BEG" "IN", "COM" "MIT", "ROLL" "BACK", "SAVE" "POINT")
_FORBIDDEN = re.compile(r"\b(" + "|".join(_WORDS) + r")\b", re.IGNORECASE)


class SchemaError(Exception):
    """The database is newer than this code."""


class Database:
    def __init__(self, path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # The default isolation level opens a transaction before the first write.
        self.conn = sqlite3.connect(str(path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self._migrate()

    def schema_version(self):
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        return int(row[0]) if row else None

    def _migrate(self):
        """Bring an older database up to SCHEMA_VERSION, one step per transaction, then
        run schema.sql, which only adds what is missing. A database made before versions
        were recorded has the version 1 schema."""
        tables = {row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        if tables - {"meta"}:
            self.conn.execute(_META)
            # Read without a lock first: an up-to-date database (every open but the first
            # after an upgrade) takes no write lock. _step reads it again under the lock.
            while (self.schema_version() or 1) != SCHEMA_VERSION and self._step():
                pass
        self.conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        if self.schema_version() is None:
            self._set_version(1 if tables - {"meta"} else SCHEMA_VERSION)
            self.conn.commit()

    def _step(self):
        """Run the next migration step, if any; True when one ran. The version is read
        inside a write transaction (IMMEDIATE takes the write lock at once), so another
        process that opens the same old database at the same moment waits, then sees the
        step done instead of running it a second time."""
        self.conn.execute("BEG" "IN IMMEDIATE")
        try:
            version = self.schema_version() or 1
            if version > SCHEMA_VERSION:
                raise SchemaError(f"database schema version {version} is newer than this "
                                  f"silentflate (version {SCHEMA_VERSION})")
            if version == SCHEMA_VERSION:
                self.conn.rollback()
                return False
            for sql in MIGRATIONS[version + 1]:
                self.conn.execute(sql)
            self._set_version(version + 1)
            self.conn.commit()
            return True
        except BaseException:
            self.conn.rollback()
            raise

    def _set_version(self, number):
        self.conn.execute("INSERT OR REPLACE INTO meta (key, value) "
                          "VALUES ('schema_version', ?)", (str(number),))

    @staticmethod
    def _check(sql, params):
        if len(params) > MAX_PARAMS:
            raise ValueError("more than 100 bound parameters")
        if len(sql.encode("utf-8")) >= MAX_SQL_BYTES:
            raise ValueError("statement too large")
        if _FORBIDDEN.search(sql):
            raise ValueError("transaction control in SQL text")

    def query(self, sql, params=()):
        self._check(sql, params)
        if not sql.lstrip().upper().startswith(("SELECT", "WITH")):
            raise ValueError("query() is read-only; use batch()")
        return [dict(row) for row in self.conn.execute(sql, tuple(params))]

    def batch(self, statements):
        """Run all statements in one transaction; all or nothing."""
        for sql, params in statements:
            self._check(sql, params)
        try:
            for sql, params in statements:
                self.conn.execute(sql, tuple(params))
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise

    def close(self):
        self.conn.close()
