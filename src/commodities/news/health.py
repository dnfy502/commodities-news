"""Feed health classification and the heartbeat's stale-feed query.

Verdicts keep the three failure meanings separate; a local network failure is
never recorded as ``dead``.

* ``alive``: parsed, at least one item, newest item <= 7 days old (or undated);
* ``stale``: parsed but the newest dated item is more than 7 days old;
* ``blocked``: robots disallowed, or HTTP 401/403/429/451;
* ``dead``: HTTP 404/410, non-XML/non-feed body, or a parsed feed with 0 items;
* ``unreachable``: the host's network failed, or a server-side 5xx persisted
  after retries (temporary, not proof the feed is dead).

No email is sent from this module.  The heartbeat consumes
:func:`feeds_stale_since` and decides what to do.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..models import FeedVerdict
from ..timeutil import parse_utc, resolve_now

STALE_AFTER_DAYS = 7.0
BLOCKED_HTTP_STATUSES = frozenset({401, 403, 429, 451})
DEAD_HTTP_STATUSES = frozenset({404, 410})
DEFAULT_STALE_ALERT_HOURS = 24.0

VERDICTS: tuple[FeedVerdict, ...] = ("alive", "stale", "blocked", "dead", "unreachable")


def classify_verdict(
    *,
    now: datetime | None = None,
    robots_allowed: bool = True,
    http_status: int | None = None,
    parse_ok: bool = True,
    item_count: int = 0,
    newest_item_utc: datetime | None = None,
    network_error: bool | None = None,
    error: str = "",
    stale_after_days: float = STALE_AFTER_DAYS,
) -> FeedVerdict:
    """Return one of ``alive|stale|blocked|dead|unreachable``.

    ``network_error`` is true only when no HTTP response was received.  A 5xx
    response after retries is also treated as temporary ``unreachable`` rather
    than ``dead``.  A parsed feed with no dates is ``alive`` because freshness
    cannot be measured; callers should record the undated count in notes.
    """

    instant = resolve_now(now)
    if not robots_allowed:
        return "blocked"
    if network_error is None:
        network_error = http_status is None
    if network_error:
        return "unreachable"
    if http_status in BLOCKED_HTTP_STATUSES:
        return "blocked"
    if http_status in DEAD_HTTP_STATUSES:
        return "dead"
    if http_status is not None and http_status >= 500:
        return "unreachable"
    if http_status is not None and http_status >= 400:
        return "dead"
    if not parse_ok:
        return "dead"
    if item_count <= 0:
        return "dead"
    if newest_item_utc is None:
        return "alive"
    newest = resolve_now(newest_item_utc, field="newest_item_utc")
    age = instant - newest
    if age > timedelta(days=stale_after_days):
        return "stale"
    return "alive"


@dataclass(frozen=True, slots=True)
class StaleFeed:
    feed_id: int
    name: str
    last_status: str | None
    last_checked_utc: datetime | None
    newest_item_utc: datetime | None
    age_hours: float | None
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "feed_id": self.feed_id,
            "name": self.name,
            "last_status": self.last_status,
            "last_checked_utc": self.last_checked_utc.isoformat().replace("+00:00", "Z")
            if self.last_checked_utc
            else None,
            "newest_item_utc": self.newest_item_utc.isoformat().replace("+00:00", "Z")
            if self.newest_item_utc
            else None,
            "age_hours": round(self.age_hours, 1) if self.age_hours is not None else None,
            "reason": self.reason,
        }


def _parse_optional(value: object) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return parse_utc(text, field="feed health timestamp")
    except ValueError:
        return None


def feeds_stale_since(
    conn: sqlite3.Connection,
    hours: float = DEFAULT_STALE_ALERT_HOURS,
    *,
    now: datetime | None = None,
) -> tuple[StaleFeed, ...]:
    """Enabled feeds with no item newer than ``hours``.

    The newest signal is the largest of the health mirror's
    ``newest_item_utc``, the newest stored ``items.pub_utc`` and the newest
    ``items.first_seen_utc``.  Feeds that have never produced an item are
    included with ``age_hours=None`` so the heartbeat can flag them rather than
    silently treating them as fresh.
    """

    if hours < 0:
        raise ValueError("hours must be >= 0")
    instant = resolve_now(now)
    cutoff = instant - timedelta(hours=hours)
    rows = conn.execute(
        """
        SELECT f.id, f.name, f.last_status, f.last_checked_utc, f.newest_item_utc,
               (SELECT MAX(i.pub_utc) FROM items i WHERE i.feed_id = f.id) AS max_pub,
               (SELECT MAX(i.first_seen_utc) FROM items i WHERE i.feed_id = f.id) AS max_seen
        FROM feeds f
        WHERE f.enabled = 1
        ORDER BY f.name
        """
    ).fetchall()
    stale: list[StaleFeed] = []
    for row in rows:
        candidates = [
            _parse_optional(row["newest_item_utc"]),
            _parse_optional(row["max_pub"]),
            _parse_optional(row["max_seen"]),
        ]
        present = [value for value in candidates if value is not None]
        newest = max(present) if present else None
        if newest is None:
            stale.append(
                StaleFeed(
                    feed_id=int(row["id"]),
                    name=str(row["name"]),
                    last_status=row["last_status"],
                    last_checked_utc=_parse_optional(row["last_checked_utc"]),
                    newest_item_utc=None,
                    age_hours=None,
                    reason="no items stored",
                )
            )
            continue
        if newest < cutoff:
            age_hours = (instant - newest).total_seconds() / 3600.0
            stale.append(
                StaleFeed(
                    feed_id=int(row["id"]),
                    name=str(row["name"]),
                    last_status=row["last_status"],
                    last_checked_utc=_parse_optional(row["last_checked_utc"]),
                    newest_item_utc=newest,
                    age_hours=age_hours,
                    reason=f"newest item {age_hours:.1f}h old",
                )
            )
    return tuple(stale)


__all__ = [
    "BLOCKED_HTTP_STATUSES",
    "DEAD_HTTP_STATUSES",
    "DEFAULT_STALE_ALERT_HOURS",
    "STALE_AFTER_DAYS",
    "StaleFeed",
    "VERDICTS",
    "classify_verdict",
    "feeds_stale_since",
]
