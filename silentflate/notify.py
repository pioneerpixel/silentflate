"""Standard Webhooks signing and outbox delivery (SPEC section 12.1)."""

import base64
import binascii
import hashlib
import hmac
import logging
import os
import random
import urllib.error
import urllib.request
from datetime import timedelta
from pathlib import Path
from typing import Protocol

from .clock import iso, parse_iso
from .fetch import NoRedirect, USER_AGENT
from .textsafe import dumps, safe

log = logging.getLogger("silentflate.notify")

POST_TIMEOUT_S = 15
BACKOFF_S = (300, 1800, 7200, 18000, 36000)
MAX_AGE = timedelta(hours=72)
SECRET_ENV = "SILENTFLATE_WEBHOOK_SECRET"


class Poster(Protocol):
    def post(self, url: str, headers: dict, body: bytes) -> tuple:
        """(status, response body). Raises on network failure."""


class UrllibPoster:
    def __init__(self, timeout=POST_TIMEOUT_S):
        self.timeout = timeout
        self.opener = urllib.request.build_opener(NoRedirect)

    def post(self, url, headers, body):
        request = urllib.request.Request(
            url, data=body, method="POST", headers={"User-Agent": USER_AGENT, **headers})
        try:
            response = self.opener.open(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.code, response.read(64 * 1024)


def secret_bytes(secret):
    if not secret.startswith("whsec_"):
        raise ValueError("webhook secret must start with whsec_")
    try:
        key = base64.b64decode(secret[6:], validate=True)
    except binascii.Error:
        raise ValueError("webhook secret is not base64") from None
    if not 24 <= len(key) <= 64:
        raise ValueError("webhook secret must decode to 24-64 bytes")
    return key


def secret_mode_problem(mode, platform=os.name):
    """Why a secret file with this st_mode must not be used, or None. SPEC 12.1: mode 0600
    (0400 is fine too). Windows has no POSIX permission bits to check."""
    if platform == "nt" or not mode & 0o077:
        return None
    return (f"webhook secret file is readable by group or others (mode {mode & 0o777:o}); "
            "run chmod 600 on it")


def load_secret(secret_file, env=None):
    env = os.environ if env is None else env
    secret = env.get(SECRET_ENV, "")
    if not secret and secret_file:
        problem = secret_mode_problem(os.stat(secret_file).st_mode)
        if problem:
            raise ValueError(problem)
        secret = Path(secret_file).read_text(encoding="ascii")
    if not secret.strip():
        raise ValueError("no webhook secret configured")
    return secret_bytes(secret.strip())


def sign(key, msg_id, timestamp, body):
    signed = f"{msg_id}.{timestamp}.".encode() + body
    return "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()


def enqueue_statement(msg_id, event_type, data, now, has_url):
    stamp = iso(now)
    payload = dumps({"type": event_type, "timestamp": stamp, "data": data},
                    separators=(",", ":"))
    return (
        "INSERT OR IGNORE INTO outbox (msg_id, event_type, payload, created_at, queued_at, "
        "attempts, next_attempt_at, state) VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
        (msg_id, event_type, payload, stamp, stamp, stamp, "PENDING" if has_url else "HELD"),
    )


def deliver(db, clock, poster, url, key, rng=random.random, stopped=()):
    """One delivery pass. Without a URL every message is HELD and left alone, and so is one
    about a source in `stopped` (ids, SPEC 14) or a post of it, whatever its state."""
    now = clock.now()
    cutoff = iso(now - MAX_AGE)
    if not url:
        db.batch([("UPDATE outbox SET state = 'HELD' WHERE state = 'PENDING'", ())])
        return
    others = _others(stopped)
    db.batch([("UPDATE outbox SET state = 'PENDING', next_attempt_at = ? "
               "WHERE state = 'HELD' AND queued_at > ?" + others, (iso(now), cutoff, *stopped))])
    due = db.query(
        "SELECT msg_id, payload, attempts, queued_at FROM outbox WHERE state = 'PENDING' "
        f"AND next_attempt_at <= ?{others} ORDER BY created_at, msg_id", (iso(now), *stopped))
    for index, row in enumerate(due):
        body = row["payload"].encode("utf-8")
        stamp = int(clock.now().timestamp())
        headers = {
            "Content-Type": "application/json",
            "webhook-id": row["msg_id"],
            "webhook-timestamp": str(stamp),
            "webhook-signature": sign(key, row["msg_id"], stamp, body),
        }
        unreachable = False
        try:
            status = poster.post(url, headers, body)[0]
            outcome = str(status)
        except Exception as exc:   # the Poster raises only on a network error or timeout
            status, outcome, unreachable = 0, type(exc).__name__, True
        attempts = row["attempts"] + 1
        if 200 <= status < 300:
            db.batch([("UPDATE outbox SET state = 'DELIVERED', attempts = ?, last_status = ? "
                       "WHERE msg_id = ?", (attempts, outcome, row["msg_id"]))])
            continue
        delay = BACKOFF_S[min(attempts, len(BACKOFF_S)) - 1] * (0.8 + 0.4 * rng())
        log.warning("delivery of %s failed: %s", safe(row["msg_id"]), safe(outcome))
        # Too old only counts after a failed attempt: a message may have aged while nothing
        # could be sent (an unusable secret, or this machine was off).
        state = "DEAD" if row["queued_at"] <= cutoff else "PENDING"
        db.batch([("UPDATE outbox SET state = ?, attempts = ?, last_status = ?, "
                   "next_attempt_at = ? WHERE msg_id = ?",
                   (state, attempts, outcome, iso(now + timedelta(seconds=delay)),
                    row["msg_id"]))])
        if unreachable:
            # SPEC 12.1: a receiver that is down must not hold the run lock for a timeout
            # per message. The rest stay due, with no attempt counted, for the next run.
            # An HTTP error status means the receiver answered, so the pass goes on.
            left = len(due) - index - 1
            if left:
                log.warning("webhook receiver unreachable; %d due message(s) left for the next "
                            "run", left)
            break


def _others(stopped):
    """SQL that leaves out messages about a source in `stopped` or a post of it. Every message
    names its page; instr() is 1 for the source's own id and "<its id>.<post>"."""
    page = "json_extract(payload, '$.data.page_id')"
    return f" AND instr({page} || '.', ? || '.') <> 1" * len(stopped)


def _selection(since, change_id):
    """The WHERE clause and argument that pick the messages of one replay."""
    if change_id is not None:
        return "msg_id = ?", "msg_" + change_id
    return "created_at >= ?", iso(parse_iso(since))


def undelivered(db, since=None, change_id=None, stopped=()):
    """Messages that still need sending after a replay: the replayed ones that are not
    DELIVERED (a pass that stops at a network error leaves the rest untouched, with no
    attempt counted), plus any DEAD message or PENDING message that has failed before."""
    where, arg = _selection(since, change_id)
    return db.query(
        f"SELECT COUNT(*) AS n FROM outbox WHERE (({where} AND state <> 'DELIVERED') "
        "OR state = 'DEAD' OR (state = 'PENDING' AND attempts > 0))" + _others(stopped),
        (arg, *stopped))[0]["n"]


def requeue(db, clock, since=None, change_id=None, stopped=()):
    """Mark messages for re-sending under their original msg_id; returns the count."""
    where, arg = _selection(since, change_id)
    where, args = where + _others(stopped), (arg, *stopped)
    count = db.query(f"SELECT COUNT(*) AS n FROM outbox WHERE {where}", args)[0]["n"]
    stamp = iso(clock.now())
    db.batch([(f"UPDATE outbox SET state = 'PENDING', attempts = 0, queued_at = ?, "
               f"next_attempt_at = ? WHERE {where}", (stamp, stamp, *args))])
    return count


def counts(db, stopped=()):
    found = {"HELD": 0, "PENDING": 0, "DELIVERED": 0, "DEAD": 0}
    for row in db.query("SELECT state, COUNT(*) AS n FROM outbox WHERE 1" + _others(stopped)
                        + " GROUP BY state", tuple(stopped)):
        found[row["state"]] = row["n"]
    return found
