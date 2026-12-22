-- silentflate schema (SPEC section 9.2). Idempotent; D1-compatible.
-- This file is always the newest schema. db.py records its version in `meta` and brings
-- older databases up to it with migrations before this file runs.

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS runs (
  run_id      INTEGER PRIMARY KEY,
  kind        TEXT NOT NULL CHECK (kind IN ('full', 'watch', 'replay')),
  started_at  TEXT NOT NULL,
  finished_at TEXT,
  exit_code   INTEGER
) STRICT;

CREATE TABLE IF NOT EXISTS pages (
  page_id   TEXT PRIMARY KEY,
  vendor    TEXT NOT NULL,
  url       TEXT NOT NULL,
  extractor TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS page_state (
  page_id              TEXT PRIMARY KEY REFERENCES pages (page_id),
  status               TEXT NOT NULL DEFAULT 'OK'
                       CHECK (status IN ('OK', 'DEGRADED', 'BROKEN', 'BLOCKED')),
  baseline_snapshot_id TEXT REFERENCES snapshots (snapshot_id),
  consecutive_degraded INTEGER NOT NULL DEFAULT 0,
  alerted_status       TEXT,
  retry_after          TEXT,
  etag                 TEXT,
  last_modified        TEXT,
  last_raw_sha256      TEXT,
  last_evaluated_at    TEXT
) STRICT;

CREATE TABLE IF NOT EXISTS fetches (
  fetch_id      INTEGER PRIMARY KEY,
  run_id        INTEGER NOT NULL REFERENCES runs (run_id),
  page_id       TEXT NOT NULL REFERENCES pages (page_id),
  attempt       INTEGER NOT NULL CHECK (attempt IN (1, 2)),
  requested_at  TEXT NOT NULL,
  status_code   INTEGER,
  final_url     TEXT,
  etag          TEXT,
  last_modified TEXT,
  headers_json  TEXT NOT NULL,
  raw_sha256    TEXT,
  bytes         INTEGER NOT NULL,
  root_hash     TEXT,
  outcome       TEXT NOT NULL
) STRICT;

CREATE INDEX IF NOT EXISTS fetches_by_page ON fetches (page_id, fetch_id);

CREATE TABLE IF NOT EXISTS snapshots (
  snapshot_id       TEXT PRIMARY KEY,
  page_id           TEXT NOT NULL REFERENCES pages (page_id),
  fetch_id          INTEGER NOT NULL REFERENCES fetches (fetch_id),
  raw_sha256        TEXT NOT NULL,
  extractor_version TEXT NOT NULL,
  root_hash         TEXT NOT NULL,
  value_count       INTEGER NOT NULL,
  created_at        TEXT NOT NULL,
  reason            TEXT NOT NULL CHECK (reason IN ('baseline', 'change', 'rebaseline'))
) STRICT;

CREATE TABLE IF NOT EXISTS snapshot_values (
  snapshot_id TEXT NOT NULL REFERENCES snapshots (snapshot_id),
  key         TEXT NOT NULL,
  kind        TEXT NOT NULL,
  label       TEXT NOT NULL,
  canonical   TEXT NOT NULL,
  leaf_hash   TEXT NOT NULL,
  masked      INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (snapshot_id, key)
) STRICT;

CREATE TABLE IF NOT EXISTS changes (
  change_id           TEXT PRIMARY KEY,
  page_id             TEXT NOT NULL REFERENCES pages (page_id),
  vendor              TEXT NOT NULL,
  key                 TEXT NOT NULL,
  label               TEXT NOT NULL,
  cause               TEXT NOT NULL CHECK (cause IN ('page_edit', 'schedule')),
  detected_at         TEXT NOT NULL,
  effective_at        TEXT NOT NULL,
  before_json         TEXT,
  after_json          TEXT,
  before_segment_json TEXT,
  after_segment_json  TEXT,
  before_snapshot_id  TEXT REFERENCES snapshots (snapshot_id),
  after_snapshot_id   TEXT REFERENCES snapshots (snapshot_id),
  before_raw_sha256   TEXT,
  after_raw_sha256    TEXT,
  archive_url         TEXT
) STRICT;

CREATE VIRTUAL TABLE IF NOT EXISTS changes_fts USING fts5 (
  change_id UNINDEXED, vendor, page_id, key, value_label, change_label, before_text, after_text
);

CREATE TABLE IF NOT EXISTS incidents (
  incident_id TEXT PRIMARY KEY,
  page_id     TEXT NOT NULL REFERENCES pages (page_id),
  kind        TEXT NOT NULL,
  at          TEXT NOT NULL,
  detail_json TEXT NOT NULL,
  fetch_id    INTEGER REFERENCES fetches (fetch_id)
) STRICT;

CREATE TABLE IF NOT EXISTS outbox (
  msg_id          TEXT PRIMARY KEY,
  event_type      TEXT NOT NULL,
  payload         TEXT NOT NULL,
  created_at      TEXT NOT NULL,
  queued_at       TEXT NOT NULL,
  attempts        INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT NOT NULL,
  last_status     TEXT,
  state           TEXT NOT NULL CHECK (state IN ('HELD', 'PENDING', 'DELIVERED', 'DEAD'))
) STRICT;

-- One public capture per snapshot (SPEC section 12.2). Databases made before this table
-- keep an archive_requests table that nothing reads or writes any more.
CREATE TABLE IF NOT EXISTS captures (
  snapshot_id     TEXT PRIMARY KEY REFERENCES snapshots (snapshot_id),
  page_id         TEXT NOT NULL REFERENCES pages (page_id),
  state           TEXT NOT NULL CHECK (state IN ('WAITING', 'LINKED', 'COVERED', 'GAVE_UP')),
  attempts        INTEGER NOT NULL,
  saves           INTEGER NOT NULL,
  next_attempt_at TEXT,
  checked_at      TEXT NOT NULL,
  error           TEXT,
  rejected_json   TEXT NOT NULL,
  archive_url     TEXT,
  captured_at     TEXT,
  content_type    TEXT,
  raw_sha256      TEXT,
  differs_json    TEXT
) STRICT;

-- The posts a feed has listed (SPEC section 7.5). Each is a page of its own.
CREATE TABLE IF NOT EXISTS posts (
  page_id       TEXT PRIMARY KEY REFERENCES pages (page_id),
  feed_id       TEXT NOT NULL REFERENCES pages (page_id),
  revision      TEXT NOT NULL,      -- as the list states it now
  read_revision TEXT,               -- the revision last read
  listed        INTEGER NOT NULL,   -- on the list when it was last read
  announce      INTEGER NOT NULL,   -- new since the feed's first list: its dates are changes
  first_seen    TEXT NOT NULL,
  last_date     TEXT                -- the latest boundary date the post states
) STRICT;

CREATE INDEX IF NOT EXISTS posts_by_feed ON posts (feed_id, listed);

CREATE TABLE IF NOT EXISTS robots_cache (
  host       TEXT PRIMARY KEY,
  fetched_at TEXT NOT NULL,
  status     INTEGER NOT NULL,
  body       TEXT NOT NULL
) STRICT;
