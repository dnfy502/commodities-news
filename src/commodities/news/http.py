"""HTTP transport used by the news collector.

Only two kinds of URLs are ever requested by this package: a configured feed
URL and that origin's ``robots.txt``.  Article pages are never fetched.

The transport is deliberately small and stdlib-only:

* a browser User-Agent and a feed-ish ``Accept`` header;
* manual redirect handling so the redirect chain can be recorded;
* gzip/deflate decoding;
* a per-host politeness gate (default one request per second);
* bounded retries with exponential backoff and ``Retry-After`` support.

Tests inject a fake ``fetcher`` with the same call signature as
:meth:`HttpClient.fetch`, so nothing here opens a socket in the test suite.
"""

from __future__ import annotations

import gzip
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Mapping, Protocol

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
ACCEPT_FEED = (
    "application/rss+xml, application/atom+xml, application/xml;q=0.9, "
    "text/xml;q=0.9, */*;q=0.8"
)
ACCEPT_TEXT = "text/plain, */*;q=0.8"
DEFAULT_TIMEOUT = 25.0
ROBOTS_TIMEOUT = 10.0
DEFAULT_RETRY_AFTER_CAP = 30.0
MAX_REDIRECTS = 5

_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """One HTTP result, including a network failure (``status is None``)."""

    url: str
    status: int | None
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""
    final_url: str = ""
    redirect_chain: tuple[tuple[int, str], ...] = ()
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status is not None and 200 <= self.status < 300

    @property
    def network_error(self) -> bool:
        return self.status is None


class Fetcher(Protocol):
    """Callable contract shared by the real client and test fakes."""

    def __call__(
        self,
        url: str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse: ...


def header(headers: Mapping[str, str], name: str, default: str = "") -> str:
    """Case-insensitive header lookup."""

    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return value
    return default


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Parse ``Retry-After`` as seconds or an HTTP date.  Returns seconds >= 0."""

    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError, IndexError):
            return None
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        current = now or datetime.now(tz=timezone.utc)
        seconds = (when.astimezone(timezone.utc) - current.astimezone(timezone.utc)).total_seconds()
    return max(0.0, float(seconds))


class HostRateLimiter:
    """At most one request per ``min_interval`` seconds to one host.

    ``clock`` and ``sleep`` are injectable so tests can prove the spacing
    without waiting.  Locks are per host, so different hosts proceed in
    parallel while same-host feeds queue.
    """

    def __init__(
        self,
        min_interval: float = 1.0,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if min_interval < 0:
            raise ValueError("min_interval must be >= 0")
        self.min_interval = float(min_interval)
        self._clock = clock
        self._sleep = sleep
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._last: dict[str, float] = {}

    def wait(self, host: str) -> float:
        """Block until this host may be contacted again; return seconds slept."""

        key = (host or "").lower()
        with self._guard:
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            now = self._clock()
            last = self._last.get(key)
            slept = 0.0
            if last is not None:
                delay = self.min_interval - (now - last)
                if delay > 0:
                    self._sleep(delay)
                    slept = delay
                    now = self._clock()
            self._last[key] = now
            return slept


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def decode_body(body: bytes, headers: Mapping[str, str]) -> bytes:
    """Undo gzip/deflate transfer encoding.  Unknown encodings pass through."""

    encoding = header(headers, "content-encoding").lower()
    if "gzip" in encoding:
        try:
            return gzip.decompress(body)
        except OSError:
            return body
    if "deflate" in encoding:
        try:
            return zlib.decompress(body)
        except zlib.error:
            try:
                return zlib.decompress(body, -zlib.MAX_WBITS)
            except zlib.error:
                return body
    return body


class HttpClient:
    """Small blocking HTTP client built on :mod:`urllib`."""

    def __init__(
        self,
        *,
        user_agent: str = USER_AGENT,
        limiter: HostRateLimiter | None = None,
        max_redirects: int = MAX_REDIRECTS,
    ) -> None:
        self.user_agent = user_agent
        self.limiter = limiter
        self.max_redirects = max_redirects
        self._context = ssl.create_default_context()

    def _opener(self) -> urllib.request.OpenerDirector:
        return urllib.request.build_opener(
            _NoRedirect,
            urllib.request.HTTPSHandler(context=self._context),
        )

    def fetch(
        self,
        url: str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse:
        merged: dict[str, str] = {
            "User-Agent": self.user_agent,
            "Accept": ACCEPT_FEED,
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
            "Connection": "close",
        }
        if headers:
            merged.update(dict(headers))

        chain: list[tuple[int, str]] = []
        current = url
        opener = self._opener()
        for _hop in range(self.max_redirects + 1):
            host = urllib.parse.urlsplit(current).hostname or ""
            if self.limiter is not None:
                self.limiter.wait(host)
            request = urllib.request.Request(current, headers=merged, method="GET")
            try:
                with opener.open(request, timeout=timeout) as response:
                    status = int(response.status)
                    response_headers = {k.lower(): v for k, v in response.headers.items()}
                    body = decode_body(response.read(), response_headers)
                    location = header(response_headers, "location")
                    if status in _REDIRECT_CODES and location:
                        nxt = urllib.parse.urljoin(current, location)
                        chain.append((status, nxt))
                        current = nxt
                        continue
                    return HttpResponse(
                        url=url,
                        status=status,
                        headers=response_headers,
                        body=body,
                        final_url=current,
                        redirect_chain=tuple(chain),
                    )
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                response_headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
                try:
                    body = decode_body(exc.read(), response_headers)
                except Exception:  # noqa: BLE001 - error body is best effort
                    body = b""
                location = header(response_headers, "location")
                if status in _REDIRECT_CODES and location:
                    nxt = urllib.parse.urljoin(current, location)
                    chain.append((status, nxt))
                    current = nxt
                    continue
                return HttpResponse(
                    url=url,
                    status=status,
                    headers=response_headers,
                    body=body,
                    final_url=current,
                    redirect_chain=tuple(chain),
                )
            except (socket.timeout, TimeoutError) as exc:
                return HttpResponse(
                    url=url,
                    status=None,
                    final_url=current,
                    redirect_chain=tuple(chain),
                    error=f"timeout: {exc}",
                )
            except urllib.error.URLError as exc:
                return HttpResponse(
                    url=url,
                    status=None,
                    final_url=current,
                    redirect_chain=tuple(chain),
                    error=f"URLError: {exc.reason}",
                )
            except ssl.SSLError as exc:
                return HttpResponse(
                    url=url,
                    status=None,
                    final_url=current,
                    redirect_chain=tuple(chain),
                    error=f"SSL: {exc}",
                )
            except Exception as exc:  # noqa: BLE001 - one bad URL must not crash a poll
                return HttpResponse(
                    url=url,
                    status=None,
                    final_url=current,
                    redirect_chain=tuple(chain),
                    error=f"{type(exc).__name__}: {exc}",
                )
        return HttpResponse(
            url=url,
            status=None,
            final_url=current,
            redirect_chain=tuple(chain),
            error="too many redirects",
        )


def fetch_with_retries(
    fetch: Callable[..., HttpResponse],
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    headers: Mapping[str, str] | None = None,
    attempts: int = 3,
    backoff_seconds: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    retry_after_cap: float = DEFAULT_RETRY_AFTER_CAP,
    logger: object | None = None,
) -> tuple[HttpResponse, tuple[str, ...]]:
    """Fetch a URL with bounded retries for network errors and 5xx.

    ``Retry-After`` on 429/503 is honoured.  If the server asks for a wait
    longer than ``retry_after_cap`` we stop rather than block a cycle; the
    returned response is still the server's 429/503 and the caller classifies
    it as blocked/unreachable.
    """

    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    notes: list[str] = []
    last: HttpResponse | None = None
    for attempt in range(1, attempts + 1):
        response = fetch(url, timeout=timeout, headers=headers)
        last = response
        retryable = response.status is None or (
            response.status is not None and (response.status >= 500 or response.status == 429)
        )
        if not retryable:
            return response, tuple(notes)
        if attempt >= attempts:
            break
        delay = backoff_seconds * (2 ** (attempt - 1))
        retry_after = None
        if response.status in (429, 503):
            retry_after = parse_retry_after(header(response.headers, "retry-after"))
        if retry_after is not None:
            if retry_after > retry_after_cap:
                notes.append(
                    f"Retry-After {retry_after:.0f}s exceeds {retry_after_cap:.0f}s cap; not retrying"
                )
                return response, tuple(notes)
            delay = retry_after
        reason = f"HTTP {response.status}" if response.status is not None else (response.error or "network error")
        notes.append(f"retry {attempt}/{attempts - 1} after {reason}")
        if logger is not None and hasattr(logger, "debug"):
            logger.debug("news fetch retry %s/%s url=%s reason=%s", attempt, attempts - 1, url, reason)
        if delay > 0:
            sleep(delay)
    assert last is not None
    return last, tuple(notes)


__all__ = [
    "ACCEPT_FEED",
    "ACCEPT_TEXT",
    "DEFAULT_RETRY_AFTER_CAP",
    "DEFAULT_TIMEOUT",
    "Fetcher",
    "HostRateLimiter",
    "HttpClient",
    "HttpResponse",
    "MAX_REDIRECTS",
    "ROBOTS_TIMEOUT",
    "USER_AGENT",
    "decode_body",
    "fetch_with_retries",
    "header",
    "parse_retry_after",
]
