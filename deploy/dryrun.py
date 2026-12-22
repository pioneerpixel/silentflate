"""Step a copy of the database across future dates.

    .venv/bin/python deploy/dryrun.py [--config silentflate.toml] [instant ...]

The database and raw bodies are copied to a temporary folder. Each page is answered with
the body its baseline was taken from, so only scheduled changes can appear. Nothing is
fetched, sent, archived or published. The real database is only read: SQLite keeps its usual
-wal and -shm files next to it while the copy is made, and removes them on close unless a
real run has the database open (then they are that run's).

Each step prints every new change with its label and values, and checks them against the
changes the baseline timelines predict (with the segments an early tidy left in force put
back, SPEC 10.3). That prediction uses only the model's effective-value functions, not the
pipeline's crossing and labelling code, so a fault there shows up as a difference. Any difference, a failed run or a verify problem gives exit 1.
"""

import argparse
import dataclasses
import json
import shutil
import sqlite3
import sys
import tempfile
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from silentflate import cli, config as config_module, pipeline, posts   # noqa: E402
from silentflate.clock import iso, parse_iso   # noqa: E402
from silentflate.db import Database   # noqa: E402
from silentflate.model import (   # noqa: E402
    FetchResult, boundary_dates, boundary_instant, effective_value,
)
from silentflate.rawstore import FileRawStore   # noqa: E402
from silentflate.records import carried_values, dropped_carries   # noqa: E402
from silentflate.textsafe import safe   # noqa: E402

# 2027-03-01 08:00Z is the end of the OpenAI promotion (2027-02-28, Pacific time), the one
# boundary on the pages that is not read in UTC.
INSTANTS = ("2026-12-31T00:00:00Z", "2027-01-01T00:00:00Z", "2027-01-01T12:00:00Z",
            "2027-01-02T12:00:00Z", "2027-01-12T12:00:00Z", "2027-01-13T12:00:00Z",
            "2027-03-01T07:00:00Z", "2027-03-01T09:00:00Z")
SHOWN = 40   # characters of a value printed


class Clock:
    def now(self):
        return self.moment


class Sleeper:
    def sleep(self, seconds):
        pass


class Poster:
    def post(self, url, headers, body):
        raise RuntimeError("the dry run sends nothing")


class Replay:
    """Answers each page URL with a stored body, and every robots.txt with 404."""

    def __init__(self, bodies):
        self.bodies = bodies

    def get(self, url, headers):
        if url not in self.bodies:
            return FetchResult(url, 404)
        return FetchResult(url, 200, {"content-type": "text/html; charset=utf-8"},
                           self.bodies[url])


def expected_label(value, before, after):
    """SPEC 10.2 rules 3-5 for one value whose effective value moved, written out again."""
    try:
        old, new = Decimal(before), Decimal(after)
    except (TypeError, InvalidOperation):
        old = new = None
    if old is not None and old.is_finite() and new.is_finite() and old != new:
        if value.kind == "price":
            return "PRICE_INCREASE" if new > old else "PRICE_DECREASE"
        if value.kind == "limit":
            return "LIMIT_CHANGE"
    return "VALUE_CHANGED"


def expected_changes(baseline, since, until, resolve):
    """{key: (effective_at, label, before, after)} for the values whose effective value at
    `until` differs from the one at `since`. effective_at is the last boundary in between
    where the value moves to the one that applies at `until`."""
    found = {}
    for key, value in baseline.values.items():
        if key in baseline.masked:
            continue
        before = effective_value(value, since, resolve)
        after = effective_value(value, until, resolve)
        if before == after:
            continue
        moments = [boundary_instant(day, value.tz, resolve) for day in boundary_dates(value)]
        moments = [m for m in moments if since < m <= until
                   and effective_value(value, m - timedelta(seconds=1), resolve)
                   != effective_value(value, m, resolve) == after]
        effective = iso(max(moments)) if moments else None
        found[key] = (effective, expected_label(value, before, after), before, after)
    return found


def _segment_value(text):
    return json.loads(text)["value"] if text else None


def _shown(value):
    if value is None:
        return "-"
    text = safe(value)
    return text if len(text) <= SHOWN else text[:SHOWN - 3] + "..."


def check_step(db, pages, last, new, resolve):
    """Print the step's changes per page and return the differences from the prediction.
    `last` holds each page's last_evaluated_at before the step."""
    differences = []
    for page in pages:
        produced = {row["key"]: row for row in new if row["page_id"] == page.id}
        state = pipeline.page_state(db, page.id)
        baseline = state and pipeline.load_snapshot(db, state["baseline_snapshot_id"])
        if baseline:
            held = carried_values(db, page.id, baseline.values, resolve)
            # Values an early end removed stay in force until their boundary too.
            baseline = dataclasses.replace(baseline, values={
                **baseline.values, **{key: carried.value for key, carried in held.items()}})
        expected = {}
        if baseline and last.get(page.id) and state["last_evaluated_at"]:
            expected = expected_changes(baseline, parse_iso(last[page.id]),
                                        parse_iso(state["last_evaluated_at"]), resolve)
        for key, row in sorted(produced.items()):
            before = _segment_value(row["before_segment_json"])
            after = _segment_value(row["after_segment_json"])
            print(f"  {page.id} {row['cause']} {row['label']} {safe(key)}: "
                  f"{_shown(before)} -> {_shown(after)} (effective {row['effective_at']})")
            if row["cause"] != "schedule":
                differences.append(f"{page.id} {safe(key)}: unexpected {row['cause']} change")
                continue
            want = expected.get(key)
            got = (row["effective_at"], row["label"], before, after)
            if want is None:
                differences.append(f"{page.id} {safe(key)}: not predicted by the baseline")
            elif got != want:
                differences.append(
                    f"{page.id} {safe(key)}: recorded {_shown(got)}, predicted {_shown(want)}")
        for key in sorted(expected.keys() - produced.keys()):
            effective, label = expected[key][:2]
            differences.append(f"{page.id} {safe(key)}: missing {label} effective {effective}")
    return differences


def main(argv=None, resolve=None):
    """`resolve` replaces the time zone lookup, for tests."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default="silentflate.toml")
    parser.add_argument("instants", nargs="*", default=list(INSTANTS))
    args = parser.parse_args(argv)
    cli._setup_logging()
    try:
        real = config_module.load(args.config)
    except config_module.ConfigError as exc:
        print(f"config error: {safe(exc)}", file=sys.stderr)
        return 2
    source = real.data_dir / "silentflate.db"
    if not source.is_file():
        print(f"no database at {source}; do a live run first", file=sys.stderr)
        return 2
    failed = False
    with tempfile.TemporaryDirectory(prefix="silentflate-dryrun-") as temp:
        temp = Path(temp)
        data = temp / "data"
        data.mkdir()
        # Not mode=ro: a read-only connection cannot remove the -wal and -shm files it
        # creates, so they would stay in the real data folder. query_only refuses writes.
        original = sqlite3.connect(source.resolve().as_uri(), uri=True)
        original.execute("PRAGMA query_only=ON")
        copy = sqlite3.connect(data / "silentflate.db")
        original.backup(copy)
        original.close()
        copy.close()
        # A *.tmp file is a raw body being written by a real run; it may vanish mid-copy.
        shutil.copytree(real.data_dir / "raw", data / "raw",
                        ignore=shutil.ignore_patterns("*.tmp"))
        config = dataclasses.replace(
            real, data_dir=data, export_dir=temp / "export", webhook_url="",
            webhook_secret_file="", archive_enabled=False,
            git=config_module.GitExport(), watch_windows=())
        db = Database(data / "silentflate.db")
        # Lists are not read. Their posts that state dates are stepped like pages.
        config = dataclasses.replace(
            config, feeds=(), pages=config.pages + tuple(
                post for post in posts.active(db, config)
                if pipeline.page_state(db, post.id)["baseline_snapshot_id"]))
        # A paused source (SPEC 14) is not evaluated, so its dates do not fire here either.
        pages = [page for page in config.pages if page.state == config_module.ACTIVE]
        try:
            rawstore = FileRawStore(data / "raw")
            bodies = {}
            for page in pages:
                rows = db.query(
                    "SELECT s.raw_sha256 FROM page_state p JOIN snapshots s "
                    "ON s.snapshot_id = p.baseline_snapshot_id WHERE p.page_id = ?", (page.id,))
                if not rows:
                    print(f"{page.id}: no baseline; do a live run first", file=sys.stderr)
                    return 2
                bodies[page.url] = rawstore.get(rows[0]["raw_sha256"])
            clock = Clock()
            overrides = {
                "db": db, "rawstore": rawstore, "fetcher": Replay(bodies), "clock": clock,
                "sleeper": Sleeper(), "poster": Poster(), "publisher": None}
            if resolve is not None:
                overrides["resolve"] = resolve
            deps = cli.build_deps(config, overrides)
            seen = {r["change_id"] for r in db.query("SELECT change_id FROM changes")}
            differences = []
            for page in pages:
                state = pipeline.page_state(db, page.id)
                if state["last_evaluated_at"]:
                    values = pipeline.load_snapshot(db, state["baseline_snapshot_id"]).values
                    differences += [
                        f"{page.id} {safe(key)}: a rule-file update dropped its early tidy; "
                        f"the boundary on {day} will not alert"
                        for key, day in sorted(dropped_carries(
                            db, page.id, values, parse_iso(state["last_evaluated_at"]),
                            deps.resolve).items())]
            for difference in differences:
                print(f"DIFFERENCE {difference}")
            for instant in args.instants:
                clock.moment = parse_iso(instant)
                last = {p.id: (pipeline.page_state(db, p.id) or {}).get("last_evaluated_at")
                        for p in pages}
                stale = [page_id for page_id, at in last.items()
                         if at and parse_iso(at) >= clock.moment]
                if stale:
                    print(f"warning: {instant} is not after the last evaluation of "
                          f"{', '.join(stale)}; nothing can fire there", file=sys.stderr)
                code = pipeline.run(deps, publish=False)
                failed = failed or code != 0
                new = [r for r in db.query(
                    "SELECT * FROM changes ORDER BY page_id, effective_at, key")
                    if r["change_id"] not in seen]
                seen.update(r["change_id"] for r in new)
                print(f"\n== {instant}: exit {code}, {len(new)} new change(s)")
                step = check_step(db, pages, last, new, deps.resolve)
                for difference in step:
                    print(f"  DIFFERENCE {difference}")
                differences += step
            print()
            cli._status(deps, args)
            problems, _ = pipeline.verify(deps)
            print(f"verify: {len(problems)} problem(s)")
            for problem in problems[:20]:
                print(f"  {problem}")
            print(f"differences from the baseline timelines: {len(differences)}")
            failed = failed or bool(problems) or bool(differences)
        finally:
            db.close()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
