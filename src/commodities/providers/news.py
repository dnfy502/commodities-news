"""RSS news provider (phase 3 implementation point).

:class:`RssNewsProvider` owns network I/O and parsing, not persistence.  It
checks robots.txt, fetches exactly the configured feed URL, parses RSS/RDF/Atom
and returns the existing :class:`FeedPollResult` contract.  The collector in
:mod:`commodities.news.collector` uses the same lower-level modules but adds
database writes, tagging and health recording.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Mapping, Protocol, runtime_checkable

from ..config import FeedConfig
from ..models import FeedItem, FeedVerdict, hash_link, normalise_title
from ..timeutil import resolve_now
from ..news.health import classify_verdict
from ..news.http import (
    ACCEPT_FEED,
    DEFAULT_TIMEOUT,
    USER_AGENT,
    HostRateLimiter,
    HttpClient,
    HttpResponse,
    fetch_with_retries,
)
from ..news.robots import ROBOTS_TIMEOUT, RobotsCache
from ..news.rss import FeedParseError, ParsedItem, parse_feed


@dataclass(frozen=True, slots=True)
class FeedPollResult:
    """Outcome of one feed poll.

    ``status`` keeps three failure meanings separate: ``dead`` is a definitive
    feed failure (404, non-XML, zero items), ``blocked`` is robots.txt or an
    HTTP 401/403/429/451, and ``unreachable`` means this host's network failed.
    A feed must never be called dead because DNS broke locally.
    """

    feed_name: str
    status: FeedVerdict
    fetched_at: datetime
    http_status: int | None = None
    items: tuple[FeedItem, ...] = ()
    robots_allowed: bool = True
    error: str = ""
    newest_item_utc: datetime | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)


@runtime_checkable
class NewsProvider(Protocol):
    """Fetches exactly one configured RSS URL per call.

    Rules the implementation must honour: fetch only ``feed.url``; obey
    robots.txt with RFC 9309 semantics (wildcards, longest match, Allow beats
    Disallow, 4xx means allow); send a browser User-Agent; leave at least one
    second between requests to the same host; never fetch article pages; and
    record health on every poll, including failures.
    """

    name: str

    def fetch_feed(
        self,
        feed: FeedConfig,
        *,
        now: datetime | None = None,
        timeout_seconds: float = 25.0,
    ) -> FeedPollResult:
        """Poll one feed and return parsed items plus a health verdict."""

        ...


def _identity(parsed: ParsedItem) -> tuple[str, str]:
    link = (parsed.link or "").strip()
    guid = (parsed.guid or "").strip()
    if not guid:
        guid = hash_link(link) if link else hashlib.sha256(
            normalise_title(parsed.title).encode("utf-8")
        ).hexdigest()
    return guid, link


class RssNewsProvider:
    """Robots-aware RSS/Atom provider with no database access."""

    name = "rss"

    def __init__(
        self,
        *,
        cache_dir: str | Path = Path("var/cache/robots"),
        fetcher: Callable[..., HttpResponse] | None = None,
        limiter: HostRateLimiter | None = None,
        robots: RobotsCache | None = None,
        user_agent: str = USER_AGENT,
        retry_sleep: Callable[[float], None] | None = None,
    ) -> None:
        gate = limiter or HostRateLimiter(1.0)
        self._retry_sleep = retry_sleep
        if fetcher is None:
            # HttpClient applies the host gate on every hop, including redirects.
            self._fetcher = HttpClient(user_agent=user_agent, limiter=gate).fetch
        else:

            def paced(
                url: str, *, timeout: float = DEFAULT_TIMEOUT, headers: Mapping[str, str] | None = None
            ) -> HttpResponse:
                host = ""
                try:
                    host = url.split("://", 1)[1].split("/", 1)[0].rsplit("@", 1)[-1].split(":", 1)[0]
                except IndexError:
                    host = ""
                gate.wait(host)
                return fetcher(url, timeout=timeout, headers=headers)

            self._fetcher = paced
        self.robots = robots or RobotsCache(
            cache_dir,
            user_agent=user_agent,
            fetcher=self._fetcher,
            timeout=ROBOTS_TIMEOUT,
        )

    def fetch_feed(
        self,
        feed: FeedConfig,
        *,
        now: datetime | None = None,
        timeout_seconds: float = 25.0,
    ) -> FeedPollResult:
        instant = resolve_now(now)
        decision = self.robots.check(feed.url)
        notes: list[str] = [decision.reason]
        if not decision.allowed:
            return FeedPollResult(
                feed_name=feed.name,
                status="blocked",
                fetched_at=instant,
                http_status=decision.http_status,
                robots_allowed=False,
                error=decision.reason,
                notes=tuple(notes),
            )

        response, retry_notes = fetch_with_retries(
            self._fetcher,
            feed.url,
            timeout=timeout_seconds,
            headers={"Accept": ACCEPT_FEED},
            attempts=3,
            backoff_seconds=1.0,
            sleep=self._retry_sleep or time.sleep,
        )
        notes.extend(retry_notes)
        if response.redirect_chain:
            notes.append(f"redirects={len(response.redirect_chain)}")

        if response.status == 304:
            notes.append("HTTP 304 not modified")
            return FeedPollResult(
                feed_name=feed.name,
                status="alive",
                fetched_at=instant,
                http_status=304,
                robots_allowed=True,
                notes=tuple(notes),
            )
        if response.status is None:
            return FeedPollResult(
                feed_name=feed.name,
                status="unreachable",
                fetched_at=instant,
                robots_allowed=True,
                error=response.error or "network error",
                notes=tuple(notes),
            )
        if response.status in (401, 403, 429, 451):
            return FeedPollResult(
                feed_name=feed.name,
                status="blocked",
                fetched_at=instant,
                http_status=response.status,
                robots_allowed=True,
                error=f"HTTP {response.status}",
                notes=tuple(notes),
            )
        if response.status in (404, 410):
            return FeedPollResult(
                feed_name=feed.name,
                status="dead",
                fetched_at=instant,
                http_status=response.status,
                robots_allowed=True,
                error=f"HTTP {response.status}",
                notes=tuple(notes),
            )
        if response.status >= 500:
            return FeedPollResult(
                feed_name=feed.name,
                status="unreachable",
                fetched_at=instant,
                http_status=response.status,
                robots_allowed=True,
                error=f"HTTP {response.status} after retries (server error)",
                notes=tuple(notes),
            )
        if not response.ok:
            return FeedPollResult(
                feed_name=feed.name,
                status="dead",
                fetched_at=instant,
                http_status=response.status,
                robots_allowed=True,
                error=f"HTTP {response.status}",
                notes=tuple(notes),
            )

        try:
            parsed = parse_feed(response.body)
        except FeedParseError as exc:
            return FeedPollResult(
                feed_name=feed.name,
                status="dead",
                fetched_at=instant,
                http_status=response.status,
                robots_allowed=True,
                error=str(exc),
                notes=tuple(notes),
            )
        notes.extend(parsed.diagnostics.errors[:5])
        if parsed.diagnostics.capped:
            notes.append(f"capped at {len(parsed.items)} items")
        if not parsed.items:
            return FeedPollResult(
                feed_name=feed.name,
                status="dead",
                fetched_at=instant,
                http_status=response.status,
                robots_allowed=True,
                error="feed parsed but contains no usable items",
                notes=tuple(notes),
            )

        items: list[FeedItem] = []
        for parsed_item in parsed.items:
            guid, link = _identity(parsed_item)
            items.append(
                FeedItem(
                    feed_name=feed.name,
                    guid=guid,
                    link=link,
                    title=parsed_item.title,
                    description=parsed_item.description,
                    pub_utc=parsed_item.pub_utc,
                    first_seen_utc=instant,
                )
            )
        status = classify_verdict(
            now=instant,
            http_status=response.status,
            parse_ok=True,
            item_count=len(items),
            newest_item_utc=parsed.newest_item_utc,
            network_error=False,
        )
        return FeedPollResult(
            feed_name=feed.name,
            status=status,
            fetched_at=instant,
            http_status=response.status,
            items=tuple(items),
            robots_allowed=True,
            newest_item_utc=parsed.newest_item_utc,
            notes=tuple(notes),
        )


__all__ = ["FeedPollResult", "NewsProvider", "RssNewsProvider"]
