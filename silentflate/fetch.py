"""Fetcher interface, the urllib implementation and redirect handling (SPEC section 7.1)."""

import gzip
import io
import time
import urllib.error
import urllib.request
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from . import __version__
from .model import FetchResult

USER_AGENT = f"silentflate/{__version__} (+https://github.com/pioneerpixel/silentflate)"
TIMEOUT_S = 30      # for each wait on the socket
TOTAL_S = 60        # for a whole request, which a server sending a byte now and then can stretch
CHUNK = 64 * 1024
MAX_BODY = 5 * 1024 * 1024
MAX_REDIRECTS = 5
REDIRECT_CODES = (301, 302, 303, 307, 308)


class Fetcher(Protocol):
    def get(self, url: str, headers: dict) -> FetchResult:
        """One request. Redirects are returned, not followed."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _https(url):
    try:
        parts = urlsplit(url)
        return parts.scheme == "https" and bool(parts.hostname)
    except ValueError:
        return False


def _read_body(response, headers, expired):
    """read1() returns after one read of the socket, so the total limit is checked while a
    slow body comes in; read(n) would wait for all n bytes."""
    data = bytearray()
    while chunk := response.read1(CHUNK):
        data += chunk
        if len(data) > MAX_BODY:
            raise ValueError("body larger than 5 MiB")
        if expired():
            raise TimeoutError(f"body not complete after {TOTAL_S} s")
    data = bytes(data)
    if headers.get("content-encoding", "").lower() == "gzip" and data:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            data = stream.read(MAX_BODY + 1)
        if len(data) > MAX_BODY:
            raise ValueError("decoded body larger than 5 MiB")
    return data


class UrllibFetcher:
    def __init__(self, opener=None, timer=time.monotonic):
        self.opener = opener or urllib.request.build_opener(NoRedirect)
        self.timer = timer

    def get(self, url, headers):
        if not _https(url):
            return FetchResult(url, error="only HTTPS URLs are fetched")
        started = self.timer()
        try:
            request = urllib.request.Request(
                url,
                headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip", **headers},
            )
            try:
                response = self.opener.open(request, timeout=TIMEOUT_S)
            except urllib.error.HTTPError as exc:
                response = exc   # 3xx, 304, 4xx and 5xx arrive this way
            with response:
                status = response.code
                received = {k.lower(): v for k, v in response.headers.items()}
                body = b"" if status == 304 else _read_body(
                    response, received, lambda: self.timer() - started > TOTAL_S)
        except Exception as exc:   # network, TLS, timeout, protocol and decoding errors
            return FetchResult(url, error=f"{type(exc).__name__}: {exc}")
        return FetchResult(url, status, received, body)


def follow(fetcher, url, headers, allowed=None):
    """GET with up to 5 HTTPS redirects. `allowed(url)` is asked before each
    redirect target; a refusal gives error 'robots'."""
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        result = fetcher.get(current, headers)
        # The validators belong to the requested URL, not to a redirect target.
        headers = {k: v for k, v in headers.items()
                   if k.lower() not in ("if-none-match", "if-modified-since")}
        if result.status not in REDIRECT_CODES:
            return FetchResult(url, result.status, result.headers, result.body,
                               result.error, current)
        location = result.headers.get("location")
        if not location:
            return FetchResult(url, result.status, result.headers,
                               error="redirect without a location", final_url=current)
        current = urljoin(current, location)
        if not _https(current):
            return FetchResult(url, result.status, error="redirect to a non-HTTPS URL",
                               final_url=current)
        if allowed and not allowed(current):
            return FetchResult(url, result.status, error="robots", final_url=current)
    return FetchResult(url, error="too many redirects", final_url=current)


def decode_body(body, content_type):
    charset = "utf-8"
    for part in (content_type or "").split(";")[1:]:
        name, _, value = part.partition("=")
        if name.strip().lower() == "charset" and value.strip():
            charset = value.strip().strip('"')
    try:
        return body.decode(charset, errors="replace")
    except (LookupError, ValueError):
        return body.decode("utf-8", errors="replace")


def is_html(content_type):
    return (content_type or "").split(";")[0].strip().lower() in (
        "text/html", "application/xhtml+xml")


def is_list(content_type):
    """HTML or a feed document: what a feed's list may be (SPEC section 7.5)."""
    return is_html(content_type) or (content_type or "").split(";")[0].strip().lower() in (
        "application/atom+xml", "application/rss+xml", "application/xml", "text/xml")
