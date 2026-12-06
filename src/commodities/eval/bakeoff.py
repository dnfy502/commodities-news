"""Feed bake-off: which feeds are worth keeping for the 14-day dry run.

Per feed the report records availability, lag, items/day, relevance rate,
first-to-publish share and coverage of the ten largest moves.  It recommends
one of four labels only when the sample can support a comparison:

* ``trigger``   - fast, relevant, and covers the big moves;
* ``headline``  - relevant and covers moves, but slower than a trigger feed;
* ``context``   - relevant background, not a move-coverage feed;
* ``noise``     - little relevance and no move coverage.

With fewer than 20 non-backlog items or fewer than ten measurable moves, no
label is recommended; the field says ``insufficient data (n=...)``.

First-to-publish
----------------
Titles are clustered with the news collector's 0.9 token-set Jaccard rule (and
exact ``title_norm`` groups).  A cluster counts only when it contains items
from at least two feeds.  The feed with the earliest ``first_seen_utc`` in the
cluster is first to publish.  An exact tie credits no feed and is reported as a
tie; it is not resolved by an arbitrary alphabetical rule.

Move coverage
-------------
For each of the ten largest moves, a feed gets credit when it stored a
non-backlog item tagged to that instrument whose publication time falls in the
spec's context window: 3 hours before the move start to 30 minutes after the
move end.  The rate is hits / number of measurable top moves.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import combinations
from typing import Any

from ..models import normalise_title
from ._util import (
    fetch_all,
    format_seconds,
    from_iso,
    jsonable,
    median,
    percentile,
    ratio,
    render_markdown_table,
    round_opt,
    safe_json,
    table_names,
    truthy,
    wrap_lines,
)
from .moves import TOP_MOVES, MovesReport, analyse_moves

#: Context pack look-back from the spec.
CONTEXT_LOOKBACK_HOURS = 3.0

#: Context pack look-ahead from the spec.
CONTEXT_LOOKAHEAD_MINUTES = 30

#: Near-duplicate title threshold used by news/dedupe.py.
TITLE_JACCARD_THRESHOLD = 0.9

#: A one-word addition keeps Jaccard below 0.9 but containment at 1.0; this
#: second threshold catches those near-duplicates without merging two stories
#: that merely share a topic word.
TITLE_CONTAINMENT_THRESHOLD = 0.9

#: Near-duplicate comparison window (matches the collector's title window).
TITLE_WINDOW_HOURS = 36.0

#: A feed label needs at least this many non-backlog items ...
MIN_ITEMS_FOR_LABEL = 20

#: ... and this many measurable moves.
MIN_MOVES_FOR_LABEL = 10

#: Upper bound on fuzzy pair comparisons in one bake-off.
MAX_PAIR_CHECKS = 250_000

#: Label thresholds (documented in docs/EVAL.md).
TRIGGER_LAG_SECONDS = 30 * 60
HEADLINE_LAG_SECONDS = 3 * 60 * 60
TRIGGER_RELEVANCE = 0.50
HEADLINE_RELEVANCE = 0.30
CONTEXT_RELEVANCE = 0.20
TRIGGER_COVERAGE = 0.50
HEADLINE_COVERAGE = 0.30
CONTEXT_COVERAGE = 0.20


@dataclass(frozen=True)
class FeedBakeoff:
    feed: str
    role: str
    enabled: bool
    available: bool
    last_status: str
    item_count: int
    dated_count: int
    undated_count: int
    undated_share: float | None
    median_lag_seconds: float | None
    p90_lag_seconds: float | None
    items_per_day: float
    backlog_excluded: int
    relevance_rate: float | None
    tagged_items: int
    first_publish_clusters: int
    first_publish_wins: int
    first_publish_ties: int
    first_publish_share: float | None
    first_publish_share_all: float | None
    move_hits: int
    move_coverage: float | None
    label: str
    label_reason: str
    sample_sufficient: bool

    @property
    def name(self) -> str:
        return self.feed

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "feed": self.feed,
                "role": self.role,
                "enabled": self.enabled,
                "available": self.available,
                "last_status": self.last_status,
                "item_count": self.item_count,
                "dated_count": self.dated_count,
                "undated_count": self.undated_count,
                "undated_share": round_opt(self.undated_share),
                "median_lag_seconds": round_opt(self.median_lag_seconds, 3),
                "p90_lag_seconds": round_opt(self.p90_lag_seconds, 3),
                "items_per_day": round_opt(self.items_per_day, 4),
                "backlog_excluded": self.backlog_excluded,
                "relevance_rate": round_opt(self.relevance_rate),
                "tagged_items": self.tagged_items,
                "first_publish_clusters": self.first_publish_clusters,
                "first_publish_wins": self.first_publish_wins,
                "first_publish_ties": self.first_publish_ties,
                "first_publish_share": round_opt(self.first_publish_share),
                "first_publish_share_all": round_opt(self.first_publish_share_all),
                "move_hits": self.move_hits,
                "move_coverage": round_opt(self.move_coverage),
                "label": self.label,
                "label_reason": self.label_reason,
                "sample_sufficient": self.sample_sufficient,
            }
        )


@dataclass(frozen=True)
class BakeoffReport:
    window_start_utc: datetime
    window_end_utc: datetime
    days: float
    moves_sample: int
    feeds: tuple[FeedBakeoff, ...]
    clusters: int
    tie_clusters: int
    sample_sufficient: bool
    trigger_feeds: tuple[str, ...]
    headline_feeds: tuple[str, ...]
    context_feeds: tuple[str, ...]
    noise_feeds: tuple[str, ...]
    warnings: tuple[str, ...] = ()

    @property
    def per_feed(self) -> dict[str, FeedBakeoff]:
        return {feed.feed: feed for feed in self.feeds}

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "window_start_utc": self.window_start_utc,
                "window_end_utc": self.window_end_utc,
                "days": round_opt(self.days, 6),
                "moves_sample": self.moves_sample,
                "clusters": self.clusters,
                "tie_clusters": self.tie_clusters,
                "sample_sufficient": self.sample_sufficient,
                "trigger_feeds": list(self.trigger_feeds),
                "headline_feeds": list(self.headline_feeds),
                "context_feeds": list(self.context_feeds),
                "noise_feeds": list(self.noise_feeds),
                "feeds": [feed.to_dict() for feed in self.feeds],
                "warnings": list(self.warnings),
            }
        )

    def to_markdown(self) -> str:
        lines = ["# Feed bake-off", ""]
        lines.extend(
            wrap_lines(
                f"Window: {self.window_start_utc.strftime('%Y-%m-%dT%H:%M:%SZ')} to "
                f"{self.window_end_utc.strftime('%Y-%m-%dT%H:%M:%SZ')} "
                f"({self.days:.1f} days)"
            )
        )
        lines.extend(
            wrap_lines(
                f"Measurable top moves: {self.moves_sample}; near-duplicate clusters: "
                f"{self.clusters} ({self.tie_clusters} tie(s))"
            )
        )
        lines.append("")
        if not self.sample_sufficient:
            for line in wrap_lines(
                "Sample too small for a feed-label recommendation. "
                f"Needs at least {MIN_ITEMS_FOR_LABEL} items per feed and "
                f"{MIN_MOVES_FOR_LABEL} measurable moves.",
            ):
                lines.append(line)
            lines.append("")

        lines.append("## Volume and lag")
        lines.append("")
        rows = [
            [
                feed.feed,
                feed.last_status,
                feed.item_count,
                f"{feed.items_per_day:.2f}",
                format_seconds(feed.median_lag_seconds),
                format_seconds(feed.p90_lag_seconds),
                f"{feed.undated_share:.0%}" if feed.undated_share is not None else "n/a",
            ]
            for feed in self.feeds
        ]
        if rows:
            lines.extend(
                render_markdown_table(
                    ["Feed", "Status", "Items", "/day", "Median", "p90", "Undated"],
                    rows,
                )
            )
        else:
            lines.append("No feeds configured (n=0).")
        lines.append("")

        lines.append("## Relevance, coverage and label")
        lines.append("")
        rows = [
            [
                feed.feed,
                f"{feed.relevance_rate:.0%}" if feed.relevance_rate is not None else "n/a",
                f"{feed.move_hits}/{self.moves_sample}" if self.moves_sample else "n/a",
                (
                    f"{feed.first_publish_share:.0%}"
                    if feed.first_publish_share is not None
                    else "n/a"
                ),
                feed.label,
            ]
            for feed in self.feeds
        ]
        if rows:
            lines.extend(
                render_markdown_table(
                    ["Feed", "Relevance", "Moves", "First", "Label"], rows
                )
            )
        else:
            lines.append("No feeds to label (n=0).")
        lines.append("")

        groups = [
            ("Trigger candidates", self.trigger_feeds),
            ("Headline candidates", self.headline_feeds),
            ("Context candidates", self.context_feeds),
            ("Noise candidates", self.noise_feeds),
        ]
        for heading, feeds in groups:
            if feeds:
                for line in wrap_lines(f"- {heading}: {', '.join(feeds)}"):
                    lines.append(line)
        if self.warnings:
            lines.append("")
            lines.append("## Notes")
            lines.append("")
            for warning in self.warnings:
                for line in wrap_lines(f"- {warning}"):
                    lines.append(line)
        return "\n".join(lines) + "\n"

    def to_json(self) -> str:
        import json

        return json.dumps(jsonable(self.to_dict()), ensure_ascii=False, sort_keys=True, indent=2) + "\n"


@dataclass(frozen=True)
class _Item:
    id: int
    feed_id: int
    feed_name: str
    title: str
    title_norm: str
    pub_utc: datetime | None
    first_seen_utc: datetime | None
    commodities: tuple[str, ...]
    is_backlog: bool


class _UnionFind:
    def __init__(self, size: int) -> None:
        self.parent = list(range(size))
        self.rank = [0] * size

    def find(self, value: int) -> int:
        parent = self.parent[value]
        if parent != value:
            self.parent[value] = self.find(parent)
        return self.parent[value]

    def union(self, left: int, right: int) -> None:
        root_left = self.find(left)
        root_right = self.find(right)
        if root_left == root_right:
            return
        if self.rank[root_left] < self.rank[root_right]:
            root_left, root_right = root_right, root_left
        self.parent[root_right] = root_left
        if self.rank[root_left] == self.rank[root_right]:
            self.rank[root_left] += 1


def _tokens(title_norm: str) -> frozenset[str]:
    return frozenset(token for token in title_norm.split() if token)


def _jaccard(left: frozenset[str], right: frozenset[str]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _near_duplicate(left: frozenset[str], right: frozenset[str]) -> bool:
    shared = len(left & right)
    if shared == 0:
        return False
    if shared / len(left | right) >= TITLE_JACCARD_THRESHOLD:
        return True
    shorter = min(len(left), len(right))
    return shorter >= 4 and shared / shorter >= TITLE_CONTAINMENT_THRESHOLD


def _cluster_time(item: _Item) -> datetime | None:
    return item.first_seen_utc or item.pub_utc


def _build_clusters(items: list[_Item]) -> tuple[list[list[_Item]], int, tuple[str, ...]]:
    """Group near-duplicate titles across feeds.

    Returns ``(clusters_with_two_or_more_feeds, tie_count, warnings)``.  A
    cluster records only the items that make it multi-feed-relevant; callers
    use it for first-to-publish credit.
    """

    indexed = [
        (index, item)
        for index, item in enumerate(items)
        if item.title_norm and _cluster_time(item) is not None
    ]
    if len(indexed) < 2:
        return [], 0, ()

    ordered = [item for _, item in indexed]
    union = _UnionFind(len(ordered))

    by_title: dict[str, list[int]] = {}
    for position, item in enumerate(ordered):
        by_title.setdefault(item.title_norm, []).append(position)
    for group in by_title.values():
        group.sort(key=lambda position: (_cluster_time(ordered[position]), position))
        for left, right in zip(group, group[1:]):
            left_time = _cluster_time(ordered[left])
            right_time = _cluster_time(ordered[right])
            if left_time is not None and right_time is not None:
                if abs((left_time - right_time).total_seconds()) > TITLE_WINDOW_HOURS * 3600:
                    continue
            union.union(left, right)

    inverted: dict[str, list[int]] = {}
    for position, item in enumerate(ordered):
        for token in _tokens(item.title_norm):
            inverted.setdefault(token, []).append(position)

    warnings: list[str] = []
    checks = 0
    visited = 0
    seen_pairs: set[tuple[int, int]] = set()
    for token in sorted(inverted):
        bucket = inverted[token]
        for left, right in combinations(bucket, 2):
            visited += 1
            if visited > MAX_PAIR_CHECKS:
                warnings.append(
                    f"near-duplicate comparison stopped after {MAX_PAIR_CHECKS} candidate pairs"
                )
                break
            pair = (left, right)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            left_item = ordered[left]
            right_item = ordered[right]
            if left_item.feed_id == right_item.feed_id:
                continue
            left_time = _cluster_time(left_item)
            right_time = _cluster_time(right_item)
            if left_time is not None and right_time is not None:
                if abs((left_time - right_time).total_seconds()) > TITLE_WINDOW_HOURS * 3600:
                    continue
            checks += 1
            if _near_duplicate(
                _tokens(left_item.title_norm), _tokens(right_item.title_norm)
            ):
                union.union(left, right)
        if visited > MAX_PAIR_CHECKS:
            break

    grouped: dict[int, list[_Item]] = {}
    for position, item in enumerate(ordered):
        grouped.setdefault(union.find(position), []).append(item)

    clusters: list[list[_Item]] = []
    ties = 0
    for raw in grouped.values():
        if len({item.feed_id for item in raw}) < 2:
            continue
        raw.sort(key=lambda item: (item.first_seen_utc or item.pub_utc, item.id))
        clusters.append(raw)
        times = [item.first_seen_utc or item.pub_utc for item in raw]
        earliest = min(times)
        winners = {
            item.feed_id
            for item in raw
            if (item.first_seen_utc or item.pub_utc) == earliest
        }
        if len(winners) > 1:
            ties += 1
    clusters.sort(key=lambda cluster: (cluster[0].first_seen_utc or cluster[0].pub_utc, cluster[0].id))
    return clusters, ties, tuple(warnings)


def _parse_tags(value: Any) -> tuple[str, ...]:
    raw = safe_json(value)
    if not isinstance(raw, (list, tuple)):
        return ()
    tags: list[str] = []
    for item in raw:
        text = str(item).strip().casefold()
        if text:
            tags.append(text)
    return tuple(dict.fromkeys(tags))


def _load_items(
    conn,
    start: datetime,
    end: datetime,
) -> tuple[list[_Item], int, tuple[str, ...]]:
    tables = table_names(conn)
    if "items" not in tables or "feeds" not in tables:
        return [], 0, ("items/feeds tables are missing; bake-off is unmeasured",)
    rows = fetch_all(
        conn,
        """
        SELECT i.id, i.feed_id, f.name AS feed_name, i.title, i.title_norm,
               i.pub_utc, i.first_seen_utc, i.commodities, i.is_backlog
        FROM items i
        JOIN feeds f ON f.id = i.feed_id
        WHERE i.first_seen_utc >= ? AND i.first_seen_utc <= ?
        ORDER BY i.id
        """,
        (start.strftime("%Y-%m-%dT%H:%M:%SZ"), end.strftime("%Y-%m-%dT%H:%M:%SZ")),
    )
    items: list[_Item] = []
    backlog = 0
    malformed = 0
    for row in rows:
        if truthy(row["is_backlog"]):
            backlog += 1
            continue
        title = str(row["title"] or "")
        title_norm = str(row["title_norm"] or "").strip() or normalise_title(title)
        first_seen = from_iso(row["first_seen_utc"])
        pub = from_iso(row["pub_utc"])
        if first_seen is None:
            malformed += 1
            continue
        items.append(
            _Item(
                id=int(row["id"]),
                feed_id=int(row["feed_id"]),
                feed_name=str(row["feed_name"]),
                title=title,
                title_norm=title_norm,
                pub_utc=pub,
                first_seen_utc=first_seen,
                commodities=_parse_tags(row["commodities"]),
                is_backlog=False,
            )
        )
    warnings = []
    if malformed:
        warnings.append(f"{malformed} item(s) had no parseable first_seen_utc")
    return items, backlog, tuple(warnings)


def _label_for(
    *,
    item_count: int,
    moves_sample: int,
    relevance: float | None,
    median_lag: float | None,
    coverage: float | None,
    first_share: float | None,
) -> tuple[str, str, bool]:
    sufficient = item_count >= MIN_ITEMS_FOR_LABEL and moves_sample >= MIN_MOVES_FOR_LABEL
    if not sufficient:
        missing = []
        if item_count < MIN_ITEMS_FOR_LABEL:
            missing.append(f"{item_count} items < {MIN_ITEMS_FOR_LABEL}")
        if moves_sample < MIN_MOVES_FOR_LABEL:
            missing.append(f"{moves_sample} moves < {MIN_MOVES_FOR_LABEL}")
        return (
            f"insufficient data (n={item_count})",
            "; ".join(missing),
            False,
        )

    relevance_value = relevance or 0.0
    coverage_value = coverage or 0.0
    first_value = first_share or 0.0
    if relevance_value < CONTEXT_RELEVANCE and coverage_value == 0.0:
        return "noise", "relevance below 20% and no top-move coverage", True
    if (
        median_lag is not None
        and median_lag <= TRIGGER_LAG_SECONDS
        and relevance_value >= TRIGGER_RELEVANCE
        and coverage_value >= TRIGGER_COVERAGE
    ):
        return "trigger", "fast, relevant and covers at least half the top moves", True
    if (
        median_lag is not None
        and median_lag <= HEADLINE_LAG_SECONDS
        and relevance_value >= HEADLINE_RELEVANCE
        and (coverage_value >= HEADLINE_COVERAGE or first_value >= 0.5)
    ):
        return "headline", "relevant, move-covering headline wire but slower than a trigger", True
    if relevance_value >= CONTEXT_RELEVANCE and coverage_value >= CONTEXT_COVERAGE:
        return "context", "relevant background with partial move coverage", True
    if relevance_value >= CONTEXT_RELEVANCE:
        return "context", "relevant background but little top-move coverage", True
    return "noise", "low relevance and little top-move coverage", True


def run_bakeoff(
    conn,
    start: datetime | str,
    end: datetime | str,
    *,
    days: float | None = None,
    moves: MovesReport | None = None,
    limit: int = TOP_MOVES,
    session=None,
) -> BakeoffReport:
    """Build the per-feed bake-off table for the reporting window."""

    from ..timeutil import parse_utc

    window_start = parse_utc(start, field="bakeoff start")
    window_end = parse_utc(end, field="bakeoff end")
    if window_end <= window_start:
        raise ValueError("bakeoff end must be after start")
    window_days = days if days is not None else (window_end - window_start).total_seconds() / 86400.0
    if window_days <= 0:
        window_days = 1.0

    moves_report = moves if moves is not None else analyse_moves(
        conn, start=window_start, end=window_end, limit=limit, session=session
    )
    top_moves = moves_report.top

    tables = table_names(conn)
    if "feeds" not in tables:
        return BakeoffReport(
            window_start_utc=window_start,
            window_end_utc=window_end,
            days=window_days,
            moves_sample=len(top_moves),
            feeds=(),
            clusters=0,
            tie_clusters=0,
            sample_sufficient=False,
            trigger_feeds=(),
            headline_feeds=(),
            context_feeds=(),
            noise_feeds=(),
            warnings=("feeds table is missing; bake-off is unmeasured",),
        )

    feed_rows = fetch_all(
        conn,
        """
        SELECT id, name, role, enabled, last_status
        FROM feeds
        ORDER BY name
        """,
    )
    items, backlog, item_warnings = _load_items(conn, window_start, window_end)
    clusters, tie_clusters, cluster_warnings = _build_clusters(items)

    backlog_by_feed: dict[int, int] = {}
    if "items" in tables:
        backlog_rows = fetch_all(
            conn,
            """
            SELECT feed_id, COUNT(*) AS n
            FROM items
            WHERE is_backlog = 1 AND first_seen_utc >= ? AND first_seen_utc <= ?
            GROUP BY feed_id
            """,
            (
                window_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                window_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
        )
        backlog_by_feed = {int(row["feed_id"]): int(row["n"]) for row in backlog_rows}

    # First-to-publish: one credit per multi-feed cluster to its unique earliest feed.
    participated: dict[int, int] = {}
    wins: dict[int, int] = {}
    ties: dict[int, int] = {}
    for cluster in clusters:
        times = [item.first_seen_utc or item.pub_utc for item in cluster]
        earliest = min(times)
        winner_feeds = {
            item.feed_id
            for item in cluster
            if (item.first_seen_utc or item.pub_utc) == earliest
        }
        for feed_id in {item.feed_id for item in cluster}:
            participated[feed_id] = participated.get(feed_id, 0) + 1
        if len(winner_feeds) == 1:
            winner = next(iter(winner_feeds))
            wins[winner] = wins.get(winner, 0) + 1
        else:
            for feed_id in winner_feeds:
                ties[feed_id] = ties.get(feed_id, 0) + 1

    items_by_feed: dict[int, list[_Item]] = {}
    for item in items:
        items_by_feed.setdefault(item.feed_id, []).append(item)

    lookback = timedelta(hours=CONTEXT_LOOKBACK_HOURS)
    lookahead = timedelta(minutes=CONTEXT_LOOKAHEAD_MINUTES)
    feeds: list[FeedBakeoff] = []
    warnings: list[str] = list(item_warnings) + list(cluster_warnings)
    for row in feed_rows:
        feed_id = int(row["id"])
        feed_items = items_by_feed.get(feed_id, [])
        item_count = len(feed_items)
        tagged = sum(1 for item in feed_items if item.commodities)
        lags = [
            (item.first_seen_utc - item.pub_utc).total_seconds()
            for item in feed_items
            if item.first_seen_utc is not None and item.pub_utc is not None
        ]
        undated = item_count - len(lags)
        relevance = ratio(tagged, item_count)

        hits = 0
        for move in top_moves:
            window_start_move = move.start_utc - lookback
            window_end_move = move.end_utc + lookahead
            for item in feed_items:
                if move.instrument not in item.commodities:
                    continue
                when = item.pub_utc or item.first_seen_utc
                if when is None:
                    continue
                if window_start_move <= when <= window_end_move:
                    hits += 1
                    break
        coverage = ratio(hits, len(top_moves)) if top_moves else None

        label, reason, sufficient = _label_for(
            item_count=item_count,
            moves_sample=len(top_moves),
            relevance=relevance,
            median_lag=median(lags),
            coverage=coverage,
            first_share=ratio(wins.get(feed_id, 0), participated.get(feed_id, 0)),
        )
        status = str(row["last_status"] or "unknown").strip().casefold()
        available = status in ("alive", "stale") or (
            status == "unknown" and item_count > 0
        )
        feeds.append(
            FeedBakeoff(
                feed=str(row["name"]),
                role=str(row["role"] or ""),
                enabled=truthy(row["enabled"]),
                available=available,
                last_status=status,
                item_count=item_count,
                dated_count=len(lags),
                undated_count=undated,
                undated_share=ratio(undated, item_count),
                median_lag_seconds=median(lags),
                p90_lag_seconds=percentile(lags, 0.90),
                items_per_day=item_count / window_days,
                backlog_excluded=backlog_by_feed.get(feed_id, 0),
                relevance_rate=relevance,
                tagged_items=tagged,
                first_publish_clusters=participated.get(feed_id, 0),
                first_publish_wins=wins.get(feed_id, 0),
                first_publish_ties=ties.get(feed_id, 0),
                first_publish_share=ratio(wins.get(feed_id, 0), participated.get(feed_id, 0)),
                first_publish_share_all=ratio(wins.get(feed_id, 0), len(clusters)),
                move_hits=hits,
                move_coverage=coverage,
                label=label,
                label_reason=reason,
                sample_sufficient=sufficient,
            )
        )

    if not top_moves:
        warnings.append("no measurable 30-minute moves; move coverage is n=0")
    if not items:
        warnings.append("no non-backlog items in the window (n=0)")
    if backlog:
        warnings.append(f"{backlog} backlog item(s) excluded from the bake-off")
    if not clusters:
        warnings.append("no multi-feed near-duplicate clusters; first-to-publish is n=0")

    trigger_feeds = tuple(feed.feed for feed in feeds if feed.label == "trigger")
    headline_feeds = tuple(feed.feed for feed in feeds if feed.label == "headline")
    context_feeds = tuple(feed.feed for feed in feeds if feed.label == "context")
    noise_feeds = tuple(feed.feed for feed in feeds if feed.label == "noise")
    sample_sufficient = bool(feeds) and all(feed.sample_sufficient for feed in feeds)

    return BakeoffReport(
        window_start_utc=window_start,
        window_end_utc=window_end,
        days=window_days,
        moves_sample=len(top_moves),
        feeds=tuple(feeds),
        clusters=len(clusters),
        tie_clusters=tie_clusters,
        sample_sufficient=sample_sufficient,
        trigger_feeds=trigger_feeds,
        headline_feeds=headline_feeds,
        context_feeds=context_feeds,
        noise_feeds=noise_feeds,
        warnings=tuple(warnings),
    )


#: Alias for callers that name the section first.
build_bakeoff_report = run_bakeoff


__all__ = [
    "BakeoffReport",
    "CONTEXT_LOOKAHEAD_MINUTES",
    "CONTEXT_LOOKBACK_HOURS",
    "FeedBakeoff",
    "HEADLINE_LAG_SECONDS",
    "MAX_PAIR_CHECKS",
    "MIN_ITEMS_FOR_LABEL",
    "MIN_MOVES_FOR_LABEL",
    "TITLE_CONTAINMENT_THRESHOLD",
    "TITLE_JACCARD_THRESHOLD",
    "TITLE_WINDOW_HOURS",
    "TRIGGER_LAG_SECONDS",
    "run_bakeoff",
    "build_bakeoff_report",
]
