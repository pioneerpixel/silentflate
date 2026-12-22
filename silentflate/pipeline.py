"""Per-page run, guards, confirmation, commit and verification (SPEC section 11)."""

import json
import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import time, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from statistics import median

from . import archive, notify, posts
from .canon import canonical_json, value_from_canonical
from .clock import UTC, iso, parse_iso
from .config import ACTIVE
from .diff import crossings, diff_values, label_change, schedule_label, section
from .export import PublishError, run_export
from .extract import ExtractionError, load_rules, run_extraction
from .fetch import decode_body, follow, is_html
from .merkle import leaf_hash, tree_of
from .model import (
    Change, Incident, Snapshot, boundary_dates, boundary_instant, change_id, short_hash, zone,
)
from .rawstore import RawStoreError
from .records import (
    OK_OUTCOMES, READ_OUTCOMES, carried_values, change_record, change_statements,
    dropped_carries, incident_record, incident_statement, last_read_at, load_segment,
    load_value, page_edits, same_value, walk_edits,
)
from .robots import Robots
from .textsafe import dumps, safe

log = logging.getLogger("silentflate.pipeline")

DEGRADED_ALERT_AFTER = 3
MEDIAN_OVER = 5
SHRUNK_BELOW = 0.5
MASS_REMOVAL_ABOVE = 0.5
WATCH_UNTIL = time(9, 0)
MAX_RETRY_AFTER = timedelta(hours=24)
MAX_REASON = 300               # characters of an exception message kept in an incident
COPIES_OF_POSTS = 2            # posts whose public copy is looked for in one run
STUCK_AFTER = timedelta(hours=1)   # a lock holder older than this needs attention


@dataclass
class Deps:
    config: object
    db: object
    rawstore: object
    fetcher: object
    clock: object
    sleeper: object
    poster: object
    publisher: object = None
    load_rules: object = load_rules
    resolve: object = zone          # IANA name -> tzinfo
    env: object = field(default_factory=lambda: os.environ)


# -- run lock ----------------------------------------------------------------

@contextmanager
def run_lock(path):
    """Yields False when another process holds the lock."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        try:
            import fcntl
        except ImportError:
            import msvcrt

            def acquire():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

            def release():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            def acquire():
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release():
                fcntl.flock(handle, fcntl.LOCK_UN)
        try:
            acquire()
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            release()


# -- database reads ----------------------------------------------------------

def load_snapshot(db, snapshot_id):
    row = db.query("SELECT * FROM snapshots WHERE snapshot_id = ?", (snapshot_id,))
    if not row:
        return None
    row = row[0]
    values, masked = {}, set()
    for item in db.query(
            "SELECT key, canonical, label, masked FROM snapshot_values "
            "WHERE snapshot_id = ? ORDER BY key", (snapshot_id,)):
        values[item["key"]] = value_from_canonical(item["key"], item["canonical"], item["label"])
        if item["masked"]:
            masked.add(item["key"])
    return Snapshot(snapshot_id, row["page_id"], row["fetch_id"], row["raw_sha256"],
                    row["extractor_version"], row["root_hash"], values, frozenset(masked))


def page_state(db, page_id):
    rows = db.query("SELECT * FROM page_state WHERE page_id = ?", (page_id,))
    return rows[0] if rows else None


def _next_id(db, table, column):
    return db.query(f"SELECT COALESCE(MAX({column}), 0) + 1 AS n FROM {table}")[0]["n"]


def start_run(deps, kind):
    run_id = _next_id(deps.db, "runs", "run_id")
    deps.db.batch([("INSERT INTO runs (run_id, kind, started_at) VALUES (?, ?, ?)",
                    (run_id, kind, iso(deps.clock.now())))])
    return run_id


def finish_run(deps, run_id, code):
    deps.db.batch([("UPDATE runs SET finished_at = ?, exit_code = ? WHERE run_id = ?",
                    (iso(deps.clock.now()), code, run_id))])


def register_page(db, page):
    db.batch([
        ("INSERT INTO pages (page_id, vendor, url, extractor) VALUES (?, ?, ?, ?) "
         "ON CONFLICT (page_id) DO UPDATE SET vendor = excluded.vendor, url = excluded.url, "
         "extractor = excluded.extractor", (page.id, page.vendor, page.url, page.extractor)),
        ("INSERT OR IGNORE INTO page_state (page_id) VALUES (?)", (page.id,)),
    ])


# -- watch windows -----------------------------------------------------------

def in_watch_window(deps, page_id, now):
    """Manual windows, or 00:00-09:00 UTC on a segment boundary date of the page."""
    if any(start <= now < end for start, end in deps.config.watch_windows):
        return True
    now = now.astimezone(UTC)
    if now.time() >= WATCH_UNTIL:
        return False
    state = page_state(deps.db, page_id)
    baseline = state and load_snapshot(deps.db, state["baseline_snapshot_id"])
    if not baseline:
        return False
    today = now.date().isoformat()
    # An early tidy hides its boundary from the page, not from the schedule (SPEC 10.3).
    carried = carried_values(deps.db, page_id, baseline.values, deps.resolve)
    return any(today in boundary_dates(v)
               for k, v in [*baseline.values.items(), *((k, c.value) for k, c in carried.items())]
               if k not in baseline.masked)


# -- one page ----------------------------------------------------------------

@dataclass
class Attempt:
    number: int
    fetch_id: int
    at: object                 # datetime of the request
    result: object
    kind: str = ""             # ok, not_modified, broken, degraded, blocked
    reason: str = ""
    raw_sha256: str | None = None
    values: dict = field(default_factory=dict)
    masked: frozenset = frozenset()
    root: str | None = None
    outcome: str = ""
    guard_tripped: str = ""    # the mass-removal reason, when SPEC 6.2 step 3 let it pass


class PageRun:
    """Collects everything one page run writes; `commit` stores it in one batch."""

    accept = "text/html"
    readable = staticmethod(is_html)
    guarded = True             # the mass-removal guard (SPEC 11.3)
    keeps_every_body = True

    def __init__(self, deps, run_id, page):
        self.deps, self.run_id, self.page = deps, run_id, page
        register_page(deps.db, page)
        self.state = page_state(deps.db, page.id)
        self.baseline = load_snapshot(deps.db, self.state["baseline_snapshot_id"])
        self.attempts = []
        self.statements = []   # written after the fetch rows
        self.eval_time = None
        self.rules = None
        self.latest = None     # the values of the last snapshot this run made
        self.rederived_from = None   # the old extractor version, after a successful _rederive
        self.rederive_error = None   # why _rederive failed, for the fallback's incident
        self.robots = Robots(deps.fetcher, deps.db, deps.clock)

    # -- messages --

    def _message(self, msg_id, event, data):
        self.statements.append(notify.enqueue_statement(
            msg_id, event, data, self.deps.clock.now(), bool(self.deps.config.webhook_url)))

    def _incident(self, kind, detail, alert=None, fetch_id=None):
        at = iso(self.deps.clock.now())
        if fetch_id is None:
            fetch_id = self.attempts[-1].fetch_id if self.attempts else None
        incident = Incident(short_hash(self.page.id, kind, at, str(fetch_id)), self.page.id,
                            self.page.vendor, kind, at, detail, fetch_id)
        self.statements.append(incident_statement(incident))
        if alert:
            data = {**incident_record(incident), "source_url": self.page.url}
            self._message("msg_" + incident.incident_id, alert, data)

    def _change(self, change):
        self.statements += change_statements(change)
        data = change_record(change, key_tiers(self.deps, self.page, change.key), self.page.url)
        if change.cause == "schedule":
            # It fires from the baseline, whether or not the page can still be read. The
            # receiver must be able to tell (SPEC 12.1).
            data.update(page_status=self.state["status"], last_read_at=self._last_read_at())
        self._message("msg_" + change.change_id, "value.changed", data)

    def _last_read_at(self):
        read = [iso(a.at) for a in self.attempts if a.outcome in READ_OUTCOMES]
        return max(read) if read else last_read_at(self.deps.db, self.page.id)

    # -- page status (SPEC 11.4) --

    def healthy(self):
        if self.state["alerted_status"] in ("BROKEN", "DEGRADED", "BLOCKED"):
            self._incident("SOURCE_RECOVERED", {"was": self.state["alerted_status"]},
                           "source.recovered")
        self.state.update(status="OK", alerted_status=None, consecutive_degraded=0,
                          retry_after=None)

    def degraded(self, attempt):
        attempt.outcome = "DEGRADED"
        self.state["status"] = "DEGRADED"
        self.state["consecutive_degraded"] += 1
        self.state["retry_after"] = _retry_after(attempt.result, self.deps.clock.now())
        log.warning("%s degraded: %s", safe(self.page.id), safe(attempt.reason))
        if self.state["consecutive_degraded"] >= DEGRADED_ALERT_AFTER \
                and self.state["alerted_status"] != "DEGRADED":
            self._incident("SOURCE_DEGRADED", {"reason": attempt.reason}, "source.degraded")
            self.state["alerted_status"] = "DEGRADED"

    def broken(self, reason):
        log.error("%s extractor broken: %s", safe(self.page.id), safe(reason))
        self.state.update(status="BROKEN", consecutive_degraded=0, retry_after=None)
        if self.state["alerted_status"] != "BROKEN":
            self._incident("EXTRACTOR_BROKEN", {"reason": reason}, "source.broken")
            self.state["alerted_status"] = "BROKEN"

    def blocked(self, url):
        log.warning("%s is disallowed by robots.txt", safe(self.page.id))
        self.state.update(status="BLOCKED", consecutive_degraded=0)
        if self.state["alerted_status"] != "BLOCKED":
            self._incident("BLOCKED_BY_ROBOTS", {"url": url}, "source.blocked")
            self.state["alerted_status"] = "BLOCKED"

    # -- fetching --

    def _attempt(self, number, headers):
        deps = self.deps
        fetch_id = _next_id(deps.db, "fetches", "fetch_id") + len(self.attempts)
        at = deps.clock.now()
        result = follow(deps.fetcher, self.page.url, {"Accept": self.accept, **headers},
                        allowed=self.robots.allowed)
        attempt = Attempt(number, fetch_id, at, result)
        if result.body and self.keeps_every_body:
            attempt.raw_sha256 = deps.rawstore.put(result.body)
        self.attempts.append(attempt)
        self._classify(attempt, conditional=len(headers) > 0)
        return attempt

    def _classify(self, attempt, conditional):
        result = attempt.result
        status = result.status
        if result.error == "robots":
            attempt.kind = "blocked"
        elif result.error:
            attempt.kind, attempt.reason = "degraded", result.error
        elif status in (403, 429) or status >= 500:
            attempt.kind, attempt.reason = "degraded", f"HTTP {status}"
        elif status == 304:
            if conditional and attempt.number == 2:   # same as the first response
                first = self.attempts[0]
                attempt.kind = "not_modified"
                attempt.raw_sha256, attempt.root = first.raw_sha256, first.root
            elif conditional:
                attempt.kind = "not_modified"
                attempt.raw_sha256 = self.state["last_raw_sha256"]
                attempt.root = self.baseline.root_hash if self.baseline else None
            else:
                attempt.kind, attempt.reason = "degraded", "unexpected HTTP 304"
        elif not self.readable(result.headers.get("content-type")):
            attempt.kind, attempt.reason = "degraded", "not an HTML response"
        else:
            try:
                self._extract(attempt)
                attempt.kind = "ok"
            except ExtractionError as exc:
                attempt.kind = "degraded" if self._shrunk(result.body) else "broken"
                attempt.reason = str(exc)

    def _extract(self, attempt):
        result = attempt.result
        body = decode_body(result.body, result.headers.get("content-type"))
        values, masked = run_extraction(self.rules, body)
        if result.status != 200:
            raise ExtractionError(f"HTTP {result.status}")
        base = self.baseline
        if self.guarded and base and base.values \
                and base.extractor_version == self.rules.EXTRACTOR_VERSION:
            # Masked keys are volatile ("last updated"); losing them is no redesign.
            watched = base.values.keys() - base.masked
            missing = len(watched - values.keys())
            if watched and missing > MASS_REMOVAL_ABOVE * len(watched):
                reason = f"{missing} of {len(watched)} baseline keys missing"
                # SPEC 6.2 step 3: in a run that re-derived the baseline, a clean body that
                # trips only this guard is a candidate rebaseline, not BROKEN. A shrunk body
                # stays an extraction failure, so that SPEC 11.2 can call it DEGRADED.
                if self.rederived_from is None or self._shrunk(result.body):
                    raise ExtractionError(reason)
                attempt.guard_tripped = reason
        attempt.values, attempt.masked = values, masked
        attempt.root = tree_of(self.page.id, values, masked).root

    def _relabelled(self, attempt):
        """Labels are not in the leaf hashes (SPEC 8), so an equal root can hide renamed
        labels. Such an edit is confirmed and stored like a change, without records."""
        base = self.baseline
        return any(value.label != base.values[key].label
                   for key, value in attempt.values.items()
                   if key not in attempt.masked and key in base.values)

    def _shrunk(self, body):
        marks = ", ".join("?" * len(OK_OUTCOMES))
        sizes = [row["bytes"] for row in self.deps.db.query(
            f"SELECT bytes FROM fetches WHERE page_id = ? AND status_code = 200 "
            f"AND outcome IN ({marks}) ORDER BY fetch_id DESC LIMIT {MEDIAN_OVER}",
            (self.page.id, *OK_OUTCOMES))]
        return bool(sizes) and len(body) < SHRUNK_BELOW * median(sizes)

    def _accept(self, attempt):
        """Keep validators only for a body whose content the baseline stands for."""
        if attempt.result.status == 200:
            self.state["etag"] = attempt.result.headers.get("etag")
            self.state["last_modified"] = attempt.result.headers.get("last-modified")
            self.state["last_raw_sha256"] = attempt.raw_sha256

    def fetch(self):
        deps = self.deps
        if not self.robots.allowed(self.page.url):
            self.blocked(self.page.url)
            return
        retry = self.state["retry_after"]
        if retry and deps.clock.now() < parse_iso(retry):
            log.info("%s: waiting until %s as the server asked", safe(self.page.id), retry)
            return
        try:
            self.rules = deps.load_rules(self.page.extractor)
        except Exception as exc:   # syntax or import error, or a broken contract
            self.broken(f"rule file did not load: {type(exc).__name__}: {exc}")
            return
        self._fetch_page()

    def _fetch_page(self):
        base = self.baseline
        headers = {}
        if base and base.extractor_version != self.rules.EXTRACTOR_VERSION:
            # SPEC 6.2. No validators: the stored ones may belong to a later body than the
            # baseline's, which the new rule file might read differently.
            self._rederive()
        elif base:
            headers = _validators(self.state["etag"], self.state["last_modified"])
        base = self.baseline
        first = self._attempt(1, headers)

        if first.kind == "blocked":
            first.outcome = "BLOCKED"
            self.blocked(first.result.final_url)
        elif first.kind == "degraded":
            self.degraded(first)
        elif first.kind == "not_modified":
            first.outcome = "NOT_MODIFIED"
            self.healthy()
        elif first.kind == "broken":
            if self.state["status"] == "BROKEN":   # already confirmed; no second fetch
                first.outcome = "BROKEN"
                self.broken(first.reason)
            else:
                self._confirm(first)
        elif first.guard_tripped:                  # SPEC 6.2 step 3, even when already BROKEN
            self._confirm(first)
        elif base is None:
            self._snapshot(first, "baseline")
        elif base.extractor_version != self.rules.EXTRACTOR_VERSION:
            self._rebaseline(first)
        elif first.root == base.root_hash and not self._relabelled(first):
            first.outcome = "UNCHANGED"
            self._accept(first)
            self.healthy()
        else:
            self._confirm(first)

    def confirm_delay(self):
        return self.deps.config.confirm_delay_s

    def _confirm(self, first):
        """SPEC 7.4: the only case where a page is fetched twice in one run."""
        self.deps.sleeper.sleep(self.confirm_delay())
        headers = first.result.headers
        second = self._attempt(2, _validators(headers.get("etag"), headers.get("last-modified")))
        was_broken = first.kind == "broken"
        first.outcome = "BROKEN" if was_broken else "CANDIDATE"

        if second.kind == "degraded":
            self.degraded(second)
        elif second.kind == "blocked":
            second.outcome = "BLOCKED"
            self.blocked(second.result.final_url)
        elif was_broken and second.kind in ("broken", "not_modified"):
            second.outcome = "BROKEN"
            self.broken(first.reason)
        elif not was_broken and (second.kind == "not_modified"
                                 or (second.kind == "ok" and second.root == first.root)):
            second.outcome = "CONFIRMED"
            if first.guard_tripped:
                self._guarded_rebaseline(first, second)
            else:
                first.outcome = "CHANGED"
                self._commit_change(first, second)
        else:
            second.outcome = "POSSIBLE_AB"
            self._incident("POSSIBLE_AB", {
                "baseline_root": self.baseline.root_hash if self.baseline else None,
                "first_root": first.root, "second_root": second.root})
            # SPEC 6.2 step 3: a guard-tripped candidate whose re-fetch disagrees is mixed
            # evidence, so it does not end a BROKEN state either.
            if was_broken or (first.guard_tripped and self.state["status"] == "BROKEN"):
                self.state["consecutive_degraded"] = 0
            else:
                self.healthy()

    # -- snapshots and changes --

    def _snapshot_rows(self, fetch_id, raw_sha256, root, values, masked, reason):
        """Statements for a snapshot, which becomes the baseline. The id depends only on
        fetch, root and version, so an identical snapshot that exists already is reused
        (a rule file reverted to an earlier version re-derives the same snapshot)."""
        version = self.rules.EXTRACTOR_VERSION
        snapshot_id = short_hash(self.page.id, str(fetch_id), root, version)
        self.state["baseline_snapshot_id"] = snapshot_id
        self.latest = values
        if self.deps.db.query("SELECT 1 AS found FROM snapshots WHERE snapshot_id = ?",
                              (snapshot_id,)):
            return snapshot_id
        self.statements.append((
            "INSERT INTO snapshots (snapshot_id, page_id, fetch_id, raw_sha256, "
            "extractor_version, root_hash, value_count, created_at, reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (snapshot_id, self.page.id, fetch_id, raw_sha256, version, root, len(values),
             iso(self.deps.clock.now()), reason)))
        for key, value in sorted(values.items()):
            canonical = canonical_json(value)
            self.statements.append((
                "INSERT INTO snapshot_values (snapshot_id, key, kind, label, canonical, "
                "leaf_hash, masked) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (snapshot_id, key, value.kind, value.label, canonical, leaf_hash(key, canonical),
                 int(key in masked))))
        return snapshot_id

    def _snapshot(self, attempt, reason):
        attempt.outcome = attempt.outcome or reason.upper()
        snapshot_id = self._snapshot_rows(attempt.fetch_id, attempt.raw_sha256, attempt.root,
                                          attempt.values, attempt.masked, reason)
        if reason != "change":
            self._accept(attempt)
            self.healthy()
            if reason == "baseline":
                self.eval_time = attempt.at
        return snapshot_id

    def _update_detail(self, base, values, masked, reextracted, since=None):
        old = {k: v for k, v in base.values.items() if k not in base.masked}
        new = {k: v for k, v in values.items() if k not in masked}
        differences = diff_values(old, new)
        return {
            "from": since or base.extractor_version,
            "to": self.rules.EXTRACTOR_VERSION,
            "baseline_reextracted": reextracted,
            "appeared": [k for k, before, _ in differences if before is None],
            "disappeared": [k for k, _, after in differences if after is None],
            "changed": [k for k, before, after in differences if before and after],
        }

    def _rederive(self):
        """SPEC 6.2: read the baseline's own raw body with the new rule file, so that the
        current fetch is compared like for like and vendor edits still count as changes.
        On any failure the old baseline stays and fetch() falls back to _rebaseline."""
        base = self.baseline
        try:
            body = self.deps.rawstore.get(base.raw_sha256)
            rows = self.deps.db.query("SELECT headers_json FROM fetches WHERE fetch_id = ?",
                                      (base.fetch_id,))
            content_type = json.loads(rows[0]["headers_json"]).get("content-type")
            values, masked = run_extraction(self.rules, decode_body(body, content_type))
        except Exception as exc:   # unreadable body, missing row, or the rules cannot read it
            # Kept for the incident: a storage fault (RawStoreError, a missing fetch row)
            # must not look like the expected "new rules cannot read the old layout".
            self.rederive_error = f"{type(exc).__name__}: {exc}"[:MAX_REASON]
            log.warning("%s: baseline body not re-extracted: %s", safe(self.page.id),
                        safe(self.rederive_error))
            return False
        root = tree_of(self.page.id, values, masked).root
        snapshot_id = self._snapshot_rows(base.fetch_id, base.raw_sha256, root, values, masked,
                                          "rebaseline")
        # Rows exist already only when an earlier snapshot is reused (a rule file back at an
        # earlier version string); a new one is written at commit. Change records must
        # agree with the stored rows, so take them. They differ from the fresh extraction
        # only in what the root does not cover (labels, masked values), which means the
        # rule file changed its output without a new version string (SPEC 6.1).
        reused = load_snapshot(self.deps.db, snapshot_id)
        if reused:
            if (reused.values, reused.masked) != (values, masked):
                log.warning("%s: rule file %s gives other labels or masked values than its "
                            "stored snapshot; bump EXTRACTOR_VERSION on any output change",
                            safe(self.page.id), safe(self.rules.EXTRACTOR_VERSION))
            values, masked = reused.values, reused.masked
        self._incident("EXTRACTOR_UPDATED", self._update_detail(base, values, masked, True),
                       fetch_id=base.fetch_id)
        self.rederived_from = base.extractor_version
        # The stored validators may belong to a later body that the old rules read as
        # unchanged; the new rules may not. Validators only for a body the baseline stands
        # for (see _accept), so the next conditional request waits for a body this run accepts.
        self.state.update(etag=None, last_modified=None, last_raw_sha256=base.raw_sha256)
        self.baseline = Snapshot(snapshot_id, self.page.id, base.fetch_id, base.raw_sha256,
                                 self.rules.EXTRACTOR_VERSION, root, values, masked)
        return True

    def _rebaseline(self, attempt):
        """Fallback when the old baseline body could not be re-extracted: vendor edits
        since the baseline cannot be told apart from the rule-file edit."""
        detail = self._update_detail(self.baseline, attempt.values, attempt.masked, False)
        detail["reason"] = self.rederive_error
        self._snapshot(attempt, "rebaseline")
        self._incident("EXTRACTOR_UPDATED", detail)

    def _guarded_rebaseline(self, first, second):
        """SPEC 6.2 step 3: the re-fetch confirmed a body that only the mass-removal guard
        rejected, in a run that re-derived the baseline. The new rule file reads it, so
        accept it as in the step 4 fallback: a rebaseline and no change records."""
        log.warning("%s: rule-file update accepts a body that tripped the mass-removal guard: "
                    "%s", safe(self.page.id), safe(first.guard_tripped))
        detail = self._update_detail(self.baseline, first.values, first.masked, True,
                                     since=self.rederived_from)
        detail.update(guard_tripped=True, reason=first.guard_tripped)
        first.outcome = "REBASELINE"
        self._snapshot_rows(first.fetch_id, first.raw_sha256, first.root, first.values,
                            first.masked, "rebaseline")
        self._incident("EXTRACTOR_UPDATED", detail, fetch_id=first.fetch_id)
        self._accept(second if second.kind == "ok" else first)
        self.healthy()

    def _commit_change(self, first, second):
        base = self.baseline
        old = {k: v for k, v in base.values.items() if k not in base.masked}
        new = {k: v for k, v in first.values.items() if k not in first.masked}
        self.eval_time = first.at
        stamp = iso(first.at)
        # SPEC 10.3: after an early tidy the old line is still in force until its boundary,
        # so a later edit is labelled against that timeline, not the tidied page.
        held = carried_values(self.deps.db, self.page.id, base.values, self.deps.resolve)
        snapshot_id = self._snapshot(first, "change")
        differences = diff_values(old, new)
        added = {section(key) for key, before, _ in differences if before is None}
        for key, before, after in differences:
            identity = change_id(
                self.page.id, key,
                before and leaf_hash(key, canonical_json(before)),
                after and leaf_hash(key, canonical_json(after)),
                "page_edit", stamp)
            label = label_change(held[key].value if key in held else before, after,
                                 first.at, self.deps.resolve, alone=section(key) not in added)
            self._change(Change(
                identity, self.page.id, self.page.vendor, key, label, "page_edit",
                stamp, stamp, before, after, base.snapshot_id, snapshot_id,
                base.raw_sha256, first.raw_sha256))
        self._accept(second if second.kind == "ok" else first)
        self.healthy()

    def _schedule_changes(self, until):
        """SPEC 10.3, against self.baseline: the baseline as it stood before this run, or,
        after a re-derive (SPEC 6.2 step 1), that snapshot of the same body under the new
        rule file. A snapshot that this run's fetch produced does not count here."""
        base, last = self.baseline, self.state["last_evaluated_at"]
        if not base or not last:
            return
        last = parse_iso(last)
        stamp = iso(until)
        carried = carried_values(self.deps.db, self.page.id, base.values, self.deps.resolve)
        for key, day in sorted(dropped_carries(
                self.deps.db, self.page.id, base.values, last, self.deps.resolve).items()):
            log.warning("%s: a rule-file update dropped the early tidy of %s; its boundary on "
                        "%s will not alert", safe(self.page.id), safe(key), day)
        # Keys removed by an early end (SPEC 10.2 rule 3a) are not in the baseline, but their
        # last line stays in force until its boundary.
        for key in sorted(base.values.keys() | carried.keys()):
            if key in base.masked:
                continue
            value, held = base.values.get(key), carried.get(key)
            # After an early tidy the dropped segments stay in force until their boundary;
            # the record's before side is the snapshot that stated them.
            for instant, before_segment, after_segment in crossings(
                    held.value if held else value, last, until, self.deps.resolve):
                before, before_id, before_raw = (
                    (held.source, held.snapshot_id, held.raw_sha256) if held
                    else (value, base.snapshot_id, base.raw_sha256))
                effective = iso(instant)
                self._change(Change(
                    change_id(self.page.id, key, leaf_hash(key, canonical_json(before)),
                              value and leaf_hash(key, canonical_json(value)), "schedule",
                              effective),
                    self.page.id, self.page.vendor, key,
                    schedule_label(value or before, before_segment, after_segment), "schedule",
                    stamp,
                    effective, before, value, before_id, base.snapshot_id,
                    before_raw, base.raw_sha256,
                    before_segment=before_segment, after_segment=after_segment))

    # -- commit --

    def commit(self):
        until = self.eval_time or self.deps.clock.now()
        self._schedule_changes(until)
        last = self.state["last_evaluated_at"]
        if self.state["baseline_snapshot_id"] and (not last or parse_iso(last) < until):
            self.state["last_evaluated_at"] = iso(until)
        rows = []
        for a in self.attempts:
            headers = a.result.headers
            rows.append((
                "INSERT INTO fetches (fetch_id, run_id, page_id, attempt, requested_at, "
                "status_code, final_url, etag, last_modified, headers_json, raw_sha256, bytes, "
                "root_hash, outcome) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (a.fetch_id, self.run_id, self.page.id, a.number, iso(a.at), a.result.status,
                 a.result.final_url, headers.get("etag"), headers.get("last-modified"),
                 dumps(headers), a.raw_sha256, len(a.result.body), a.root, a.outcome)))
        columns = ("status", "baseline_snapshot_id", "consecutive_degraded", "alerted_status",
                   "retry_after", "etag", "last_modified", "last_raw_sha256", "last_evaluated_at")
        update = (
            "UPDATE page_state SET " + ", ".join(f"{c} = ?" for c in columns)
            + " WHERE page_id = ?",
            (*(self.state[c] for c in columns), self.page.id))
        self.deps.db.batch(rows + self.statements + [update])


def _validators(etag, last_modified):
    headers = {}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    return headers


def _retry_after(result, now):
    value = result.headers.get("retry-after", "").strip()
    if result.status not in (429, 503) or not value:
        return None
    try:
        if value.isdigit():
            moment = now + timedelta(seconds=int(value))
        else:
            moment = parsedate_to_datetime(value)
            if moment.tzinfo is None:   # "-0000": UTC, not this machine's zone
                moment = moment.replace(tzinfo=UTC)
        return iso(min(moment, now + MAX_RETRY_AFTER))
    except (ValueError, TypeError, OverflowError):
        return None


def process_page(deps, run_id, page, fetch=True, kind=PageRun):
    work = kind(deps, run_id, page)
    try:
        if fetch:
            work.fetch()
        work.commit()
    except Exception:
        kind(deps, run_id, page).commit()   # schedule events do not depend on the fetch
        raise


# -- the run -----------------------------------------------------------------

def key_tiers(deps, page, key):
    """The rule file's tiers(key) for a value of `page` (SPEC 12.1), or {} when the rule
    file has none or anything fails. Metadata only: it never stops a run or an export."""
    try:
        rules = deps.load_rules(page.extractor)
        found = rules.tiers(key) if hasattr(rules, "tiers") else {}
        return {str(k): str(v) for k, v in found.items()} if isinstance(found, dict) else {}
    except Exception as exc:
        log.warning("%s: no tiers: %s", page.id, safe(type(exc).__name__))
        return {}


def page_credits(deps, page):
    """The rule file's CREDITS (SPEC 12.3), or None when it has none or does not load."""
    try:
        found = getattr(deps.load_rules(page.extractor), "CREDITS", None)
        return found if isinstance(found, str) else None
    except Exception as exc:
        log.warning("%s: no credits: %s", safe(page.id), safe(type(exc).__name__))
        return None


def _checked_sources(page, found):
    """The well-formed rows of a rule file's sources(); a bad one only loses its preview."""
    def text(value):
        return value is None or isinstance(value, str)

    def well_formed(prefix, row):
        return (isinstance(prefix, str) and isinstance(row, dict)
                and text(row.get("anchor")) and text(row.get("heading"))
                and (row.get("cells") is None or isinstance(row["cells"], (list, tuple))
                     and all(isinstance(cell, (list, tuple)) and len(cell) == 2
                             and isinstance(cell[0], str) and isinstance(cell[1], (list, tuple))
                             and all(isinstance(line, str) for line in cell[1])
                             for cell in row["cells"])))

    if not isinstance(found, dict):
        found, bad = {}, 1
    else:
        good = {prefix: row for prefix, row in found.items() if well_formed(prefix, row)}
        found, bad = good, len(found) - len(good)
    if bad:
        log.warning("%s: %d malformed source preview(s) left out", safe(page.id), bad)
    return found


def page_sources(deps):
    """For the export (SPEC 12.3): page -> the rule file's sources() of the baseline's own
    raw body, or {} when the rule file has none or anything fails. Previews only: a failure
    here never stops the export."""
    def sources(page):
        try:
            rules = deps.load_rules(page.extractor)
            if not hasattr(rules, "sources"):
                return {}
            rows = deps.db.query(
                "SELECT s.raw_sha256, f.headers_json FROM page_state p "
                "JOIN snapshots s ON s.snapshot_id = p.baseline_snapshot_id "
                "JOIN fetches f ON f.fetch_id = s.fetch_id WHERE p.page_id = ?", (page.id,))
            if not rows:
                return {}
            content_type = json.loads(rows[0]["headers_json"]).get("content-type")
            body = decode_body(deps.rawstore.get(rows[0]["raw_sha256"]), content_type)
            return _checked_sources(page, rules.sources(body))
        except Exception as exc:   # a preview is never worth failing the export for
            log.warning("%s: no source previews: %s", page.id, safe(type(exc).__name__))
            return {}
    return sources


def _step(name, action):
    """Run one step so that its failure does not stop the others."""
    try:
        action()
        return True
    except PublishError as exc:
        log.error("publish failed: %s", safe(exc))
    except Exception as exc:
        log.error("%s failed: %s: %s", safe(name), type(exc).__name__, safe(exc))
    return False


def stopped_ids(config):
    """The sources that are not read (SPEC 14)."""
    return [s.id for s in config.pages + config.feeds if s.state != ACTIVE]


def send_outbox(deps):
    config = deps.config
    key = None
    if config.webhook_url:
        key = notify.load_secret(config.webhook_secret_file, deps.env)
    notify.deliver(deps.db, deps.clock, deps.poster, config.webhook_url, key,
                   stopped=stopped_ids(config))


def _lock_held(deps):
    """SPEC 7.3: overlapping runs are normal, but a run that holds the lock for more than
    STUCK_AFTER has hung, and every later run would exit 0 without fetching anything."""
    latest = deps.db.query("SELECT run_id, started_at, finished_at FROM runs "
                           "ORDER BY run_id DESC LIMIT 1")
    if latest and latest[0]["finished_at"] is None \
            and deps.clock.now() - parse_iso(latest[0]["started_at"]) > STUCK_AFTER:
        log.error("run %s, started %s, still holds the lock", latest[0]["run_id"],
                  safe(latest[0]["started_at"]))
        return 1
    log.warning("another run holds the lock; this run does nothing")
    return 0


def run(deps, watch_only=False, page_id=None, publish=True):
    """The whole pipeline. Returns the process exit code."""
    from . import feeds   # it builds on PageRun

    config = deps.config
    with run_lock(config.data_dir / "run.lock") as locked:
        if not locked:
            return _lock_held(deps)
        run_id = start_run(deps, "watch" if watch_only else "full")
        # SPEC 14: this is the one place that starts work on a source. A paused one is left out
        # altogether, so nothing is requested, compared, recorded or announced for it.
        pages, lists = ([s for s in sources if page_id in (None, s.id) and s.state == ACTIVE]
                        for sources in (config.pages, config.feeds))
        if page_id and not pages and not lists:
            log.warning("%s is not active: nothing is fetched", safe(page_id))
        results = []

        for page in pages:
            def one(page=page):
                register_page(deps.db, page)
                wanted = not watch_only or in_watch_window(deps, page.id, deps.clock.now())
                process_page(deps, run_id, page, fetch=wanted)
            results.append(_step(f"page {page.id}", one))
        for feed in lists:
            results += feeds.run_feed(deps, run_id, feed, _step, fetch=not watch_only)

        if config.archive_enabled:   # before delivery, so that messages can carry the link
            _step("archive", lambda: archive.run_pass(
                deps, pages, posts.waiting_for_copy(deps.db, config) if lists else (),
                COPIES_OF_POSTS))
        results.append(_step("webhook delivery", lambda: send_outbox(deps)))
        results.append(_step("export", lambda: run_export(
            deps.db, config, deps.clock, deps.publisher,
            publish and config.git.enabled, deps.resolve, page_sources(deps),
            lambda page, key: key_tiers(deps, page, key),
            lambda page: page_credits(deps, page))))

        # alerted_status is set for BROKEN and BLOCKED at once, for DEGRADED after
        # DEGRADED_ALERT_AFTER runs, and cleared when the page is read again (SPEC 11.4).
        attention = not all(results) or notify.counts(deps.db, stopped_ids(config))["DEAD"] > 0 or any(
            (page_state(deps.db, p.id) or {}).get("alerted_status")
            for p in pages + lists + (posts.active(deps.db, config) if lists else []))
        code = 1 if attention else 0
        finish_run(deps, run_id, code)
        return code


# -- verify ------------------------------------------------------------------

def verify(deps, page_id=None):
    """(problems, notes): re-check hashes, re-extract raw bodies, check changes."""
    db = deps.db
    problems, notes, snapshots = [], [], {}
    pages = {p.id: p for p in [*deps.config.pages, *posts.known(db, deps.config)]}
    where, args = (" WHERE page_id = ?", (page_id,)) if page_id else ("", ())

    for row in db.query(f"SELECT DISTINCT raw_sha256 FROM fetches{where}", args):
        if row["raw_sha256"]:
            try:
                deps.rawstore.get(row["raw_sha256"])
            except RawStoreError as exc:
                problems.append(str(exc))

    for row in db.query(f"SELECT * FROM snapshots{where} ORDER BY page_id, fetch_id", args):
        name = f"snapshot {row['snapshot_id']}"
        try:
            _verify_snapshot(deps, pages.get(row["page_id"]), row, name, problems, notes, snapshots)
        except Exception as exc:
            problems.append(f"{name}: {type(exc).__name__}: {exc}")

    in_force = {}   # change_id -> the timeline in force when a page edit was labelled
    edits = {}      # page_id -> its page edits, oldest first
    for page in db.query(f"SELECT DISTINCT page_id FROM changes{where}", args):
        edits[page["page_id"]] = page_edits(db, page["page_id"])
        in_force.update(walk_edits(edits[page["page_id"]], deps.resolve)[1])
    for row in db.query(f"SELECT * FROM changes{where} ORDER BY detected_at, change_id", args):
        name = f"change {row['change_id']}"
        try:
            problems += [f"{name}: {what}"
                         for what in _verify_change(deps, row, snapshots, in_force,
                                                    edits[row["page_id"]])]
        except Exception as exc:
            problems.append(f"{name}: {type(exc).__name__}: {exc}")
    return problems + archive.verify(deps, pages, page_id), notes


def _verify_snapshot(deps, page, row, name, problems, notes, snapshots):
    db = deps.db
    stored = db.query("SELECT * FROM snapshot_values WHERE snapshot_id = ? ORDER BY key",
                      (row["snapshot_id"],))
    snapshot = load_snapshot(db, row["snapshot_id"])
    snapshots[row["snapshot_id"]] = snapshot
    if len(stored) != row["value_count"]:
        problems.append(f"{name}: value count differs")
    for item in stored:
        if item["leaf_hash"] != leaf_hash(item["key"], item["canonical"]):
            problems.append(f"{name}: leaf hash differs for {item['key']}")
    leaves = {i["key"]: i["leaf_hash"] for i in stored if not i["masked"]}
    tree = tree_of(row["page_id"], snapshot.values, snapshot.masked)
    if tree.root != row["root_hash"] or tree.leaves != leaves:
        problems.append(f"{name}: root hash differs")
    fetch = db.query("SELECT raw_sha256, root_hash, headers_json FROM fetches WHERE fetch_id = ?",
                     (row["fetch_id"],))[0]
    if fetch["raw_sha256"] != row["raw_sha256"]:
        problems.append(f"{name}: does not match its fetch row")
    elif fetch["root_hash"] != row["root_hash"]:
        # Only a re-derived snapshot (SPEC 6.2 step 1) may differ: it shares an older fetch,
        # whose row keeps the root the earlier rule file produced. That root must then be
        # the root of a snapshot made from the same fetch, before this one: the snapshot
        # first made from the fetch is never the re-derived one, so a tampered original
        # is not let through by a later re-derive of it. The re-derived root itself is
        # proven by re-extraction below while its extractor version is current.
        original = row["reason"] == "rebaseline" and db.query(
            "SELECT 1 AS found FROM snapshots WHERE page_id = ? AND fetch_id = ? "
            "AND root_hash = ? AND snapshot_id <> ? AND created_at < ?",
            (row["page_id"], row["fetch_id"], fetch["root_hash"], row["snapshot_id"],
             row["created_at"]))
        if not original:
            problems.append(f"{name}: does not match its fetch row")

    body = deps.rawstore.get(row["raw_sha256"])
    rules = deps.load_rules(page.extractor) if page else None
    if rules is None or rules.EXTRACTOR_VERSION != row["extractor_version"]:
        notes.append(f"{name}: not re-extracted (extractor version differs or page removed)")
        return
    content_type = json.loads(fetch["headers_json"]).get("content-type")
    values, masked = run_extraction(rules, decode_body(body, content_type))
    fresh = {k: (canonical_json(v), v.label, v.kind, int(k in masked)) for k, v in values.items()}
    held = {i["key"]: (i["canonical"], i["label"], i["kind"], i["masked"]) for i in stored}
    for key in sorted(fresh.keys() | held.keys()):
        if fresh.get(key) != held.get(key):
            problems.append(f"{name}: re-extraction differs for {key}")


def _verify_schedule(deps, row, after, edits):
    """SPEC 10.3: rebuild the timeline this record was evaluated on, from the page edits
    before it, and require the record to be one that crossings() gives on it."""
    # A page edit of the same run has the record's stamp, but the record was evaluated on
    # the baseline before that edit.
    state, _ = walk_edits([e for e in edits if e["detected_at"] < row["detected_at"]],
                          deps.resolve)
    left, held = state.get(row["key"], (None, None))
    if held and not same_value(left, after):
        held = None
    value = held.value if held else after
    if value is None:
        return ["no timeline in force for this schedule change"]
    wrong = []
    if row["before_snapshot_id"] != (held.snapshot_id if held else row["after_snapshot_id"]):
        wrong.append("before snapshot is not the one that stated the timeline in force")
    detected = parse_iso(row["detected_at"])
    recorded = (parse_iso(row["effective_at"]), load_segment(row["before_segment_json"]),
                load_segment(row["after_segment_json"]))
    # When the page was last evaluated is not stored: take every boundary there is.
    days = boundary_dates(value)
    start = boundary_instant(days[0], value.tz, deps.resolve) - timedelta(seconds=1) if days else detected
    if recorded not in crossings(value, start, detected, deps.resolve):
        wrong.append("segments or effective_at do not match the timeline in force")
    return wrong


def _announced(db, row):
    """Whether the row is a date that a new post states (SPEC 7.5): no before side at all, and
    the post's own first snapshot after it."""
    return row["cause"] == "page_edit" and not any(
        row[f"before_{part}"] for part in ("json", "snapshot_id", "raw_sha256")) and bool(
        db.query("SELECT 1 AS found FROM posts p JOIN snapshots s ON s.page_id = p.page_id "
                 "WHERE p.page_id = ? AND p.announce = 1 AND s.snapshot_id = ? "
                 "AND s.reason = 'baseline'", (row["page_id"], row["after_snapshot_id"])))


def _verify_change(deps, row, snapshots, in_force, edits):
    wrong = []
    key = row["key"]
    sides = {}
    for side in ("before", "after"):
        if side == "before" and _announced(deps.db, row):
            sides[side] = None
            continue
        snapshot = snapshots.get(row[f"{side}_snapshot_id"])
        if snapshot is None:
            return [f"{side} snapshot is missing"]
        value = snapshot.values.get(key)
        recorded = load_value(row[f"{side}_json"])
        if recorded != value:
            wrong.append(f"{side} value differs from its snapshot")
        if row[f"{side}_raw_sha256"] != snapshot.raw_sha256:
            wrong.append(f"{side} raw hash differs from its snapshot")
        if snapshot.page_id != row["page_id"]:
            wrong.append(f"{side} snapshot belongs to another page")
        sides[side] = value
    before, after = sides["before"], sides["after"]
    leaf = lambda v: v and leaf_hash(key, canonical_json(v))   # noqa: E731
    expected = change_id(row["page_id"], key, leaf(before), leaf(after), row["cause"],
                         row["effective_at"])
    if expected != row["change_id"]:
        wrong.append("change_id does not match its contents")
    if row["cause"] == "schedule":
        label = schedule_label(after or before, load_segment(row["before_segment_json"]),
                               load_segment(row["after_segment_json"]))
        wrong += _verify_schedule(deps, row, after, edits)
    else:
        # The same inputs as at detection: the timeline in force (SPEC 10.3), and whether
        # the edit added a value in this key's section.
        added = {section(other["key"]) for other in deps.db.query(
            "SELECT key FROM changes WHERE page_id = ? AND cause = 'page_edit' "
            "AND after_snapshot_id = ? AND before_json IS NULL",
            (row["page_id"], row["after_snapshot_id"]))}
        label = label_change(in_force.get(row["change_id"], before), after,
                             parse_iso(row["detected_at"]), deps.resolve,
                             alone=section(key) not in added)
    if label != row["label"]:
        wrong.append("label does not match its values")
    return wrong
