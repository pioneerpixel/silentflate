"""Deterministic JSON export and publishing by git commit (SPEC section 12.3)."""

import json
import os
import re
import subprocess
from datetime import date, timedelta
from pathlib import Path, PurePosixPath
from typing import Protocol
from urllib.parse import quote

from . import posts
from .archive import value_links
from .canon import value_from_canonical
from .clock import iso, parse_iso
from .diff import numeric_direction
from .model import boundary_dates, local_date, segment_on, zone
from .records import carried_values, change_from_row, change_record, last_read_at
from .textsafe import dumps

FILES = ("changes.json", "deadlines.json")
WINDOW_DAYS = 90
FRAGMENT_WORDS = 8   # words of a notice quoted in a text-fragment link


class PublishError(Exception):
    pass


class Publisher(Protocol):
    def publish(self, files: dict) -> None:
        """files: {name: bytes}. Raises PublishError."""


def _render(document):
    return (dumps(document, indent=2) + "\n").encode("utf-8")


# -- rendering (pure) --------------------------------------------------------

def _oldest(value, now, resolve):
    """(today, first day still exported), both in the value's zone."""
    today = local_date(value.tz, now, resolve)
    return today, (date.fromisoformat(today) - timedelta(days=WINDOW_DAYS)).isoformat()


def _fragment(text):
    """A text-fragment directive (`:~:text=`) for the start of a notice, so a browser
    scrolls to and highlights it; browsers without support open the page as usual.

    The words must be on the page as such, so they stop at "; " (rule files put it for a
    line break) and before a quote mark (stored straight, often curly on the page). None
    when nothing is left."""
    words = re.sub(r"[`*_\[\]]", "", text.split("; ")[0]).split()[:FRAGMENT_WORDS]
    quoted = next((i for i, word in enumerate(words) if re.search("['\"]", word)), len(words))
    words = words[:quoted]
    if not words:
        return None
    return ":~:text=" + quote(" ".join(words), safe="").replace("-", "%2D")


def source_of(page, value, text, found):
    """Where a value is stated: {url, heading, cells}. `found` is the rule file's
    sources() for the page (SPEC 12.3); the longest key prefix that matches wins."""
    match = max((p for p in found if value.key == p or value.key.startswith(p + "/")),
                key=len, default=None)
    if match is not None:
        row = found[match]
        anchor = row.get("anchor")
        return {"url": page.url + ("#" + anchor if anchor else ""),
                "heading": row.get("heading"), "cells": row.get("cells")}
    fragment = _fragment(text) if value.kind == "text" and text else None
    if fragment:
        return {"url": page.url + "#" + fragment, "heading": None, "cells": None}
    return {"url": page.url, "heading": None, "cells": None}


def _item(page, value, day, before, after, status, evidence, found=None, tiers=None):
    old = before.value if before else None
    new = after.value if after else None
    numeric = value.kind in ("price", "limit")
    return {
        "id": f"{page.id}:{value.key}:{day}",
        "vendor": page.vendor,
        "page_id": page.id,
        "source_url": page.url,
        "key": value.key,
        "label": value.label,
        "kind": value.kind,
        "unit": value.unit,
        "currency": value.currency,
        "before": old,
        "after": new,
        "direction": numeric_direction(old, new) if numeric else None,
        "effective_date": day,
        "tz": value.tz,
        "boundary_basis": value.tz or "UTC",
        "status": status,
        "evidence": evidence,
        "source": source_of(page, value, new or old, found or {}),
        "tiers": tiers(page, value.key) if tiers else {},
    }


def deadline_items(page, values, evidence, archive_urls, now, resolve=zone, found=None,
                   tiers=None):
    """One item per value per segment boundary no older than 90 days."""
    items = []
    for key, value in values.items():
        today, oldest = _oldest(value, now, resolve)
        for day in boundary_dates(value):
            if day < oldest:
                continue
            eve = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
            items.append(_item(
                page, value, day, segment_on(value, eve), segment_on(value, day),
                "upcoming" if day > today else "in_effect",
                {**evidence, "archive_url": archive_urls.get(key)}, found, tiers))
    return items


def record_items(page, records, now, resolve=zone, found=None, tiers=None):
    """Items for boundaries already crossed, from `cause: schedule` changes, so that a
    deadline stays after the vendor removes the old line. `records` is [(Change,
    evidence)], oldest first."""
    items = {}
    for change, evidence in records:
        value = change.after or change.before   # none after an early end (SPEC 10.2 rule 3a)
        day = local_date(value.tz, parse_iso(change.effective_at), resolve)
        if day < _oldest(value, now, resolve)[1]:
            continue
        item = _item(page, value, day, change.before_segment, change.after_segment,
                     "in_effect", {**evidence, "archive_url": change.archive_url}, found, tiers)
        items[item["id"]] = item
    return list(items.values())


def merge_items(current, recorded, keys):
    """By id, the baseline winning. A recorded key that the baseline no longer has is
    dropped when a baseline item says the same thing under another key: a rule-file
    edit renamed it."""
    def said(item):
        return tuple(item[f] for f in (
            "effective_date", "label", "before", "after", "unit", "currency"))

    ids = {item["id"] for item in current}
    told = {said(item) for item in current}
    return current + [item for item in recorded if item["id"] not in ids
                      and (item["key"] in keys or said(item) not in told)]


def render_deadlines(items, as_of, pages=()):
    ordered = sorted(items, key=lambda i: (i["effective_date"], i["id"]))
    return _render({"schema": "silentflate.deadlines/1", "as_of": as_of, "items": ordered,
                    "pages": list(pages)})


def render_changes(records, as_of):
    ordered = sorted(records, key=lambda r: (r["detected_at"], r["change_id"]))
    return _render({"schema": "silentflate.changes/1", "as_of": as_of, "changes": ordered})


# -- reading the database ----------------------------------------------------

def _schedule_records(db, page_id):
    rows = db.query(
        "SELECT c.*, f.requested_at AS fetched_at FROM changes c "
        "JOIN snapshots s ON s.snapshot_id = c.after_snapshot_id "
        "JOIN fetches f ON f.fetch_id = s.fetch_id "
        "WHERE c.page_id = ? AND c.cause = 'schedule' ORDER BY c.detected_at, c.change_id",
        (page_id,))
    return [(change_from_row(row), {"raw_sha256": row["after_raw_sha256"],
                                    "fetched_at": row["fetched_at"]}) for row in rows]


def page_status(db, page):
    """Whether the page can be read, or None before its first run. The status is the one
    that was alerted (SPEC 11.4), so a single failed fetch does not change the file, and
    `last_read_at` is null while the page is read, since it would change on every run."""
    rows = db.query("SELECT alerted_status FROM page_state WHERE page_id = ?", (page.id,))
    if not rows:
        return None
    status = rows[0]["alerted_status"] or "OK"
    return {"page_id": page.id, "vendor": page.vendor, "source_url": page.url, "status": status,
            "last_read_at": None if status == "OK" else last_read_at(db, page.id)}


def _fetched_at(db, snapshot_id):
    rows = db.query("SELECT f.requested_at FROM snapshots s JOIN fetches f ON "
                    "f.fetch_id = s.fetch_id WHERE s.snapshot_id = ?", (snapshot_id,))
    return rows[0]["requested_at"] if rows else None


def _all_pages(db, config, now):
    """(pages that can give deadlines, pages whose status is published, every page). Posts of
    a feed (SPEC 7.5) count only while they matter, since a feed adds some every week."""
    if not config.feeds:
        return config.pages, config.pages, config.pages
    # Two days more than the window, for time zones.
    since = (now - timedelta(days=WINDOW_DAYS + 2)).date().isoformat()
    unread = [page for page in posts.active(db, config)
              if page_status(db, page)["status"] != "OK"]
    return ([*config.pages, *posts.exported(db, config, since)],
            [*config.pages, *config.feeds, *unread],
            [*config.pages, *posts.known(db, config)])


def build_files(db, pages, now, resolve=zone, sources=None, tiers=None, listed=None, known=None):
    """`sources(page)` gives the rule file's sources() for the page's baseline body, or {};
    `tiers(page, key)` its tiers(key). `listed` are the pages whose status is published and
    `known` those that changes can belong to, both `pages` when left out."""
    stamps = [
        row["at"] for row in db.query(
            "SELECT MAX(created_at) AS at FROM snapshots UNION ALL "
            "SELECT MAX(detected_at) AS at FROM changes")
        if row["at"]
    ]
    as_of = max(stamps) if stamps else None
    items = []
    for page in pages:
        base = db.query(
            "SELECT s.snapshot_id, s.raw_sha256, f.requested_at FROM page_state p "
            "JOIN snapshots s ON s.snapshot_id = p.baseline_snapshot_id "
            "JOIN fetches f ON f.fetch_id = s.fetch_id WHERE p.page_id = ?", (page.id,))
        if not base:
            continue
        values = {
            row["key"]: value_from_canonical(row["key"], row["canonical"], row["label"])
            for row in db.query(
                "SELECT key, canonical, label FROM snapshot_values "
                "WHERE snapshot_id = ? AND masked = 0 ORDER BY key", (base[0]["snapshot_id"],))
        }
        archived = value_links(db, page.id, values)
        evidence = {"raw_sha256": base[0]["raw_sha256"], "fetched_at": base[0]["requested_at"]}
        found = sources(page) if sources else {}
        carried = carried_values(db, page.id, values, resolve)
        current = deadline_items(page, {k: v for k, v in values.items() if k not in carried},
                                 evidence, archived, now, resolve, found, tiers)
        for key, held in sorted(carried.items()):
            # An early tidy (SPEC 10.3): the deadline it pulled forward, and any before it,
            # cite the snapshot that stated them.
            stated = {"raw_sha256": held.raw_sha256,
                      "fetched_at": _fetched_at(db, held.snapshot_id),
                      "archive_url": value_links(db, page.id, {key: held.source}).get(key)}
            current += [
                {**item, "evidence": {**item["evidence"], **stated}}
                if item["effective_date"] <= held.day else item
                for item in deadline_items(page, {key: held.value}, evidence, archived, now,
                                           resolve, found, tiers)]
        items += merge_items(
            current,
            record_items(page, _schedule_records(db, page.id), now, resolve, found, tiers),
            values.keys())
    by_id = {page.id: page for page in (pages if known is None else known)}

    def record(row):
        change, page = change_from_row(row), by_id.get(row["page_id"])
        return change_record(change, tiers(page, change.key) if tiers and page else None,
                             row["url"])

    records = [record(row) for row in db.query(
        "SELECT c.*, p.url FROM changes c JOIN pages p ON p.page_id = c.page_id")]
    return {
        "changes.json": render_changes(records, as_of),
        "deadlines.json": render_deadlines(
            items, as_of, filter(None, (
                page_status(db, page) for page in (pages if listed is None else listed)))),
    }


def write_if_changed(export_dir, files):
    """Rewrite a file only when its bytes differ; returns the changed names."""
    export_dir = Path(export_dir)
    export_dir.mkdir(parents=True, exist_ok=True)
    changed = []
    for name, data in sorted(files.items()):
        target = export_dir / name
        if target.exists() and target.read_bytes() == data:
            continue
        temp = export_dir / (name + ".tmp")
        temp.write_bytes(data)
        os.replace(temp, target)
        changed.append(name)
    return changed


# -- git ---------------------------------------------------------------------

def _change_ids(data):
    try:
        return {c["change_id"] for c in json.loads(data)["changes"]}
    except (ValueError, KeyError, TypeError):
        return set()


class GitPublisher:
    """Commits the two export files into a local clone and pushes. Never forces."""

    def __init__(self, repo_path, target_dir, branch, author):
        self.repo = Path(repo_path)
        self.target = PurePosixPath(target_dir)
        self.branch = branch
        self.author = author

    def _git(self, *args, check=True):
        name, _, email = self.author.partition(" <")
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0",
               "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email.rstrip(">")}
        try:
            done = subprocess.run(["git", "-C", str(self.repo), *args], env=env, timeout=120,
                                  capture_output=True, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PublishError(f"git {args[0]}: {type(exc).__name__}") from None
        if check and done.returncode:
            raise PublishError(f"git {args[0]} failed: "
                               + done.stderr.decode("utf-8", errors="replace").strip()[-500:])
        return done

    def _drop_stale_exports(self):
        """After a failed push, a remote that has since moved blocks the fast-forward.
        Drop the unpushed commits only if every one is our own export; publish()
        then writes the files again. Anything else is left for a person."""
        self._git("fetch")
        ahead = self._git("rev-list", "@{u}..HEAD").stdout.decode().split()
        behind = self._git("rev-list", "HEAD..@{u}").stdout.strip()
        if ahead and behind and all(self._is_export(commit) for commit in ahead):
            self._git("reset", "--keep", "@{u}")   # keeps uncommitted work

    def _is_export(self, commit):
        parents, author, subject = self._git(
            "log", "-1", "--format=%P%x00%an <%ae>%x00%s", commit,
        ).stdout.decode("utf-8", errors="replace").rstrip("\n").split("\0")
        paths = self._git("diff-tree", "--no-commit-id", "--name-only", "-r", "-z",
                          commit).stdout.decode("utf-8", errors="replace").split("\0")
        paths = {p for p in paths if p}
        return (len(parents.split()) == 1 and author == self.author
                and subject.startswith("silentflate: update deadlines (")
                and bool(paths) and paths <= {str(self.target / name) for name in FILES})

    def publish(self, files):
        head = self._git("rev-parse", "--abbrev-ref", "HEAD").stdout.decode().strip()
        if head != self.branch:
            raise PublishError("the clone is not on the configured branch")
        self._drop_stale_exports()
        self._git("pull", "--ff-only")
        directory = self.repo / self.target
        directory.mkdir(parents=True, exist_ok=True)
        changes = directory / "changes.json"
        known = _change_ids(changes.read_bytes()) if changes.exists() else set()
        new = len(_change_ids(files["changes.json"]) - known)
        paths = []
        for name in FILES:
            (directory / name).write_bytes(files[name])
            paths.append(str(self.target / name))
        self._git("add", "--", *paths)
        if self._git("diff", "--cached", "--quiet", "--", *paths, check=False).returncode:
            self._git("commit", f"--author={self.author}",
                      "-m", f"silentflate: update deadlines ({new} new changes)", "--", *paths)
        self._git("push")   # also sends a commit whose earlier push failed


def run_export(db, config, clock, publisher, publish=True, resolve=zone, sources=None,
               tiers=None):
    """Write the files; publish while a change has not yet reached the site repo."""
    pages, listed, known = _all_pages(db, config, clock.now())
    files = build_files(db, pages, clock.now(), resolve, sources, tiers, listed, known)
    changed = write_if_changed(config.export_dir, files)
    marker = Path(config.data_dir) / "publish.pending"
    if changed:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(iso(clock.now()), encoding="ascii")
    if publish and publisher and marker.exists():
        publisher.publish(files)
        marker.unlink()
    return changed
