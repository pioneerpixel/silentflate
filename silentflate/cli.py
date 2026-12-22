"""Command line interface (SPEC section 13). Exit codes: 0 OK, 1 attention, 2 usage."""

import argparse
import logging
import sqlite3
import sys
from urllib.parse import urlsplit

from . import config as config_module
from . import archive, notify, pipeline, posts
from .clock import SystemClock, SystemSleeper, parse_iso
from .config import ACTIVE
from .db import Database
from .export import GitPublisher, PublishError, run_export
from .fetch import UrllibFetcher
from .rawstore import FileRawStore
from .records import dropped_carries, last_read_at, load_value
from .robots import Robots
from .textsafe import SafeFormatter, safe

EXIT_OK, EXIT_ATTENTION, EXIT_USAGE = 0, 1, 2


def _parser():
    parser = argparse.ArgumentParser(prog="silentflate", description="Watch values on pages.")
    parser.add_argument("--config", default="silentflate.toml")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="run the pipeline")
    run.add_argument("--watch-only", action="store_true")
    run.add_argument("--page")
    run.add_argument("--no-publish", action="store_true")
    commands.add_parser("status", help="show page state and the outbox")
    commands.add_parser("search", help="full-text search over changes").add_argument("query")
    replay = commands.add_parser("replay", help="re-send webhooks")
    which = replay.add_mutually_exclusive_group(required=True)
    which.add_argument("--since")
    which.add_argument("--change")
    export = commands.add_parser("export", help="rebuild the export files")
    export.add_argument("--no-publish", action="store_true")
    commands.add_parser("verify", help="re-check stored data").add_argument("--page")
    commands.add_parser("robots-check", help="explain a robots.txt decision").add_argument("url")
    return parser


def build_deps(config, overrides):
    parts = dict(overrides)
    parts.setdefault("db", None)
    if parts["db"] is None:
        parts["db"] = Database(config.data_dir / "silentflate.db")
    parts.setdefault("rawstore", FileRawStore(config.data_dir / "raw"))
    parts.setdefault("fetcher", UrllibFetcher())
    parts.setdefault("clock", SystemClock())
    parts.setdefault("sleeper", SystemSleeper())
    parts.setdefault("poster", notify.UrllibPoster())
    if "publisher" not in parts:
        git = config.git
        parts["publisher"] = GitPublisher(
            git.repo_path, git.target_dir, git.branch, git.author) if git.enabled else None
    return pipeline.Deps(config, **parts)


def _setup_logging():
    logger = logging.getLogger("silentflate")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(SafeFormatter("%(levelname)s %(name)s: %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)


def _usage(message):
    print(safe(message), file=sys.stderr)
    return EXIT_USAGE


def _stopped(deps, source):
    """For a source that is not read (SPEC 14): its state and when it was last read."""
    if source.state == ACTIVE:
        return ""
    return f" ({source.state}, last checked {last_read_at(deps.db, source.id) or 'never'})"


def _status(deps, args):
    now = deps.clock.now()
    for page in deps.config.pages:
        state = pipeline.page_state(deps.db, page.id)
        if not state:
            print(f"{safe(page.id)}: never run{_stopped(deps, page)}")
            continue
        print(f"{safe(page.id)}: {state['status']}{_stopped(deps, page)}")
        fetch = deps.db.query(
            "SELECT requested_at, status_code, outcome FROM fetches WHERE page_id = ? "
            "ORDER BY fetch_id DESC LIMIT 1", (page.id,))
        if fetch:
            last = fetch[0]
            print(f"  last fetch: {last['requested_at']} HTTP {last['status_code']} "
                  f"{safe(last['outcome'])}")
        # The age is the baseline body's, from its fetch row: a rebaseline snapshot (an
        # EXTRACTOR_VERSION bump) is created later than the body it stands for (SPEC 9.2).
        snapshot = deps.db.query(
            "SELECT s.created_at, s.reason, f.requested_at FROM snapshots s "
            "LEFT JOIN fetches f ON f.fetch_id = s.fetch_id WHERE s.snapshot_id = ?",
            (state["baseline_snapshot_id"],))
        if snapshot:
            base = snapshot[0]
            if base["requested_at"]:
                age = now - parse_iso(base["requested_at"])
                body = (f"body fetched {base['requested_at']} "
                        f"({int(age.total_seconds() // 3600)} h old)")
            else:
                body = "body fetch row missing"
            print(f"  baseline: {body}; {safe(base['reason'])} snapshot {base['created_at']}")
        else:
            print("  baseline: none")
        baseline = pipeline.load_snapshot(deps.db, state["baseline_snapshot_id"])
        dropped = dropped_carries(deps.db, page.id, baseline.values, now,
                                  deps.resolve) if baseline else {}
        for key, day in sorted(dropped.items()):
            print(f"  warning: a rule-file update dropped the early tidy of {safe(key)}; its "
                  f"boundary on {day} will not alert")
        if state["status"] != "OK":
            kind = {"BROKEN": "EXTRACTOR_BROKEN", "BLOCKED": "BLOCKED_BY_ROBOTS",
                    "DEGRADED": "SOURCE_DEGRADED"}[state["status"]]
            rows = deps.db.query(
                "SELECT at FROM incidents WHERE page_id = ? AND kind = ? "
                "ORDER BY at DESC LIMIT 1", (page.id, kind))
            since = rows[0]["at"] if rows else "not yet alerted"
            print(f"  open incident: {kind} ({since})")
    for feed in deps.config.feeds:
        state = pipeline.page_state(deps.db, feed.id)
        if not state:
            print(f"{safe(feed.id)}: never run{_stopped(deps, feed)}")
            continue
        found = posts.summary(deps.db, feed)
        print(f"{safe(feed.id)}: {state['status']}; {found['listed']} posts listed, "
              f"{found['known']} known, {found['unread']} to read{_stopped(deps, feed)}")
    for post in posts.active(deps.db, deps.config):
        state = pipeline.page_state(deps.db, post.id)
        if state["status"] != "OK":
            print(f"  {safe(post.id)}: {state['status']} {safe(post.url)}")
    counts = notify.counts(deps.db)
    print(f"outbox: held {counts['HELD']}, pending {counts['PENDING']}, dead {counts['DEAD']}")
    copies = archive.counts(deps.db)
    print(f"public copies: linked {copies['LINKED']}, waiting {copies['WAITING']}, "
          f"gave up {copies['GAVE_UP']}")
    return EXIT_OK


def _search(deps, args):
    sql = ("SELECT c.change_id, c.detected_at, c.page_id, c.key, c.label, c.before_json, "
           "c.after_json FROM changes_fts JOIN changes c ON c.change_id = changes_fts.change_id "
           "WHERE changes_fts MATCH ? ORDER BY c.detected_at, c.change_id")
    try:
        rows = deps.db.query(sql, (args.query,))
    except sqlite3.OperationalError:   # not FTS5 syntax: search it as a phrase
        rows = deps.db.query(sql, ('"' + args.query.replace('"', '""') + '"',))

    def shown(text):
        value = load_value(text)
        return " | ".join(s.value for s in value.timeline) if value else "-"

    for row in rows:
        print(safe(f"{row['detected_at']} {row['page_id']} {row['key']} {row['label']} "
                   f"{shown(row['before_json'])} -> {shown(row['after_json'])} "
                   f"[{row['change_id']}]"))
    print(f"{len(rows)} change(s)")
    return EXIT_OK


def _replay(deps, args):
    if not deps.config.webhook_url:
        return _usage("no webhook URL is configured")
    if args.since is not None:
        try:
            parse_iso(args.since)
        except ValueError:
            return _usage("--since must be an ISO-8601 time")
    with pipeline.run_lock(deps.config.data_dir / "run.lock") as locked:
        if not locked:
            print("another run holds the lock; try again", file=sys.stderr)
            return EXIT_ATTENTION
        run_id = pipeline.start_run(deps, "replay")
        stopped = pipeline.stopped_ids(deps.config)
        count = notify.requeue(deps.db, deps.clock, since=args.since, change_id=args.change,
                               stopped=stopped)
        try:
            pipeline.send_outbox(deps)
        except (OSError, ValueError) as exc:
            print(f"cannot send: {safe(exc)}", file=sys.stderr)
            pipeline.finish_run(deps, run_id, EXIT_USAGE)
            return EXIT_USAGE
        unsent = notify.undelivered(deps.db, since=args.since, change_id=args.change,
                                    stopped=stopped)
        code = EXIT_ATTENTION if unsent or (args.change and not count) else EXIT_OK
        pipeline.finish_run(deps, run_id, code)
    print(f"replayed {count} message(s), {unsent} not delivered")
    return code


def _export(deps, args):
    with pipeline.run_lock(deps.config.data_dir / "run.lock") as locked:
        if not locked:
            print("another run holds the lock; try again", file=sys.stderr)
            return EXIT_ATTENTION
        try:
            changed = run_export(deps.db, deps.config, deps.clock, deps.publisher,
                                 deps.config.git.enabled and not args.no_publish, deps.resolve,
                                 pipeline.page_sources(deps),
                                 lambda page, key: pipeline.key_tiers(deps, page, key),
                                 lambda page: pipeline.page_credits(deps, page))
        except PublishError as exc:
            print(f"publish failed: {safe(exc)}", file=sys.stderr)
            return EXIT_ATTENTION
    print(f"changed: {', '.join(changed) or 'nothing'}")
    return EXIT_OK


def _verify(deps, args):
    problems, notes = pipeline.verify(deps, args.page)
    for note in notes:
        print(safe(note))
    for problem in problems:
        print("FAIL " + safe(problem))
    print(f"verify: {len(problems)} problem(s)")
    return EXIT_ATTENTION if problems else EXIT_OK


def _robots_check(deps, args):
    parts = urlsplit(args.url)
    if parts.scheme != "https" or not parts.hostname:
        return _usage("robots-check needs an https URL")
    for source in deps.config.pages + deps.config.feeds:
        if source.state != ACTIVE and urlsplit(source.url).hostname == parts.hostname:
            return _usage(f"{source.id} is {source.state}: nothing is asked of {parts.hostname}")
    allowed, group, rule, status = Robots(deps.fetcher, deps.db, deps.clock).explain(args.url)
    print(f"robots.txt status: {status or 'unreachable'}")
    print(f"group: {safe(group) if group else '-'}")
    print(f"rule: {safe(rule) if rule else '-'}")
    print("allowed" if allowed else "disallowed")
    return EXIT_OK if allowed else EXIT_ATTENTION


def _run(deps, args):
    return pipeline.run(deps, args.watch_only, args.page, not args.no_publish)


COMMANDS = {
    "run": _run, "status": _status, "search": _search, "replay": _replay,
    "export": _export, "verify": _verify, "robots-check": _robots_check,
}


def main(argv=None, **overrides):
    """`overrides` replaces adapters (fetcher, clock, ...), for tests."""
    _setup_logging()
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return exc.code
    try:
        config = config_module.load(args.config)
    except config_module.ConfigError as exc:
        return _usage(f"config error: {exc}")
    page = getattr(args, "page", None)
    if page and page not in {p.id for p in config.pages + config.feeds}:
        return _usage(f"unknown page: {page}")
    deps = build_deps(config, overrides)
    try:
        return COMMANDS[args.command](deps, args)
    finally:
        if "db" not in overrides:
            deps.db.close()
