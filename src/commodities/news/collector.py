"""The news collector pipeline.

One call polls every enabled configured feed, applies robots policy, parses
RSS/RDF/Atom, tags items, dedupes by guid/link/title, writes new rows through
:func:`commodities.db.insert_item` and records feed health on every poll.

Failure isolation is a first-class rule: one blocked/dead/unreachable feed is
recorded and the remaining feeds still run.  ``dry_run=True`` performs the
same fetch/parse/dedupe work but writes no rows and no feed health.

Configuration is read from the existing foundation objects only; no new
required keys are introduced:

* ``limits.backlog_max_age_hours`` (default 3h) controls first-poll backlog;
* ``feed_stale_alert_hours`` (default 24h) is used by the heartbeat query, not
  by this collector;
* title dedupe window is :data:`commodities.news.dedupe.DEFAULT_TITLE_WINDOW_HOURS`
  (36h);
* robots and conditional-GET state live under ``var/cache/`` by default.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping

from ..config import AppConfig, FeedConfig, config_root
from ..db import get_feed_by_name, insert_item, sync_feeds, update_feed_health
from ..logging_setup import get_logger
from ..models import FeedItem, FeedVerdict, hash_link, normalise_title
from ..timeutil import resolve_now, to_utc_iso
from .dedupe import DEFAULT_TITLE_WINDOW_HOURS, Deduper
from .health import STALE_AFTER_DAYS, VERDICTS, classify_verdict
from .http import (
    ACCEPT_FEED,
    DEFAULT_TIMEOUT,
    USER_AGENT,
    HostRateLimiter,
    HttpClient,
    HttpResponse,
    fetch_with_retries,
    header,
)
from .robots import RobotsCache
from .rss import FeedParseError, ParsedFeed, ParsedItem, parse_feed
from .tagging import Tagger

FETCH_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 1.0
MAX_CONCURRENCY = 4
DEFAULT_BACKLOG_HOURS = 3.0
CONDITIONAL_CACHE_DIR = "news"


@dataclass(frozen=True, slots=True)
class FeedPollSummary:
    feed_name: str
    status: FeedVerdict
    http_status: int | None
    items_parsed: int
    items_new: int
    items_duplicate: int
    items_backlog: int
    items_undated: int
    newest_item_utc: datetime | None
    robots_allowed: bool
    robots_reason: str
    error: str = ""
    notes: tuple[str, ...] = ()
    first_poll: bool = False
    not_modified: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "feed_name": self.feed_name,
            "status": self.status,
            "http_status": self.http_status,
            "items_parsed": self.items_parsed,
            "items_new": self.items_new,
            "items_duplicate": self.items_duplicate,
            "items_backlog": self.items_backlog,
            "items_undated": self.items_undated,
            "newest_item_utc": _iso_or_none(self.newest_item_utc),
            "robots_allowed": self.robots_allowed,
            "robots_reason": self.robots_reason,
            "error": self.error,
            "notes": list(self.notes),
            "first_poll": self.first_poll,
            "not_modified": self.not_modified,
        }


@dataclass(frozen=True, slots=True)
class NewsCollectorResult:
    started_utc: datetime
    finished_utc: datetime
    dry_run: bool
    feeds_enabled: int
    feeds_polled: int
    items_parsed: int
    items_new: int
    items_duplicate: int
    items_backlog: int
    items_undated: int
    health: dict[str, int] = field(default_factory=dict)
    duplicates_by_reason: dict[str, int] = field(default_factory=dict)
    feeds: tuple[FeedPollSummary, ...] = ()
    errors: tuple[str, ...] = ()

    def counts(self) -> dict[str, int]:
        payload = {
            "feeds_enabled": self.feeds_enabled,
            "feeds_polled": self.feeds_polled,
            "items_parsed": self.items_parsed,
            "items_new": self.items_new,
            "items_duplicate": self.items_duplicate,
            "items_backlog": self.items_backlog,
            "items_undated": self.items_undated,
        }
        for verdict in VERDICTS:
            payload[f"health_{verdict}"] = int(self.health.get(verdict, 0))
        for reason in ("guid", "link", "title"):
            payload[f"duplicate_{reason}"] = int(self.duplicates_by_reason.get(reason, 0))
        return payload

    def to_dict(self) -> dict[str, object]:
        return {
            "started_utc": _iso_or_none(self.started_utc),
            "finished_utc": _iso_or_none(self.finished_utc),
            "dry_run": self.dry_run,
            "counts": self.counts(),
            "health": dict(self.health),
            "duplicates_by_reason": dict(self.duplicates_by_reason),
            "feeds": [feed.to_dict() for feed in self.feeds],
            "errors": list(self.errors),
        }

    def summary(self) -> str:
        mode = "dry-run" if self.dry_run else "live"
        health = ", ".join(f"{key}={self.health.get(key, 0)}" for key in VERDICTS)
        return (
            f"news collector ({mode}): {self.feeds_polled}/{self.feeds_enabled} feeds polled, "
            f"{self.items_new} new, {self.items_duplicate} duplicate, "
            f"{self.items_backlog} backlog; health {health}"
        )


@dataclass(slots=True)
class _FetchOutcome:
    feed: FeedConfig
    status: FeedVerdict
    http_status: int | None
    parsed: ParsedFeed | None
    error: str
    notes: list[str]
    robots_allowed: bool
    robots_reason: str
    not_modified: bool = False
    final_url: str = ""
    response_headers: Mapping[str, str] = field(default_factory=dict)


def _iso_or_none(value: datetime | None) -> str | None:
    return to_utc_iso(value) if value is not None else None


def _cache_root(config: AppConfig) -> Path:
    return config_root(config.config_path) / "var" / "cache"


def _conditional_path(cache_dir: Path, feed_name: str) -> Path:
    safe = "".join(char if char.isalnum() or char in "-_." else "_" for char in feed_name)[:80]
    digest = hashlib.sha256(feed_name.encode("utf-8")).hexdigest()[:12]
    return cache_dir / f"{safe or 'feed'}-{digest}.json"


def _load_conditional(cache_dir: Path, feed: FeedConfig) -> dict[str, str]:
    path = _conditional_path(cache_dir, feed.name)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict) or raw.get("url") != feed.url:
        return {}
    result: dict[str, str] = {}
    for key in ("etag", "last_modified"):
        value = raw.get(key)
        if isinstance(value, str) and value:
            result[key] = value
    return result


def _save_conditional(cache_dir: Path, feed: FeedConfig, response: HttpResponse) -> None:
    etag = header(response.headers, "etag")
    last_modified = header(response.headers, "last-modified")
    path = _conditional_path(cache_dir, feed.name)
    if not etag and not last_modified:
        try:
            path.unlink()
        except OSError:
            pass
        return
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "url": feed.url,
            "etag": etag,
            "last_modified": last_modified,
            "fetched_at": to_utc_iso(datetime.now(tz=timezone.utc)),
        }
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except OSError:
        # Conditional GET is an optimisation; a read-only cache is not fatal.
        return


def _poll_feed(
    feed: FeedConfig,
    *,
    robots: RobotsCache,
    fetcher: Callable[..., HttpResponse],
    retry_sleep: Callable[[float], None],
    conditional: Mapping[str, str],
    now: datetime,
) -> _FetchOutcome:
    notes: list[str] = []
    decision = robots.check(feed.url)
    notes.append(decision.reason)
    if not decision.allowed:
        return _FetchOutcome(
            feed=feed,
            status="blocked",
            http_status=decision.http_status,
            parsed=None,
            error=decision.reason,
            notes=notes,
            robots_allowed=False,
            robots_reason=decision.reason,
        )

    headers = {"Accept": ACCEPT_FEED}
    if conditional.get("etag"):
        headers["If-None-Match"] = conditional["etag"]
    if conditional.get("last_modified"):
        headers["If-Modified-Since"] = conditional["last_modified"]

    response, retry_notes = fetch_with_retries(
        fetcher,
        feed.url,
        timeout=DEFAULT_TIMEOUT,
        headers=headers,
        attempts=FETCH_ATTEMPTS,
        backoff_seconds=RETRY_BACKOFF_SECONDS,
        sleep=retry_sleep,
    )
    notes.extend(retry_notes)
    if response.redirect_chain:
        notes.append(f"redirects={len(response.redirect_chain)}")
    base = dict(
        feed=feed,
        robots_allowed=True,
        robots_reason=decision.reason,
        notes=notes,
        final_url=response.final_url or feed.url,
        response_headers=dict(response.headers),
    )

    if response.status == 304:
        notes.append("HTTP 304 not modified")
        return _FetchOutcome(
            status="alive",
            http_status=304,
            parsed=None,
            error="",
            not_modified=True,
            **base,
        )
    if response.status is None:
        return _FetchOutcome(
            status="unreachable",
            http_status=None,
            parsed=None,
            error=response.error or "network error",
            **base,
        )
    if response.status in (401, 403, 429, 451):
        return _FetchOutcome(
            status="blocked",
            http_status=response.status,
            parsed=None,
            error=f"HTTP {response.status}",
            **base,
        )
    if response.status in (404, 410):
        return _FetchOutcome(
            status="dead",
            http_status=response.status,
            parsed=None,
            error=f"HTTP {response.status}",
            **base,
        )
    if response.status >= 500:
        return _FetchOutcome(
            status="unreachable",
            http_status=response.status,
            parsed=None,
            error=f"HTTP {response.status} after retries (server error)",
            **base,
        )
    if not response.ok:
        return _FetchOutcome(
            status="dead",
            http_status=response.status,
            parsed=None,
            error=f"HTTP {response.status}",
            **base,
        )

    try:
        parsed = parse_feed(response.body, reference_now=now)
    except FeedParseError as exc:
        return _FetchOutcome(
            status="dead",
            http_status=response.status,
            parsed=None,
            error=str(exc),
            **base,
        )
    diagnostics = parsed.diagnostics
    if diagnostics.errors:
        notes.extend(diagnostics.errors[:5])
    if diagnostics.capped:
        notes.append(f"capped at {len(parsed.items)} items")
    if diagnostics.future_items:
        notes.append(
            f"clamped {diagnostics.future_items} future-dated item(s) to poll time"
        )
    if not parsed.items:
        return _FetchOutcome(
            status="dead",
            http_status=response.status,
            parsed=parsed,
            error="feed parsed but contains no usable items",
            **base,
        )
    status = classify_verdict(
        now=now,
        http_status=response.status,
        parse_ok=True,
        item_count=len(parsed.items),
        newest_item_utc=parsed.newest_item_utc,
        network_error=False,
    )
    return _FetchOutcome(
        status=status,
        http_status=response.status,
        parsed=parsed,
        error="",
        **base,
    )


def _guard_poll(
    feed: FeedConfig,
    *,
    robots: RobotsCache,
    fetcher: Callable[..., HttpResponse],
    retry_sleep: Callable[[float], None],
    conditional: Mapping[str, str],
    now: datetime,
) -> _FetchOutcome:
    try:
        return _poll_feed(
            feed,
            robots=robots,
            fetcher=fetcher,
            retry_sleep=retry_sleep,
            conditional=conditional,
            now=now,
        )
    except Exception as exc:  # noqa: BLE001 - one feed must not stop the rest
        return _FetchOutcome(
            feed=feed,
            status="unreachable",
            http_status=None,
            parsed=None,
            error=f"{type(exc).__name__}: {exc}",
            notes=["internal poll error"],
            robots_allowed=True,
            robots_reason="not evaluated",
        )


def _max_pub(conn: sqlite3.Connection, feed_id: int | None) -> datetime | None:
    if feed_id is None:
        return None
    row = conn.execute(
        "SELECT MAX(pub_utc) AS newest FROM items WHERE feed_id = ? AND pub_utc IS NOT NULL",
        (feed_id,),
    ).fetchone()
    if row is None or row["newest"] is None:
        return None
    try:
        return resolve_now(str(row["newest"]), field="items.pub_utc")
    except ValueError:
        return None


def _max_dt(left: datetime | None, right: datetime | None) -> datetime | None:
    if left is None:
        return right
    if right is None:
        return left
    return max(left, right)


def _is_backlog(item: ParsedItem, *, first_poll: bool, now: datetime, hours: float) -> bool:
    if not first_poll:
        return False
    if item.pub_utc is None:
        # Freshness cannot be proven on a first poll; keep it out of context.
        return True
    return item.pub_utc < now - timedelta(hours=hours)


def _identity(parsed: ParsedItem) -> tuple[str, str]:
    link = (parsed.link or "").strip()
    guid = (parsed.guid or "").strip()
    if not guid:
        guid = hash_link(link) if link else hashlib.sha256(
            normalise_title(parsed.title).encode("utf-8")
        ).hexdigest()
    return guid, link


def _feed_item(
    feed: FeedConfig,
    parsed: ParsedItem,
    *,
    tagger: Tagger,
    now: datetime,
    is_backlog: bool,
) -> FeedItem:
    guid, link = _identity(parsed)
    tags = tagger.tag(parsed.title, parsed.description)
    return FeedItem(
        feed_name=feed.name,
        guid=guid,
        link=link,
        title=parsed.title,
        description=parsed.description,
        pub_utc=parsed.pub_utc,
        first_seen_utc=now,
        commodities=tags.commodities,
        themes=tags.themes,
        is_backlog=is_backlog,
    )


def run_news_collector(
    config: AppConfig,
    conn: sqlite3.Connection,
    *,
    now: datetime | str,
    dry_run: bool = False,
    logger: object | None = None,
    fetcher: Callable[..., HttpResponse] | None = None,
    cache_dir: str | Path | None = None,
    limiter: HostRateLimiter | None = None,
    retry_sleep: Callable[[float], None] | None = None,
) -> NewsCollectorResult:
    """Poll all enabled feeds once and persist new items/health.

    The only required inputs are the existing :class:`AppConfig`, an
    initialised connection and a pinned ``now``.  ``fetcher``, ``limiter`` and
    ``retry_sleep`` are injection points for offline tests and replay.
    """

    started = resolve_now(now, field="news collector now")
    log = logger or get_logger("news")
    feeds = tuple(config.enabled_feeds())
    backlog_hours = float(getattr(config.limits, "backlog_max_age_hours", DEFAULT_BACKLOG_HOURS))
    title_window = DEFAULT_TITLE_WINDOW_HOURS

    if dry_run:
        feed_ids: dict[str, int] = {}
        for feed in config.feeds:
            row = get_feed_by_name(conn, feed.name)
            if row is not None:
                feed_ids[feed.name] = int(row["id"])
    else:
        feed_ids = sync_feeds(conn, config.feeds, now=started)

    first_poll: dict[str, bool] = {}
    for feed in feeds:
        feed_id = feed_ids.get(feed.name)
        if feed_id is None:
            first_poll[feed.name] = True
        else:
            row = conn.execute("SELECT COUNT(*) AS n FROM items WHERE feed_id = ?", (feed_id,)).fetchone()
            first_poll[feed.name] = row is None or int(row["n"]) == 0

    root = Path(cache_dir).expanduser() if cache_dir is not None else _cache_root(config)
    robots_dir = root / "robots"
    news_cache = root / CONDITIONAL_CACHE_DIR
    gate = limiter or HostRateLimiter(1.0)
    if fetcher is None:
        # HttpClient applies the host gate on every hop, including redirects.
        paced_fetcher = HttpClient(user_agent=USER_AGENT, limiter=gate).fetch
    else:

        def paced_fetcher(
            url: str, *, timeout: float = DEFAULT_TIMEOUT, headers: Mapping[str, str] | None = None
        ) -> HttpResponse:
            host = ""
            try:
                parts = url.split("://", 1)[1].split("/", 1)[0]
                host = parts.rsplit("@", 1)[-1].split(":", 1)[0]
            except IndexError:
                host = ""
            gate.wait(host)
            return fetcher(url, timeout=timeout, headers=headers)

    robots = RobotsCache(
        robots_dir,
        user_agent=USER_AGENT,
        fetcher=paced_fetcher,
        persist=not dry_run,
    )
    retry_sleep = retry_sleep or time.sleep
    tagger = Tagger(config.instruments)
    deduper = Deduper(conn, window_hours=title_window)
    health = {verdict: 0 for verdict in VERDICTS}
    duplicates_by_reason = {"guid": 0, "link": 0, "title": 0}

    outcomes: list[_FetchOutcome] = []
    if feeds:
        workers = min(MAX_CONCURRENCY, len(feeds))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="news") as executor:
            futures = [
                executor.submit(
                    _guard_poll,
                    feed,
                    robots=robots,
                    fetcher=paced_fetcher,
                    retry_sleep=retry_sleep,
                    conditional=_load_conditional(news_cache, feed),
                    now=started,
                )
                for feed in feeds
            ]
            for feed, future in zip(feeds, futures):
                try:
                    outcomes.append(future.result())
                except Exception as exc:  # noqa: BLE001 - isolate an unexpected worker crash
                    outcomes.append(
                        _FetchOutcome(
                            feed=feed,
                            status="unreachable",
                            http_status=None,
                            parsed=None,
                            error=f"{type(exc).__name__}: {exc}",
                            notes=["worker crashed"],
                            robots_allowed=True,
                            robots_reason="not evaluated",
                        )
                    )

    summaries: list[FeedPollSummary] = []
    errors: list[str] = []
    total_parsed = total_new = total_duplicate = total_backlog = total_undated = 0

    for outcome in outcomes:
        feed = outcome.feed
        feed_id = feed_ids.get(feed.name)
        prior_newest = _max_pub(conn, feed_id)
        notes = list(outcome.notes)
        error = outcome.error
        status = outcome.status
        if outcome.not_modified:
            newest = prior_newest
            if newest is None:
                status = "dead"
                error = "HTTP 304 but no stored items to reuse"
            else:
                age_days = (started - newest).total_seconds() / 86400.0
                status = "stale" if age_days > STALE_AFTER_DAYS else "alive"
                error = ""
        else:
            parsed_newest = outcome.parsed.newest_item_utc if outcome.parsed is not None else None
            newest = _max_dt(prior_newest, parsed_newest)

        parsed_items = outcome.parsed.items if outcome.parsed is not None else ()
        feed_new = feed_duplicate = feed_backlog = feed_undated = 0
        for parsed in parsed_items:
            if parsed.pub_utc is None:
                feed_undated += 1
            backlog = _is_backlog(
                parsed,
                first_poll=first_poll.get(feed.name, True),
                now=started,
                hours=backlog_hours,
            )
            item = _feed_item(
                feed,
                parsed,
                tagger=tagger,
                now=started,
                is_backlog=backlog,
            )
            decision = deduper.check(item, now=started)
            if decision.duplicate:
                feed_duplicate += 1
                reason = decision.reason if decision.reason in duplicates_by_reason else "link"
                duplicates_by_reason[reason] += 1
                continue
            if dry_run:
                feed_new += 1
                if backlog:
                    feed_backlog += 1
                deduper.remember(item)
                continue
            if feed_id is None:
                feed_duplicate += 1
                duplicates_by_reason["link"] += 1
                continue
            row_id = insert_item(conn, feed_id, item, now=started)
            if row_id is None:
                feed_duplicate += 1
                reason = deduper.conflict_reason(item) or "link"
                if reason not in duplicates_by_reason:
                    reason = "link"
                duplicates_by_reason[reason] += 1
                continue
            feed_new += 1
            if backlog:
                feed_backlog += 1
            deduper.remember(item, row_id=row_id)

        if not dry_run and feed_id is not None:
            update_feed_health(
                conn,
                feed_id,
                status=status,
                checked_utc=started,
                http_status=outcome.http_status,
                newest_item_utc=newest,
                error=error or None,
            )
            if outcome.http_status is not None and 200 <= outcome.http_status < 300:
                _save_conditional(
                    news_cache,
                    feed,
                    HttpResponse(
                        url=feed.url,
                        status=outcome.http_status,
                        headers=outcome.response_headers,
                        final_url=outcome.final_url,
                    ),
                )

        health[status] = health.get(status, 0) + 1
        total_parsed += len(parsed_items)
        total_new += feed_new
        total_duplicate += feed_duplicate
        total_backlog += feed_backlog
        total_undated += feed_undated
        if error and status in ("blocked", "dead", "unreachable"):
            errors.append(f"{feed.name}: {status}: {error}")
        summary = FeedPollSummary(
            feed_name=feed.name,
            status=status,
            http_status=outcome.http_status,
            items_parsed=len(parsed_items),
            items_new=feed_new,
            items_duplicate=feed_duplicate,
            items_backlog=feed_backlog,
            items_undated=feed_undated,
            newest_item_utc=newest,
            robots_allowed=outcome.robots_allowed,
            robots_reason=outcome.robots_reason,
            error=error,
            notes=tuple(notes),
            first_poll=first_poll.get(feed.name, True),
            not_modified=outcome.not_modified,
        )
        summaries.append(summary)
        if hasattr(log, "info"):
            log.info(
                "news feed=%s status=%s http=%s parsed=%s new=%s dup=%s backlog=%s",
                feed.name,
                status,
                outcome.http_status,
                len(parsed_items),
                feed_new,
                feed_duplicate,
                feed_backlog,
            )

    # The job clock is the injected ``now``.  Reading the wall clock here made
    # a replay with a past ``--now`` report a finish instant after its data.
    finished = started
    result = NewsCollectorResult(
        started_utc=started,
        finished_utc=finished,
        dry_run=dry_run,
        feeds_enabled=len(feeds),
        feeds_polled=len(outcomes),
        items_parsed=total_parsed,
        items_new=total_new,
        items_duplicate=total_duplicate,
        items_backlog=total_backlog,
        items_undated=total_undated,
        health=health,
        duplicates_by_reason=duplicates_by_reason,
        feeds=tuple(summaries),
        errors=tuple(errors),
    )
    if hasattr(log, "info"):
        log.info(result.summary())
    return result


__all__ = [
    "CONDITIONAL_CACHE_DIR",
    "DEFAULT_BACKLOG_HOURS",
    "FETCH_ATTEMPTS",
    "FeedPollSummary",
    "MAX_CONCURRENCY",
    "NewsCollectorResult",
    "RETRY_BACKOFF_SECONDS",
    "run_news_collector",
]
