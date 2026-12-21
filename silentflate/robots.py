"""robots.txt status rules and cache; matching via protego (SPEC section 7.2)."""

from datetime import timedelta
from urllib.parse import urlsplit

from protego import Protego
from protego._utils import _quote_path

from .clock import iso, parse_iso
from .fetch import follow

PRODUCT_TOKEN = "silentflate"
MAX_ROBOTS = 500 * 1024
CACHE_FOR = timedelta(hours=24)
STALE_LIMIT = timedelta(days=30)   # how long a good copy covers an unreachable file


def _usable(status):
    """A result that says something about the rules: 2xx (the file) or 4xx (no file).
    429 is rate limiting, not a missing file, so it is treated like 5xx."""
    return 200 <= status < 500 and status != 429


def select_group(parser):
    """The group for exactly our product token, else '*'. protego's own
    selection would also accept a shorter prefix such as 'silent'."""
    groups = parser._user_agents   # private API; protego is pinned
    return groups.get(PRODUCT_TOKEN) or groups.get("*")


def explain(body, url):
    """(allowed, group name or None, matching rule text or None)."""
    group = select_group(Protego.parse(body))
    if group is None:
        return True, None, None
    if urlsplit(url).path == "/robots.txt":
        return True, group.user_agent, None
    allowed = group.can_fetch(url)
    quoted = _quote_path(url)
    for rule in group._rules:   # already sorted: longest first, Allow before Disallow
        if rule.value.match(quoted):
            name = "Allow" if rule.field == "allow" else "Disallow"
            return allowed, group.user_agent, f"{name}: {rule.value._pattern}"
    return allowed, group.user_agent, None


class Robots:
    def __init__(self, fetcher, db, clock):
        self.fetcher, self.db, self.clock = fetcher, db, clock

    def load(self, url):
        """(status, body) for the URL's host, at most one fetch per 24 h.
        Status 0 means unreachable. A failed fetch (unreachable or 5xx) is not
        cached: the last good copy stands in, and the next call tries again."""
        host = urlsplit(url).netloc.lower()
        now = self.clock.now()
        rows = self.db.query(
            "SELECT fetched_at, status, body FROM robots_cache WHERE host = ?", (host,))
        cached = rows[0] if rows and _usable(rows[0]["status"]) else None
        age = now - parse_iso(cached["fetched_at"]) if cached else None
        if cached and age < CACHE_FOR:
            return cached["status"], cached["body"]
        result = follow(self.fetcher, f"https://{host}/robots.txt", {"Accept": "text/plain"})
        status = 0 if result.error else result.status or 0
        if not _usable(status):
            if cached and age < STALE_LIMIT:
                return cached["status"], cached["body"]
            return status, ""
        body = ""
        if 200 <= status < 300:
            body = result.body[:MAX_ROBOTS].decode("utf-8-sig", errors="replace")
        self.db.batch([(
            "INSERT OR REPLACE INTO robots_cache (host, fetched_at, status, body) "
            "VALUES (?, ?, ?, ?)", (host, iso(now), status, body))])
        return status, body

    def explain(self, url):
        """(allowed, group, rule, status)."""
        status, body = self.load(url)
        if 200 <= status < 300:
            return (*explain(body, url), status)
        return _usable(status), None, None, status

    def allowed(self, url):
        return self.explain(url)[0]
