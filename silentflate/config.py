"""TOML configuration (SPEC section 14). Secrets are never accepted from the file."""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from .clock import parse_iso
from .model import valid_key


# Whether a source is read (SPEC 14). Only an active one is ever requested.
ACTIVE, PAUSED, AWAITING = STATES = ("active", "paused", "awaiting permission")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Page:
    id: str
    vendor: str
    url: str
    extractor: str
    state: str = ACTIVE


@dataclass(frozen=True)
class GitExport:
    enabled: bool = False
    repo_path: str = ""
    target_dir: str = ""
    branch: str = "main"
    author: str = "silentflate <silentflate@localhost>"


@dataclass(frozen=True)
class Config:
    data_dir: Path
    export_dir: Path
    confirm_delay_s: float
    pages: tuple
    webhook_url: str = ""
    webhook_secret_file: str = ""
    archive_enabled: bool = True
    git: GitExport = GitExport()
    watch_windows: tuple = ()
    feeds: tuple = ()          # pages that list posts (SPEC section 7.5)


_SECRETISH = re.compile(r"secret|token|password|passwd|api_?key|access_key|credential", re.I)


def _reject_secrets(node, path=""):
    if isinstance(node, dict):
        for name, value in node.items():
            if _SECRETISH.search(name) and f"{path}{name}" != "webhook.secret_file":
                raise ConfigError(f"secrets do not belong in the config file: {path}{name}")
            _reject_secrets(value, f"{path}{name}.")
    elif isinstance(node, list):
        for item in node:
            _reject_secrets(item, path)
    elif isinstance(node, str) and "whsec_" in node:
        raise ConfigError(f"secrets do not belong in the config file: {path.rstrip('.')}")


def _table(data, name, allowed):
    if not isinstance(data, dict):
        raise ConfigError(f"[{name}] must be a table")
    unknown = sorted(set(data) - set(allowed))
    if unknown:
        raise ConfigError(f"unknown setting in {name}: {', '.join(unknown)}")
    return data


def _string(data, key, where, default=None):
    value = data.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"{where}.{key} must be a string")
    return value


def _bool(data, key, where, default):
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{where}.{key} must be true or false")
    return value


def _pages(items, name):
    if not isinstance(items, list):
        raise ConfigError(f"{name} must be written as [[{name}]]")
    pages = []
    for item in items:
        _table(item, name, ("id", "vendor", "url", "extractor", "state"))
        state = _string(item, "state", name, ACTIVE)
        if state not in STATES:
            raise ConfigError(f"{name}.state must be one of: {', '.join(STATES)}")
        # A source that was never read may have no rule file yet.
        extractor = _string(item, "extractor", name, "" if state == AWAITING else None)
        page = Page(*(_string(item, k, name) for k in ("id", "vendor", "url")), extractor, state)
        if not valid_key(page.id) or "/" in page.id:
            raise ConfigError(f"{name}.id must match [a-z0-9][a-z0-9._-]*")
        if not page.vendor:
            raise ConfigError(f"{name}.vendor is empty")
        parts = urlsplit(page.url)
        if parts.scheme != "https" or not parts.hostname or parts.username:
            raise ConfigError(f"{name} {page.id}: url must be a plain https URL")
        if "extractor" in item and not re.fullmatch(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)*", extractor):
            raise ConfigError(f"{name} {page.id}: extractor must be a module name")
        pages.append(page)
    return tuple(pages)


def _sources(data):
    """(pages, feeds). A post's page id is its feed's id, a dot and the post's own id."""
    pages, feeds = _pages(data.get("page", []), "page"), _pages(data.get("feed", []), "feed")
    if not pages and not feeds:
        raise ConfigError("at least one [[page]] or [[feed]] is required")
    ids = [p.id for p in pages + feeds]
    if len(set(ids)) != len(ids):
        raise ConfigError("duplicate page.id")
    # A post's id is "<feed id>.<post>", and a paused source is matched the same way (SPEC 14).
    if any("." in feed.id for feed in feeds):
        raise ConfigError("the id of a feed must not contain a dot")
    if any(other.startswith(source.id + ".") for source in pages + feeds for other in ids):
        raise ConfigError("an id must not begin with another id and a dot")
    return pages, feeds


def _git(data):
    _table(data, "export.git", ("enabled", "repo_path", "target_dir", "branch", "author"))
    git = GitExport(
        _bool(data, "enabled", "export.git", False),
        _string(data, "repo_path", "export.git", ""),
        _string(data, "target_dir", "export.git", ""),
        _string(data, "branch", "export.git", "main"),
        _string(data, "author", "export.git", GitExport.author),
    )
    target = PurePosixPath(git.target_dir)
    if target.is_absolute() or ".." in target.parts or ".git" in target.parts \
            or "\\" in git.target_dir or ":" in git.target_dir:
        raise ConfigError("export.git.target_dir must be a relative path inside the repo")
    if not git.branch or git.branch.startswith("-"):
        raise ConfigError("export.git.branch is invalid")
    if not re.fullmatch(r"[^<>\n]+ <[^<>\s]+>", git.author):
        raise ConfigError("export.git.author must look like 'Name <address>'")
    if git.enabled and not git.repo_path:
        raise ConfigError("export.git.repo_path is required when enabled")
    return git


def _windows(items):
    windows = []
    for item in items:
        _table(item, "watch_window", ("start", "end"))
        try:
            start = parse_iso(_string(item, "start", "watch_window"))
            end = parse_iso(_string(item, "end", "watch_window"))
        except ValueError:
            raise ConfigError("watch_window times must be ISO-8601") from None
        if not start < end:
            raise ConfigError("watch_window.start must be before end")
        windows.append((start, end))
    return tuple(windows)


def parse(data, base="."):
    _reject_secrets(data)
    _table(data, "config", ("data_dir", "export_dir", "confirm_delay_s", "page", "feed",
                            "webhook", "archive", "export", "watch_window"))
    base = Path(base)
    delay = data.get("confirm_delay_s", 120)
    if isinstance(delay, bool) or not isinstance(delay, (int, float)) or delay < 0:
        raise ConfigError("confirm_delay_s must be a non-negative number")
    webhook = _table(data.get("webhook", {}), "webhook", ("url", "secret_file"))
    url = _string(webhook, "url", "webhook", "")
    if url and (urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname):
        raise ConfigError("webhook.url must be an http(s) URL")
    secret_file = _string(webhook, "secret_file", "webhook", "")
    archive = _table(data.get("archive", {}), "archive", ("enabled",))
    export = _table(data.get("export", {}), "export", ("git",))
    pages, feeds = _sources(data)
    return Config(
        base / _string(data, "data_dir", "config", "data"),
        base / _string(data, "export_dir", "config", "export"),
        delay,
        pages,
        url,
        str(base / secret_file) if secret_file else "",
        _bool(archive, "enabled", "archive", True),
        _git(export.get("git", {})),
        _windows(data.get("watch_window", [])),
        feeds,
    )


def load(path):
    path = Path(path)
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror}") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path} is not valid TOML: {exc}") from None
    return parse(data, path.parent)
