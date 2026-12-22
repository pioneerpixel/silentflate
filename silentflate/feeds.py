"""Runs of feeds and their posts (SPEC section 7.5).

A feed is a page that lists posts. It is read only to find them: a post is fetched when it
is new or its revision changed, and is then a page like any other, with its own baseline."""

from .canon import canonical_json
from .clock import iso
from .diff import label_change
from .extract import ExtractionError
from .fetch import decode_body, is_list
from .merkle import leaf_hash
from .model import Change, boundary_dates, change_id, local_date
from .pipeline import PageRun, page_state, process_page, register_page, _validators
from .posts import active, checked, due, is_news, list_statements, page_of
from .records import READ_OUTCOMES, carried_values

POSTS_PER_RUN = 3        # per feed
PAUSE_S = 5              # before each post
CONFIRM_DELAY_S = 30     # a post is not an A/B test, and several can change at once


class FeedRun(PageRun):
    accept = "application/atom+xml, text/html;q=0.9"
    readable = staticmethod(is_list)
    keeps_every_body = False      # hourly, large and different each time; see _keep

    def _extract(self, attempt):
        result = attempt.result
        if result.status != 200:
            raise ExtractionError(f"HTTP {result.status}")
        body = decode_body(result.body, result.headers.get("content-type"))
        try:
            self.listed = checked(self.page, self.rules, self.rules.posts(body))
        except ExtractionError:
            raise
        except Exception as exc:
            raise ExtractionError(f"{type(exc).__name__}: {exc}") from None

    def _keep(self, attempt):
        if attempt.result.body:
            attempt.raw_sha256 = self.deps.rawstore.put(attempt.result.body)

    def _fetch_page(self):
        first = self._attempt(1, _validators(self.state["etag"], self.state["last_modified"]))
        if first.kind == "blocked":
            first.outcome = "BLOCKED"
            self.blocked(first.result.final_url)
        elif first.kind == "degraded":
            self.degraded(first)
        elif first.kind == "broken":
            self._keep(first)
            if self.state["status"] == "BROKEN":
                first.outcome = "BROKEN"
                self.broken(first.reason)
            else:
                self._confirm(first)
        elif first.kind == "not_modified":
            first.outcome = "NOT_MODIFIED"
            self.healthy()
        else:
            first.outcome = "UNCHANGED"
            if is_news(self.deps.db, self.page, self.listed):
                self._keep(first)
            self._accept(first)
            self.healthy()
            for post in self.listed:
                register_page(self.deps.db, page_of(self.page, post))
            self.statements += list_statements(
                self.deps.db, self.page, self.listed, self.deps.clock.now())


class PostRun(PageRun):
    guarded = False      # a post has a few values, and all of them can change in one edit

    def confirm_delay(self):
        return min(CONFIRM_DELAY_S, self.deps.config.confirm_delay_s)

    def _snapshot(self, attempt, reason):
        snapshot_id = super()._snapshot(attempt, reason)
        if reason == "baseline" and self.deps.db.query(
                "SELECT 1 AS found FROM posts WHERE page_id = ? AND announce = 1",
                (self.page.id,)):
            self._announce(attempt, snapshot_id)
        return snapshot_id

    def _announce(self, attempt, snapshot_id):
        """A new post has no before side. The dates to come that it states are news."""
        stamp = iso(attempt.at)
        for key, value in sorted(attempt.values.items()):
            today = local_date(value.tz, attempt.at, self.deps.resolve)
            if key in attempt.masked or not any(day > today for day in boundary_dates(value)):
                continue
            leaf = leaf_hash(key, canonical_json(value))
            self._change(Change(
                change_id(self.page.id, key, None, leaf, "page_edit", stamp), self.page.id,
                self.page.vendor, key, label_change(None, value, attempt.at, self.deps.resolve),
                "page_edit", stamp, stamp, None, value, None, snapshot_id, None,
                attempt.raw_sha256))

    def commit(self):
        if any(a.outcome in READ_OUTCOMES for a in self.attempts):
            old = self.baseline.values if self.baseline else {}
            new = old if self.latest is None else self.latest
            held = carried_values(self.deps.db, self.page.id, new, self.deps.resolve)
            # An edit of this run can be an early tidy, whose old line still applies (SPEC
            # 10.3), so the old dates count until the post is read again.
            days = [day for value in [*old.values(), *new.values(),
                                      *(c.value for c in held.values())]
                    for day in boundary_dates(value)]
            self.statements.append((
                "UPDATE posts SET read_revision = revision, last_date = ? WHERE page_id = ?",
                (max(days, default=None), self.page.id)))
        super().commit()


def run_feed(deps, run_id, feed, step, fetch=True):
    """Read the list, then the posts that are due. `step(name, action)` runs one page so that
    its failure does not stop the others. Returns the results."""
    results = [step(f"feed {feed.id}", lambda: process_page(deps, run_id, feed, fetch, FeedRun))]
    # A list that cannot be read says nothing about its posts, and a host that refuses it is
    # left alone; their dates still apply.
    readable = results[0] and page_state(deps.db, feed.id)["status"] == "OK"
    wanted = due(deps.db, feed, deps.load_rules(feed.extractor).EXTRACTOR_VERSION,
                 deps.clock.now(), POSTS_PER_RUN) if fetch and readable else []
    for post in active(deps.db, deps.config):
        if not post.id.startswith(feed.id + "."):
            continue

        def one(post=post):
            if post.id in wanted:
                deps.sleeper.sleep(PAUSE_S)
            process_page(deps, run_id, post, post.id in wanted, PostRun)
            if post.id in wanted and page_state(deps.db, post.id)["status"] == "DEGRADED":
                wanted.clear()   # the host refuses or fails; try again next time
        results.append(step(f"page {post.id}", one))
    return results
