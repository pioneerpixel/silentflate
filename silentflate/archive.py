"""Save Page Now client (SPEC section 12.2). Best effort; it never blocks a run."""

import json
import logging
import os
import re
from urllib.parse import urlencode

from .clock import iso
from .textsafe import safe

log = logging.getLogger("silentflate.archive")

SAVE_URL = "https://web.archive.org/save"
STATUS_URL = "https://web.archive.org/save/status/"
POLLS = 3
POLL_WAIT_S = 10
MAX_RUNS = 3


def _auth(env):
    access, secret = env.get("SILENTFLATE_IA_ACCESS"), env.get("SILENTFLATE_IA_SECRET")
    return {"Authorization": f"LOW {access}:{secret}"} if access and secret else {}


def _json(body):
    data = json.loads(body.decode("utf-8", errors="replace"))
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def request_capture(db, clock, poster, page_url, change_ids, env=None):
    """One capture request for one page, linked to all its new changes."""
    env = os.environ if env is None else env
    job_id, error = None, None
    try:
        status, body = poster.post(
            SAVE_URL,
            {"Accept": "application/json",
             "Content-Type": "application/x-www-form-urlencoded", **_auth(env)},
            urlencode({"url": page_url, "skip_first_archive": "1",
                       "if_not_archived_within": "10m"}).encode(),
        )
        if not 200 <= status < 300:
            error = f"HTTP {status}"
        else:
            job_id = _json(body).get("job_id")
            if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", job_id):
                job_id, error = None, "no job id in the reply"
    except Exception as exc:
        job_id, error = None, type(exc).__name__
    if error:
        log.warning("archive request failed: %s", safe(error))
    stamp = iso(clock.now())
    db.batch([
        ("INSERT OR IGNORE INTO archive_requests (change_id, url, job_id, state, requested_at, "
         "error) VALUES (?, ?, ?, ?, ?, ?)",
         (change_id, page_url, job_id, "PENDING" if job_id else "FAILED", stamp, error))
        for change_id in change_ids
    ])


def poll(db, clock, sleeper, fetcher, env=None):
    """Check every pending job up to 3 times; give up after 3 runs."""
    env = os.environ if env is None else env
    pending = {
        row["job_id"]: row for row in db.query(
            "SELECT job_id, url, runs_checked FROM archive_requests WHERE state = 'PENDING' "
            "ORDER BY requested_at, job_id")
    }
    for attempt in range(POLLS):
        if not pending:
            break
        if attempt:
            sleeper.sleep(POLL_WAIT_S)
        for job_id, row in list(pending.items()):
            try:
                result = fetcher.get(STATUS_URL + job_id,
                                     {"Accept": "application/json", **_auth(env)})
                if result.status != 200:
                    raise ValueError(f"HTTP {result.status}")
                data = _json(result.body)
            except Exception as exc:
                log.warning("archive status check failed: %s", safe(type(exc).__name__))
                continue
            state = data.get("status")
            stamp = str(data.get("timestamp", ""))
            now = iso(clock.now())
            if state == "success" and re.fullmatch(r"\d{14}", stamp):
                # Built from our own page URL; the reply's URL is not trusted.
                archived = f"https://web.archive.org/web/{stamp}/{row['url']}"
                db.batch([
                    ("UPDATE changes SET archive_url = ? WHERE change_id IN "
                     "(SELECT change_id FROM archive_requests WHERE job_id = ?)",
                     (archived, job_id)),
                    ("UPDATE archive_requests SET state = 'SUCCESS', archive_url = ?, "
                     "checked_at = ? WHERE job_id = ?", (archived, now, job_id)),
                ])
                del pending[job_id]
            elif state == "error":
                db.batch([("UPDATE archive_requests SET state = 'FAILED', error = ?, "
                           "checked_at = ? WHERE job_id = ?", ("capture failed", now, job_id))])
                del pending[job_id]
    now = iso(clock.now())
    for job_id, row in pending.items():
        runs = row["runs_checked"] + 1
        db.batch([("UPDATE archive_requests SET state = ?, runs_checked = ?, checked_at = ? "
                   "WHERE job_id = ?",
                   ("GAVE_UP" if runs >= MAX_RUNS else "PENDING", runs, now, job_id))])
