"""RFC 9309 robots.txt handling for feed collection.

Policy implemented here:

* ``*`` wildcards and a trailing ``$`` anchor in rule paths;
* the longest matching pattern wins, and ``Allow`` beats ``Disallow`` on a tie;
* groups are selected by the most specific matching User-Agent token, falling
  back to ``*``; matching groups are merged;
* ``2xx`` rules are parsed, ``4xx`` means *unavailable* and therefore allow;
* ``5xx`` and network failures mean *unreachable* and therefore a temporary
  disallow (RFC 9309 section 2.3.1.3);
* redirects are followed (same or cross authority, up to five hops);
* one cache entry per host, TTL 24 hours, persisted as JSON under
  ``var/cache/robots/`` by default.

Only ``<scheme>://<host>/robots.txt`` is fetched.  No article page is ever
requested by this module.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .http import (
    ROBOTS_TIMEOUT,
    USER_AGENT,
    HttpClient,
    HttpResponse,
    header,
)

ROBOTS_TTL_SECONDS = 24 * 60 * 60
MAX_ROBOTS_REDIRECTS = 5


@dataclass(frozen=True, slots=True)
class RobotsDecision:
    allowed: bool
    reason: str
    robots_url: str
    http_status: int | None = None
    cached: bool = False


@dataclass(frozen=True, slots=True)
class RobotsRules:
    """Parsed and selected rules for one crawler identity."""

    rules: tuple[tuple[bool, str], ...] = ()  # (allow, pattern)

    def decide(self, path: str) -> tuple[bool, str]:
        best: tuple[tuple[int, int], bool, str] | None = None
        for allow, pattern in self.rules:
            if not _pattern_matches(pattern, path):
                continue
            length = len(pattern[:-1] if pattern.endswith("$") else pattern)
            key = (length, 1 if allow else 0)
            if best is None or key > best[0]:
                best = (key, allow, pattern)
        if best is None:
            return True, "no matching robots.txt rule"
        _key, allow, pattern = best
        verb = "allows" if allow else "disallows"
        return allow, f"robots.txt {verb} pattern {pattern!r}"


def _pattern_matches(pattern: str, path: str) -> bool:
    if not pattern:
        return False
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    regex = "".join(".*" if char == "*" else re.escape(char) for char in body)
    return re.match("^" + regex + ("$" if anchored else ""), path) is not None


def _agent_matches(agent: str, user_agent: str) -> bool:
    agent = agent.strip().lower()
    if not agent or agent == "*":
        return False
    return agent in user_agent.lower()


def parse_robots(text: str, *, user_agent: str = USER_AGENT) -> RobotsRules:
    """Parse robots.txt and select the group(s) that apply to ``user_agent``."""

    groups: list[tuple[tuple[str, ...], tuple[tuple[bool, str], ...]]] = []
    agents: list[str] = []
    rules: list[tuple[bool, str]] = []

    def flush() -> None:
        nonlocal agents, rules
        if agents:
            groups.append((tuple(agents), tuple(rules)))
        agents = []
        rules = []

    for raw_line in text.lstrip("\ufeff").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip().lower()
        value = value.strip()
        if key == "user-agent":
            if rules:
                flush()
            if value:
                agents.append(value.lower())
        elif key in ("allow", "disallow") and agents:
            if value:
                rules.append((key == "allow", value))
    flush()

    specific: list[tuple[int, tuple[tuple[str, ...], tuple[tuple[bool, str], ...]]]] = []
    for group_agents, group_rules in groups:
        for agent in group_agents:
            if agent != "*" and _agent_matches(agent, user_agent):
                specific.append((len(agent), (group_agents, group_rules)))
                break
    if specific:
        longest = max(length for length, _group in specific)
        selected = [group for length, group in specific if length == longest]
    else:
        selected = [group for group in groups if "*" in group[0]]

    merged: list[tuple[bool, str]] = []
    for _group_agents, group_rules in selected:
        merged.extend(group_rules)
    return RobotsRules(tuple(merged))


@dataclass(frozen=True, slots=True)
class _CacheEntry:
    robots_url: str
    status: int | None
    body: str
    fetched_at: float
    expires_at: float


def _safe_host_key(netloc: str) -> str:
    readable = re.sub(r"[^a-z0-9._-]+", "_", netloc.lower()).strip("_") or "host"
    digest = hashlib.sha256(netloc.lower().encode("utf-8")).hexdigest()[:12]
    return f"{readable[:80]}-{digest}"


class RobotsCache:
    """Per-host robots.txt cache with RFC 9309 decisions."""

    def __init__(
        self,
        cache_dir: str | Path = Path("var/cache/robots"),
        *,
        ttl_seconds: float = ROBOTS_TTL_SECONDS,
        timeout: float = ROBOTS_TIMEOUT,
        user_agent: str = USER_AGENT,
        fetcher: Callable[..., HttpResponse] | None = None,
        clock: Callable[[], float] = time.time,
        persist: bool = True,
    ) -> None:
        self.cache_dir = Path(cache_dir).expanduser()
        self.ttl_seconds = float(ttl_seconds)
        self.timeout = float(timeout)
        self.user_agent = user_agent
        self._clock = clock
        self.persist = persist
        self._fetcher = fetcher or HttpClient(user_agent=user_agent).fetch
        self._memory: dict[str, _CacheEntry] = {}
        self._lock = threading.RLock()
        self._host_locks: dict[str, threading.Lock] = {}

    # -- public API -----------------------------------------------------

    def check_allowed(self, url: str) -> tuple[bool, str, str]:
        """Return ``(allowed, reason, robots_url)`` for a feed URL."""

        decision = self.check(url)
        return decision.allowed, decision.reason, decision.robots_url

    def check(self, url: str) -> RobotsDecision:
        parts = urllib.parse.urlsplit(url)
        scheme = parts.scheme.lower()
        netloc = parts.netloc.lower()
        if scheme not in ("http", "https") or not netloc:
            return RobotsDecision(False, f"invalid http(s) URL {url!r}", "")
        robots_url = f"{scheme}://{netloc}/robots.txt"
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")

        entry = self._get_cached(netloc, robots_url)
        if entry is not None:
            return self._decide(entry, robots_url, path, cached=True)

        # One fetch per host even when several same-host feeds hit a cold cache
        # in parallel.  Different hosts still proceed independently.
        with self._host_lock(netloc):
            entry = self._get_cached(netloc, robots_url)
            if entry is not None:
                return self._decide(entry, robots_url, path, cached=True)

            response = self._fetch_robots(robots_url)
            if response.status is None:
                reason = (
                    f"robots.txt unreachable ({response.error or 'network error'}) "
                    "-> temporary disallow"
                )
                return RobotsDecision(False, reason, robots_url, None, False)
            if 500 <= response.status < 600:
                reason = f"robots.txt HTTP {response.status} (server error) -> temporary disallow"
                return RobotsDecision(False, reason, robots_url, response.status, False)
            if 200 <= response.status < 300:
                text = response.body.decode("utf-8", "replace")
                entry = _CacheEntry(
                    robots_url=robots_url,
                    status=response.status,
                    body=text,
                    fetched_at=self._clock(),
                    expires_at=self._clock() + self.ttl_seconds,
                )
                self._store(netloc, entry)
                return self._decide(entry, robots_url, path, cached=False)
            if 400 <= response.status < 500:
                entry = _CacheEntry(
                    robots_url=robots_url,
                    status=response.status,
                    body="",
                    fetched_at=self._clock(),
                    expires_at=self._clock() + self.ttl_seconds,
                )
                self._store(netloc, entry)
                return self._decide(entry, robots_url, path, cached=False)
            # Anything else (for example an unfollowable 3xx) is treated as
            # unavailable, which RFC 9309 maps to allow.
            entry = _CacheEntry(
                robots_url=robots_url,
                status=response.status,
                body="",
                fetched_at=self._clock(),
                expires_at=self._clock() + self.ttl_seconds,
            )
            self._store(netloc, entry)
            return self._decide(entry, robots_url, path, cached=False)

    # -- internals ------------------------------------------------------

    def _decide(self, entry: _CacheEntry, robots_url: str, path: str, *, cached: bool) -> RobotsDecision:
        status = entry.status
        if status is not None and 400 <= status < 500:
            allowed = True
            reason = f"robots.txt HTTP {status} (unavailable) -> allow"
        elif status is not None and 200 <= status < 300:
            rules = parse_robots(entry.body, user_agent=self.user_agent)
            allowed, detail = rules.decide(path)
            reason = detail
        else:
            allowed = True
            reason = "robots.txt unavailable -> allow"
        if cached:
            reason = f"{reason} [cached]"
        return RobotsDecision(allowed, reason, robots_url, status, cached)

    def _host_lock(self, netloc: str) -> threading.Lock:
        with self._lock:
            return self._host_locks.setdefault(netloc, threading.Lock())

    def _cache_path(self, netloc: str) -> Path:
        return self.cache_dir / f"{_safe_host_key(netloc)}.json"

    def _get_cached(self, netloc: str, robots_url: str) -> _CacheEntry | None:
        now = self._clock()
        with self._lock:
            entry = self._memory.get(netloc)
            if entry is not None:
                if entry.expires_at > now and entry.robots_url == robots_url:
                    return entry
                self._memory.pop(netloc, None)
        if not self.persist:
            return None
        path = self._cache_path(netloc)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        try:
            entry = _CacheEntry(
                robots_url=str(raw["robots_url"]),
                status=int(raw["status"]) if raw.get("status") is not None else None,
                body=str(raw.get("body", "")),
                fetched_at=float(raw["fetched_at"]),
                expires_at=float(raw["expires_at"]),
            )
        except (KeyError, TypeError, ValueError):
            return None
        if entry.robots_url != robots_url or entry.expires_at <= now:
            return None
        with self._lock:
            self._memory[netloc] = entry
        return entry

    def _store(self, netloc: str, entry: _CacheEntry) -> None:
        with self._lock:
            self._memory[netloc] = entry
        if not self.persist:
            return
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            path = self._cache_path(netloc)
            payload = {
                "robots_url": entry.robots_url,
                "status": entry.status,
                "body": entry.body,
                "fetched_at": entry.fetched_at,
                "expires_at": entry.expires_at,
                "user_agent": self.user_agent,
            }
            temporary = path.with_suffix(path.suffix + ".tmp")
            temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            temporary.replace(path)
        except OSError:
            # A read-only cache directory must not break feed collection; the
            # in-memory entry still serves this run.
            return

    def _fetch_robots(self, robots_url: str) -> HttpResponse:
        current = robots_url
        for _hop in range(MAX_ROBOTS_REDIRECTS + 1):
            response = self._fetcher(
                current,
                timeout=self.timeout,
                headers={"User-Agent": self.user_agent, "Accept": "text/plain, */*;q=0.8"},
            )
            location = header(response.headers, "location")
            if response.status in (301, 302, 303, 307, 308) and location:
                current = urllib.parse.urljoin(current, location)
                continue
            return response
        return HttpResponse(
            url=robots_url,
            status=None,
            final_url=current,
            error="too many robots.txt redirects",
        )


__all__ = [
    "MAX_ROBOTS_REDIRECTS",
    "ROBOTS_TTL_SECONDS",
    "RobotsCache",
    "RobotsDecision",
    "RobotsRules",
    "parse_robots",
]
