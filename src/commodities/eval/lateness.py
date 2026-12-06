"""Feed lateness, item volume and current feed health.

The two measurements the evaluation needs are:

* **lag** = ``first_seen_utc - pub_utc``, only for non-backlog items with a
  usable publication time;
* **items/day** = non-backlog items collected in the window divided by the
  window length in days.

Backlog rows are explicitly excluded and counted separately.  A feed with no
items reports ``n=0`` and ``None`` for lag, never a fabricated zero.  The p90
is nearest-rank: with ``n`` values, the ``ceil(0.9 * n)``-th smallest value.

Health is the *current* mirror in ``feeds`` (``last_status``).  Schema v1 keeps
no poll-history table, so a "status counts" figure is one count per
configured feed, not an availability percentage over time.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ._util import (
    fetch_all,
    from_iso,
    jsonable,
    median,
    percentile,
    ratio,
    round_opt,
    table_names,
    truthy,
)

#: String used when a feed has never been polled.
UNKNOWN_STATUS = "unknown"


@dataclass(frozen=True)
class FeedLateness:
    feed: str
    role: str
    enabled: bool
    item_count: int
    dated_count: int
    undated_count: int
    undated_share: float | None
    median_lag_seconds: float | None
    p90_lag_seconds: float | None
    items_per_day: float
    backlog_excluded: int
    last_status: str
    last_checked_utc: datetime | None
    newest_item_utc: datetime | None

    @property
    def name(self) -> str:
        return self.feed

    @property
    def health_status(self) -> str:
        """Alias for the current ``feeds.last_status`` mirror."""

        return self.last_status

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "feed": self.feed,
                "role": self.role,
                "enabled": self.enabled,
                "item_count": self.item_count,
                "dated_count": self.dated_count,
                "undated_count": self.undated_count,
                "undated_share": round_opt(self.undated_share),
                "median_lag_seconds": round_opt(self.median_lag_seconds, 3),
                "p90_lag_seconds": round_opt(self.p90_lag_seconds, 3),
                "items_per_day": round_opt(self.items_per_day, 4),
                "backlog_excluded": self.backlog_excluded,
                "last_status": self.last_status,
                "last_checked_utc": self.last_checked_utc,
                "newest_item_utc": self.newest_item_utc,
            }
        )


@dataclass(frozen=True)
class LatenessReport:
    window_start_utc: datetime
    window_end_utc: datetime
    days: float
    feeds: tuple[FeedLateness, ...]
    item_count: int
    dated_count: int
    undated_count: int
    undated_share: float | None
    backlog_excluded: int
    median_lag_seconds: float | None
    p90_lag_seconds: float | None
    wire_n: int
    wire_median_lag_seconds: float | None
    wire_p90_lag_seconds: float | None
    health_counts: dict[str, int]
    feeds_without_items: int
    warnings: tuple[str, ...] = ()

    @property
    def per_feed(self) -> dict[str, FeedLateness]:
        return {feed.feed: feed for feed in self.feeds}

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "window_start_utc": self.window_start_utc,
                "window_end_utc": self.window_end_utc,
                "days": round_opt(self.days, 6),
                "item_count": self.item_count,
                "dated_count": self.dated_count,
                "undated_count": self.undated_count,
                "undated_share": round_opt(self.undated_share),
                "backlog_excluded": self.backlog_excluded,
                "median_lag_seconds": round_opt(self.median_lag_seconds, 3),
                "p90_lag_seconds": round_opt(self.p90_lag_seconds, 3),
                "wire_n": self.wire_n,
                "wire_median_lag_seconds": round_opt(self.wire_median_lag_seconds, 3),
                "wire_p90_lag_seconds": round_opt(self.wire_p90_lag_seconds, 3),
                "health_counts": dict(sorted(self.health_counts.items())),
                "feeds_without_items": self.feeds_without_items,
                "feeds": [feed.to_dict() for feed in self.feeds],
                "warnings": list(self.warnings),
            }
        )


def analyse_lateness(
    conn,
    start: datetime | str,
    end: datetime | str,
) -> LatenessReport:
    """Per-feed lag/volume for non-backlog items collected in the window."""

    from ..timeutil import parse_utc

    window_start = parse_utc(start, field="lateness start")
    window_end = parse_utc(end, field="lateness end")
    if window_end <= window_start:
        raise ValueError("lateness end must be after start")
    days = (window_end - window_start).total_seconds() / 86400.0
    if days <= 0:
        days = 1.0

    tables = table_names(conn)
    if "feeds" not in tables:
        return LatenessReport(
            window_start_utc=window_start,
            window_end_utc=window_end,
            days=days,
            feeds=(),
            item_count=0,
            dated_count=0,
            undated_count=0,
            undated_share=None,
            backlog_excluded=0,
            median_lag_seconds=None,
            p90_lag_seconds=None,
            wire_n=0,
            wire_median_lag_seconds=None,
            wire_p90_lag_seconds=None,
            health_counts={},
            feeds_without_items=0,
            warnings=("feeds table is missing; lateness is unmeasured",),
        )

    feed_rows = fetch_all(
        conn,
        """
        SELECT id, name, role, enabled, last_status, last_checked_utc, newest_item_utc
        FROM feeds
        ORDER BY name
        """,
    )

    items_by_feed: dict[int, dict[str, Any]] = {}
    warnings: list[str] = []
    if "items" in tables:
        item_rows = fetch_all(
            conn,
            """
            SELECT id, feed_id, pub_utc, first_seen_utc, is_backlog
            FROM items
            WHERE first_seen_utc >= ? AND first_seen_utc <= ?
            ORDER BY feed_id, first_seen_utc, id
            """,
            (
                window_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                window_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
        )
        for row in item_rows:
            bucket = items_by_feed.setdefault(
                int(row["feed_id"]),
                {"lags": [], "items": 0, "undated": 0, "backlog": 0},
            )
            if truthy(row["is_backlog"]):
                bucket["backlog"] += 1
                continue
            bucket["items"] += 1
            pub = from_iso(row["pub_utc"])
            seen = from_iso(row["first_seen_utc"])
            if pub is None:
                bucket["undated"] += 1
                continue
            if seen is None:
                bucket["undated"] += 1
                continue
            bucket["lags"].append((seen - pub).total_seconds())
    else:
        warnings.append("items table is missing; lateness is unmeasured")

    feeds: list[FeedLateness] = []
    all_lags: list[float] = []
    wire_lags: list[float] = []
    health_counts: dict[str, int] = {}
    feeds_without_items = 0
    total_items = 0
    total_dated = 0
    total_undated = 0
    total_backlog = 0

    for row in feed_rows:
        feed_id = int(row["id"])
        bucket = items_by_feed.get(
            feed_id, {"lags": [], "items": 0, "undated": 0, "backlog": 0}
        )
        lags = [float(value) for value in bucket["lags"]]
        item_count = int(bucket["items"])
        undated = int(bucket["undated"])
        backlog = int(bucket["backlog"])
        status = str(row["last_status"] or UNKNOWN_STATUS).strip().casefold()
        role = str(row["role"] or "").strip().casefold()
        enabled = truthy(row["enabled"])
        if item_count == 0:
            feeds_without_items += 1
        health_counts[status] = health_counts.get(status, 0) + 1
        all_lags.extend(lags)
        if role == "wire":
            wire_lags.extend(lags)
        total_items += item_count
        total_dated += len(lags)
        total_undated += undated
        total_backlog += backlog
        feeds.append(
            FeedLateness(
                feed=str(row["name"]),
                role=role,
                enabled=enabled,
                item_count=item_count,
                dated_count=len(lags),
                undated_count=undated,
                undated_share=ratio(undated, item_count),
                median_lag_seconds=median(lags),
                p90_lag_seconds=percentile(lags, 0.90),
                items_per_day=item_count / days,
                backlog_excluded=backlog,
                last_status=status,
                last_checked_utc=from_iso(row["last_checked_utc"]),
                newest_item_utc=from_iso(row["newest_item_utc"]),
            )
        )

    if total_items == 0:
        warnings.append("no non-backlog items in the window (n=0)")
    if total_undated:
        warnings.append(
            f"{total_undated} non-backlog item(s) had no parseable publish time"
        )
    if not feed_rows:
        warnings.append("no feeds configured (n=0)")

    return LatenessReport(
        window_start_utc=window_start,
        window_end_utc=window_end,
        days=days,
        feeds=tuple(feeds),
        item_count=total_items,
        dated_count=total_dated,
        undated_count=total_undated,
        undated_share=ratio(total_undated, total_items),
        backlog_excluded=total_backlog,
        median_lag_seconds=median(all_lags),
        p90_lag_seconds=percentile(all_lags, 0.90),
        wire_n=len(wire_lags),
        wire_median_lag_seconds=median(wire_lags),
        wire_p90_lag_seconds=percentile(wire_lags, 0.90),
        health_counts=dict(sorted(health_counts.items())),
        feeds_without_items=feeds_without_items,
        warnings=tuple(warnings),
    )


#: Alias for callers that name the section first.
build_lateness_report = analyse_lateness


__all__ = [
    "FeedLateness",
    "LatenessReport",
    "UNKNOWN_STATUS",
    "analyse_lateness",
    "build_lateness_report",
]
