"""Public copies on the Internet Archive (SPEC section 12.2).

A snapshot that states a change or a deadline gets one capture. An existing one is looked up
first; a new one is requested only for a value that changed. A link is stored only when the
rule file reads the same value from the capture. Best effort: nothing here stops a run."""

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import urlencode

from .canon import canonical_json, value_from_canonical
from .clock import UTC, iso, parse_iso
from .extract import ExtractionError, run_extraction
from .fetch import decode_body, follow, is_html
from .merkle import leaf_hash
from .model import boundary_dates
from .records import READ_OUTCOMES
from .robots import Robots
from .textsafe import dumps, safe

log = logging.getLogger("silentflate.archive")

HOST = "https://web.archive.org"
SAVE_URL = HOST + "/save/"
LIST_URL = HOST + "/cdx/search/cdx"
PAUSE_S = 5                      # between two requests to the archive
CANDIDATES = 3                   # captures read per attempt
MAX_SAVES = 3                    # captures requested per snapshot
LOOK_BACK = timedelta(days=1)    # before a page's first fetch, which has no earlier one
RETRY_HOURS = (1, 3, 8, 24, 48, 96)   # after each attempt; then GAVE_UP
MAX_RETRY_AFTER = timedelta(hours=24)

_CAPTURE_RE = re.compile(r"/web/(\d{14})(?:[a-z]+_)?/")
_MEMENTO_RE = re.compile(r'<([^>]*)>;[^<]*\brel="memento"')


class Unavailable(Exception):
    """The archive cannot be used now: the pass ends, and the snapshot is tried again later."""

    def __init__(self, reason, retry_after=None):
        super().__init__(reason)
        self.retry_after = retry_after


def _moment(stamp):
    return datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=UTC)


def _stamp(moment):
    return moment.astimezone(UTC).strftime("%Y%m%d%H%M%S")


class Client:
    """Spaced, anonymous GET requests to the archive, each after a robots check."""

    def __init__(self, deps):
        self.fetcher, self.sleeper = deps.fetcher, deps.sleeper
        self.robots = Robots(deps.fetcher, deps.db, deps.clock)
        self.used = False

    def get(self, url, accept="text/html", redirects=False):
        if not self.robots.allowed(url):
            raise Unavailable("robots.txt disallows it or cannot be read")
        if self.used:
            self.sleeper.sleep(PAUSE_S)
        self.used = True
        headers = {"Accept": accept}
        result = follow(self.fetcher, url, headers, self.robots.allowed) if redirects \
            else self.fetcher.get(url, headers)
        if result.error:
            raise Unavailable(result.error)
        if result.status == 429 or result.status >= 500:
            wait = result.headers.get("retry-after", "").strip()
            raise Unavailable(f"HTTP {result.status}",
                              timedelta(seconds=int(wait)) if wait.isdigit() else None)
        return result

    def captures(self, page_url, start, end):
        """Timestamps of the captures of a page between two moments."""
        result = self.get(LIST_URL + "?" + urlencode({
            "url": page_url, "from": _stamp(start), "to": _stamp(end), "output": "json",
            "fl": "timestamp,statuscode", "limit": "500"}), "application/json")
        try:
            rows = json.loads(result.body or b"[]") if result.status == 200 else []
            # The first row is the header. "-" is a revisit: the same content as before.
            return sorted({stamp for stamp, status in rows[1:]
                           if status in ("200", "-") and re.fullmatch(r"\d{14}", stamp)})
        except (ValueError, TypeError):
            raise Unavailable("the list of captures is not readable") from None

    def save(self, page_url):
        """(timestamp, None) of a new or very recent capture, or (None, reason). The reply
        redirects to the capture or names it in a header; only its timestamp is used."""
        result = self.get(SAVE_URL + page_url)
        named = [result.headers.get("location", ""), result.headers.get("content-location", ""),
                 *_MEMENTO_RE.findall(result.headers.get("link", ""))]
        for text in named:
            match = _CAPTURE_RE.search(text)
            if match:
                return match[1], None
        return None, f"no capture made (HTTP {result.status})"

    def read(self, page_url, stamp):
        """(timestamp, FetchResult) of the page as captured, without the archive's own markup
        ("id_"), or None. The archive may redirect to the nearest capture."""
        result = self.get(f"{HOST}/web/{stamp}id_/{page_url}", redirects=True)
        match = re.fullmatch(re.escape(HOST) + r"/web/(\d{14})id_/(.+)", result.final_url or "")
        if result.status != 200 or not match or match[2] != page_url \
                or not is_html(result.headers.get("content-type")):
            return None
        return match[1], result


# -- what needs a capture, and what a capture proves --------------------------

def window(db, snapshot):
    """(start, end or None): from the last fetch that still read as before, to the next
    snapshot. `snapshot` has page_id, fetch_id and requested_at."""
    marks = ", ".join("?" * len(READ_OUTCOMES))
    before = db.query(
        f"SELECT MAX(requested_at) AS at FROM fetches WHERE page_id = ? AND fetch_id < ? "
        f"AND outcome IN ({marks})", (snapshot["page_id"], snapshot["fetch_id"], *READ_OUTCOMES))
    after = db.query(
        "SELECT MIN(f.requested_at) AS at FROM snapshots s JOIN fetches f "
        "ON f.fetch_id = s.fetch_id WHERE s.page_id = ? AND s.fetch_id > ?",
        (snapshot["page_id"], snapshot["fetch_id"]))
    start = parse_iso(before[0]["at"]) if before[0]["at"] \
        else parse_iso(snapshot["requested_at"]) - LOOK_BACK
    return start, parse_iso(after[0]["at"]) if after[0]["at"] else None


def find_link(db, page_id, key, leaf, since=None):
    """The earliest linked capture that states this value, or None."""
    for row in db.query(
            "SELECT c.archive_url, c.differs_json FROM captures c JOIN snapshot_values v "
            "ON v.snapshot_id = c.snapshot_id AND v.key = ? WHERE c.page_id = ? "
            "AND c.state = 'LINKED' AND v.leaf_hash = ? AND c.captured_at >= ? "
            "ORDER BY c.captured_at", (key, page_id, leaf, iso(since) if since else "")):
        if key not in json.loads(row["differs_json"]):
            return row["archive_url"]
    return None


def value_links(db, page_id, values):
    """{key: url or None} for the values that have dates."""
    return {key: find_link(db, page_id, key, leaf_hash(key, canonical_json(value)))
            for key, value in values.items() if boundary_dates(value)}


def _open_claims(db, snapshot):
    """(changed, dated): {key: leaf hash, or None for a removed value} of what the snapshot
    states and no capture shows yet."""
    rows = db.query("SELECT key, label, canonical, leaf_hash FROM snapshot_values "
                    "WHERE snapshot_id = ? AND masked = 0", (snapshot["snapshot_id"],))
    leaves = {row["key"]: row["leaf_hash"] for row in rows}
    changed = {row["key"]: leaves.get(row["key"]) for row in db.query(
        "SELECT key FROM changes WHERE page_id = ? AND after_snapshot_id = ? "
        "AND cause = 'page_edit' AND archive_url IS NULL",
        (snapshot["page_id"], snapshot["snapshot_id"]))}
    values = {row["key"]: value_from_canonical(row["key"], row["canonical"], row["label"])
              for row in rows}
    dated = {key: leaves[key]
             for key, url in value_links(db, snapshot["page_id"], values).items() if not url}
    return changed, dated


def _leaves(rules, body, content_type):
    values, masked = run_extraction(rules, decode_body(body, content_type))
    return {key: leaf_hash(key, canonical_json(value)) for key, value in values.items()
            if key not in masked}


def _differs(db, snapshot_id, leaves):
    """The snapshot's keys whose value the capture does not state."""
    return [row["key"] for row in db.query(
        "SELECT key, leaf_hash FROM snapshot_values WHERE snapshot_id = ? AND masked = 0 "
        "ORDER BY key", (snapshot_id,)) if leaves.get(row["key"]) != row["leaf_hash"]]


# -- one attempt for one snapshot ----------------------------------------------

@dataclass
class Job:
    snapshot: dict
    changed: dict
    dated: dict
    attempts: int = 0
    saves: int = 0
    rejected: list = field(default_factory=list)   # captures that state something else


def _next_job(db, page, now):
    """The newest snapshot of the page that is due and still needs a capture."""
    for row in db.query(
            "SELECT s.snapshot_id, s.page_id, s.fetch_id, f.requested_at, c.attempts, c.saves, "
            "c.rejected_json FROM snapshots s JOIN fetches f ON f.fetch_id = s.fetch_id "
            "LEFT JOIN captures c ON c.snapshot_id = s.snapshot_id WHERE s.page_id = ? "
            "AND (c.state IS NULL OR (c.state = 'WAITING' AND c.next_attempt_at <= ?)) "
            "ORDER BY s.fetch_id DESC, s.created_at DESC", (page.id, iso(now))):
        changed, dated = _open_claims(db, row)
        job = Job(row, changed, dated, row["attempts"] or 0, row["saves"] or 0,
                  json.loads(row["rejected_json"] or "[]"))
        if changed or dated:
            return job
        _store(db, job, "COVERED", now)
    return None


def _store(db, job, state, now, next_at=None, error=None, **found):
    row = {
        "snapshot_id": job.snapshot["snapshot_id"], "page_id": job.snapshot["page_id"],
        "state": state, "attempts": job.attempts, "saves": job.saves,
        "next_attempt_at": next_at, "checked_at": iso(now), "error": error,
        "rejected_json": dumps(job.rejected), **found}
    db.batch([(f"INSERT OR REPLACE INTO captures ({', '.join(row)}) "
               f"VALUES ({', '.join('?' * len(row))})", tuple(row.values()))])


def _search(deps, client, page, job):
    """(fields to store, None) of a capture that states every open claim, or (None, why)."""
    claims = {**job.dated, **job.changed}
    rules = deps.load_rules(page.extractor)

    def check(stamp):
        read = client.read(page.url, stamp)
        if not read:
            return None   # not playable, or not yet
        stamp, result = read
        content_type = result.headers.get("content-type")
        try:
            leaves = _leaves(rules, result.body, content_type)
        except ExtractionError:
            leaves = {}
        if not leaves or any(leaves.get(key) != leaf for key, leaf in claims.items()):
            job.rejected.append(stamp)
            return None
        return {"archive_url": f"{HOST}/web/{stamp}/{page.url}",   # never the reply's own URL
                "captured_at": iso(_moment(stamp)), "content_type": content_type,
                "raw_sha256": deps.rawstore.put(result.body),
                "differs_json": dumps(_differs(deps.db, job.snapshot["snapshot_id"], leaves))}

    start, end = window(deps.db, job.snapshot)
    seen = parse_iso(job.snapshot["requested_at"])
    stamps = [s for s in client.captures(page.url, start, end or deps.clock.now())
              if s not in job.rejected]
    # Nearest first, those made after the value was seen before earlier ones.
    stamps.sort(key=lambda s: (_moment(s) < seen, abs(_moment(s) - seen)))
    for stamp in stamps[:CANDIDATES]:
        found = check(stamp)
        if found:
            return found, None
    if not _may_save(deps.db, page, job):
        return None, "no public capture states these values"
    job.saves += 1
    stamp, error = client.save(page.url)
    if not stamp:
        return None, error
    found = check(stamp)
    return found, None if found else "the new capture does not state these values, or not yet"


def _may_save(db, page, job):
    """Only for a value that changed, and only while the page still states it."""
    state = db.query("SELECT status, baseline_snapshot_id FROM page_state WHERE page_id = ?",
                     (page.id,))[0]
    return bool(job.changed) and job.saves < MAX_SAVES and state["status"] == "OK" \
        and state["baseline_snapshot_id"] == job.snapshot["snapshot_id"]


def _attempt(deps, client, page, job):
    now = deps.clock.now()
    job.attempts += 1
    outage = found = None
    try:
        found, error = _search(deps, client, page, job)
    except Unavailable as exc:
        outage, error = exc, str(exc)
    except Exception as exc:   # a rule file or storage fault; counted, so it is not endless
        error = f"{type(exc).__name__}: {exc}"
        log.warning("%s: archive lookup failed: %s", safe(page.id), safe(error))
    if found:
        _store(deps.db, job, "LINKED", now, **found)
    elif job.attempts > len(RETRY_HOURS):
        _store(deps.db, job, "GAVE_UP", now, error=error)
        log.warning("%s: no public capture for snapshot %s: %s", safe(page.id),
                    job.snapshot["snapshot_id"], safe(error))
    else:
        wait = timedelta(hours=RETRY_HOURS[job.attempts - 1])
        if outage and outage.retry_after:
            wait = max(wait, min(outage.retry_after, MAX_RETRY_AFTER))
        _store(deps.db, job, "WAITING", now, iso(now + wait), error)
    if outage:
        raise outage


# -- the pass --------------------------------------------------------------------

def _link_changes(db, page_id):
    """Set archive_url on the changes whose value a linked capture states, also in the
    messages about them that were never sent."""
    for row in db.query(
            "SELECT c.change_id, c.key, c.cause, c.after_json IS NULL AS gone, s.snapshot_id, "
            "s.page_id, s.fetch_id, f.requested_at, v.leaf_hash FROM changes c "
            "JOIN snapshots s ON s.snapshot_id = CASE c.cause WHEN 'schedule' "
            "THEN c.before_snapshot_id ELSE c.after_snapshot_id END "
            "JOIN fetches f ON f.fetch_id = s.fetch_id LEFT JOIN snapshot_values v "
            "ON v.snapshot_id = s.snapshot_id AND v.key = c.key "
            "WHERE c.page_id = ? AND c.archive_url IS NULL", (page_id,)):
        if row["cause"] == "schedule":      # stated by the page before the date
            url = find_link(db, page_id, row["key"], row["leaf_hash"])
        elif row["gone"]:                   # only this snapshot's own capture shows that
            own = db.query("SELECT archive_url FROM captures WHERE snapshot_id = ? "
                           "AND state = 'LINKED'", (row["snapshot_id"],))
            url = own[0]["archive_url"] if own else None
        else:                               # not an older capture, from before the edit
            url = find_link(db, page_id, row["key"], row["leaf_hash"], window(db, row)[0])
        if not url:
            continue
        statements = [("UPDATE changes SET archive_url = ? WHERE change_id = ?",
                       (url, row["change_id"]))]
        msg_id = "msg_" + row["change_id"]
        for message in db.query("SELECT payload FROM outbox WHERE msg_id = ? "
                                "AND last_status IS NULL", (msg_id,)):
            payload = json.loads(message["payload"])
            payload["data"]["evidence"]["archive_url"] = url
            statements.append(("UPDATE outbox SET payload = ? WHERE msg_id = ?",
                               (dumps(payload, separators=(",", ":")), msg_id)))
        db.batch(statements)


def run_pass(deps, pages, posts=(), limit=0):
    """At most one snapshot per page, and those of `limit` posts. The first outage ends the
    requests of this pass, so an archive that is down cannot hold the run for a timeout per
    request."""
    client = Client(deps)
    tried = 0
    try:
        for page in [*pages, *posts]:
            state = deps.db.query("SELECT status FROM page_state WHERE page_id = ?", (page.id,))
            # SPEC 2.4: a page that robots.txt forbids is not read through its copies either.
            if not state or state[0]["status"] == "BLOCKED":
                continue
            job = _next_job(deps.db, page, deps.clock.now())
            if job and page in posts:
                tried += 1
                if tried > limit:
                    break
            if job:
                _attempt(deps, client, page, job)
    except Unavailable as exc:
        log.warning("archive not available, trying again later: %s", safe(exc))
    finally:
        for page in [*pages, *posts]:
            _link_changes(deps.db, page.id)


def counts(db):
    found = {"LINKED": 0, "WAITING": 0, "GAVE_UP": 0}
    for row in db.query("SELECT state, COUNT(*) AS n FROM captures GROUP BY state"):
        found[row["state"]] = row["n"]
    return found


# -- verify ------------------------------------------------------------------------

def verify(deps, pages, page_id=None):
    """Problems: each stored capture is read again, and each link must be proven by one.
    `pages` is {id: page}."""
    db, problems = deps.db, []
    where, args = (" AND c.page_id = ?", (page_id,)) if page_id else ("", ())
    for row in db.query("SELECT c.*, s.extractor_version FROM captures c JOIN snapshots s "
                        "ON s.snapshot_id = c.snapshot_id WHERE c.state = 'LINKED'" + where, args):
        name = f"capture of snapshot {row['snapshot_id']}"
        try:
            body = deps.rawstore.get(row["raw_sha256"])
            page = pages.get(row["page_id"])
            rules = deps.load_rules(page.extractor) if page else None
            if rules and rules.EXTRACTOR_VERSION == row["extractor_version"]:
                leaves = _leaves(rules, body, row["content_type"])
                if _differs(db, row["snapshot_id"], leaves) != json.loads(row["differs_json"]):
                    problems.append(f"{name}: its values differ from the stored result")
        except Exception as exc:
            problems.append(f"{name}: {type(exc).__name__}: {exc}")
    for row in db.query(
            "SELECT c.change_id, c.key, c.archive_url, c.cause, c.after_json IS NULL AS gone, "
            "c.after_snapshot_id, v.leaf_hash FROM changes c LEFT JOIN snapshot_values v "
            "ON v.key = c.key AND v.snapshot_id = CASE c.cause WHEN 'schedule' "
            "THEN c.before_snapshot_id ELSE c.after_snapshot_id END "
            "WHERE c.archive_url IS NOT NULL" + where, args):
        proofs = db.query(
            "SELECT p.snapshot_id, p.differs_json, v.leaf_hash FROM captures p "
            "LEFT JOIN snapshot_values v ON v.snapshot_id = p.snapshot_id AND v.key = ? "
            "WHERE p.state = 'LINKED' AND p.archive_url = ?", (row["key"], row["archive_url"]))
        if row["cause"] == "page_edit" and row["gone"]:
            proven = any(p["snapshot_id"] == row["after_snapshot_id"] for p in proofs)
        else:
            proven = any(p["leaf_hash"] == row["leaf_hash"] is not None
                         and row["key"] not in json.loads(p["differs_json"]) for p in proofs)
        if not proven:
            problems.append(f"change {row['change_id']}: no capture proves its archive_url")
    return problems
