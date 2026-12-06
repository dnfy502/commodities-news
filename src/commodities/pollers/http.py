"""Small stdlib HTTP client for the structured-data pollers.

Design rules from the spec and the data-source research:

* ``urllib`` only, no third-party HTTP stack.
* A browser-like ``User-Agent``; never a crawler name and never a spoofed
  training crawler.
* A finite timeout on every request.
* At most one request per second per host, measured by the injected clock.
* Retries only for network failures, HTTP 429 and 5xx.  A 4xx is a decision,
  not a transient failure, and is returned to the caller immediately.
* ``Retry-After`` (seconds or HTTP-date) is honoured on 429/5xx.
* Transport, clock and sleep are injectable, so tests are fully offline and
  deterministic.

The client never interprets a response body.  Block classification lives in
:mod:`commodities.pollers.base` so a source can decide what "blocked" means.
"""

from __future__ import annotations

import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Callable, Mapping
from urllib.parse import urlsplit

from ..timeutil import ensure_utc, utc_now

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT_SECONDS = 25.0
DEFAULT_MAX_RETRIES = 2
MIN_HOST_INTERVAL_SECONDS = 1.0

Clock = Callable[[], datetime]
Sleeper = Callable[[float], None]


class TransportFailure(RuntimeError):
    """The host could not be reached (DNS, TCP, TLS or timeout)."""


@dataclass(frozen=True, slots=True)
class HttpRequest:
    url: str
    method: str = "GET"
    headers: Mapping[str, str] = field(default_factory=dict)
    timeout: float = DEFAULT_TIMEOUT_SECONDS


@dataclass(frozen=True, slots=True)
class HttpResponse:
    url: str
    status: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)
    fetched_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        object.__setattr__(self, "fetched_at", ensure_utc(self.fetched_at, field="HttpResponse.fetched_at"))
        object.__setattr__(self, "headers", {str(key).lower(): str(value) for key, value in self.headers.items()})

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name.lower(), default)

    @property
    def text(self) -> str:
        charset = "utf-8"
        content_type = self.header("content-type")
        if "charset=" in content_type.lower():
            charset = content_type.lower().split("charset=", 1)[1].split(";", 1)[0].strip() or "utf-8"
        try:
            return self.body.decode(charset, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


Transport = Callable[[HttpRequest], HttpResponse]


class UrllibTransport:
    """Default transport: one ``urllib`` request, no retry logic."""

    def __init__(self, *, clock: Clock = utc_now) -> None:
        self._clock = clock

    def __call__(self, request: HttpRequest) -> HttpResponse:
        http_request = urllib.request.Request(
            request.url,
            headers=dict(request.headers),
            method=request.method,
        )
        try:
            with urllib.request.urlopen(http_request, timeout=request.timeout) as response:
                body = response.read()
                return HttpResponse(
                    url=response.geturl(),
                    status=int(response.status),
                    body=body,
                    headers=dict(response.headers.items()),
                    fetched_at=self._clock(),
                )
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read() or b""
            finally:
                exc.close()
            return HttpResponse(
                url=exc.geturl() or request.url,
                status=int(exc.code),
                body=body,
                headers=dict(exc.headers.items()) if exc.headers is not None else {},
                fetched_at=self._clock(),
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TransportFailure(f"{type(exc).__name__}: {exc}") from exc


class HttpClient:
    """Retrying, rate-limited wrapper used by every poller."""

    def __init__(
        self,
        *,
        transport: Transport | None = None,
        clock: Clock = utc_now,
        sleep: Sleeper = time.sleep,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        min_host_interval_seconds: float = MIN_HOST_INTERVAL_SECONDS,
        user_agent: str = BROWSER_USER_AGENT,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        self._clock = clock
        self._sleep = sleep
        self._transport: Transport = transport or UrllibTransport(clock=clock)
        self._timeout = timeout
        self._max_retries = max_retries
        self._min_host_interval = max(0.0, float(min_host_interval_seconds))
        self._user_agent = user_agent
        self._last_request: dict[str, datetime] = {}

    @property
    def user_agent(self) -> str:
        return self._user_agent

    def get(
        self,
        url: str,
        *,
        accept: str = "application/json",
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse:
        request_headers = {
            "User-Agent": self._user_agent,
            "Accept": accept,
            "Accept-Language": "en-US,en;q=0.9",
            # Keep bodies byte-identical to fixtures and avoid needing gzip.
            "Accept-Encoding": "identity",
            "Connection": "close",
        }
        if headers:
            request_headers.update({str(key): str(value) for key, value in headers.items()})

        last_error: TransportFailure | None = None
        for attempt in range(self._max_retries + 1):
            self._throttle(url)
            try:
                response = self._transport(
                    HttpRequest(
                        url=url,
                        headers=request_headers,
                        timeout=self._timeout,
                    )
                )
            except TransportFailure as exc:
                last_error = exc
                if attempt >= self._max_retries:
                    raise
                self._sleep(self._backoff_seconds(attempt))
                continue

            if (
                response.status == 429 or 500 <= response.status <= 599
            ) and attempt < self._max_retries:
                delay = _retry_after_seconds(response, self._clock())
                self._sleep(delay if delay is not None else self._backoff_seconds(attempt))
                continue
            return response

        # Unreachable: every branch either returns or raises.
        raise last_error or TransportFailure("request failed without a response")

    def _throttle(self, url: str) -> None:
        if self._min_host_interval <= 0:
            return
        host = urlsplit(url).netloc.lower()
        now = self._clock()
        previous = self._last_request.get(host)
        if previous is not None:
            elapsed = (now - previous).total_seconds()
            if elapsed < self._min_host_interval:
                self._sleep(self._min_host_interval - elapsed)
                now = self._clock()
        self._last_request[host] = now

    @staticmethod
    def _backoff_seconds(attempt: int) -> float:
        return min(2.0**attempt, 8.0)


def _retry_after_seconds(response: HttpResponse, now: datetime) -> float | None:
    raw = response.header("retry-after").strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if target.tzinfo is None:
        from datetime import timezone

        target = target.replace(tzinfo=timezone.utc)
    return max(0.0, (target - now).total_seconds())


def as_http_client(value: HttpClient | Transport | None) -> HttpClient:
    """Accept ``None``, an :class:`HttpClient`, or a bare transport callable.

    The last form keeps unit tests and one-off scripts short:
    ``run_eia(..., http=lambda request: response)``.
    """

    if value is None:
        return HttpClient()
    if hasattr(value, "get"):
        return value  # type: ignore[return-value]
    return HttpClient(transport=value)  # type: ignore[arg-type]


__all__ = [
    "BROWSER_USER_AGENT",
    "Clock",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_TIMEOUT_SECONDS",
    "HttpClient",
    "HttpRequest",
    "HttpResponse",
    "MIN_HOST_INTERVAL_SECONDS",
    "Sleeper",
    "Transport",
    "TransportFailure",
    "UrllibTransport",
    "as_http_client",
]
