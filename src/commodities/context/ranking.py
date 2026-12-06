"""Headline selection and ranking for one context pack.

Rules implemented here (SPEC "Context assembler rules"):

* the news window is ``[move_start - news_lookback_hours,
  move_end + context_lookahead_minutes]``, inclusive;
* ``items.is_backlog = 1`` is never considered;
* an item's window time is ``pub_utc`` when present, otherwise
  ``first_seen_utc`` (the item is flagged ``undated`` and the assembler says so
  in its text);
* ranking is commodity-tag match for the trigger instrument first, then
  recency, with item id as the final stable tie-break;
* at most ``limits.max_headlines`` are selected, except that every item from an
  official Fed feed (role ``official``, feed name beginning ``fed_``) is
  included.  If that pushes the selection over the cap, the lowest-ranked
  non-Fed items are dropped instead.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from ..timeutil import parse_utc, to_utc_iso
from ._util import json_string_list, limit


@dataclass(frozen=True, slots=True)
class HeadlineCandidate:
    """One item that survives the window/backlog filters."""

    item_id: int
    feed_name: str
    feed_role: str
    title: str
    description: str
    pub_utc: datetime | None
    first_seen_utc: datetime
    commodities: tuple[str, ...]
    themes: tuple[str, ...]
    is_fed: bool
    undated: bool
    commodity_match: bool
    theme_match: bool
    effective_utc: datetime

    @property
    def headline_only(self) -> bool:
        """True when the feed supplied a title but no description."""

        return not bool((self.description or "").strip())


@dataclass(frozen=True, slots=True)
class HeadlineSelection:
    """Result of :func:`select_headlines`, before token budgeting."""

    items: tuple[HeadlineCandidate, ...]
    candidates_in_window: int
    max_headlines: int
    fed_count: int
    cap_exceeded_by_fed: bool


def _window_utc(
    window_start_utc: datetime,
    window_end_utc: datetime,
    config: Any,
) -> tuple[datetime, datetime]:
    start = parse_utc(window_start_utc, field="ranking.window_start_utc")
    end = parse_utc(window_end_utc, field="ranking.window_end_utc")
    if end <= start:
        raise ValueError("ranking window end must be after start")
    lookback = float(limit(config, "news_lookback_hours", 3.0))
    lookahead = int(limit(config, "context_lookahead_minutes", 30))
    return start - timedelta(hours=lookback), end + timedelta(minutes=lookahead)


def _rank_key(candidate: HeadlineCandidate) -> tuple[int, int, float, int, str]:
    # Ascending sort:
    #   1. commodity-tag match (gold news before generic wire copy);
    #   2. theme-tag match (fed/dollar/china/opec/geopolitics/inventories
    #      before untagged wire noise);
    #   3. newest first;
    #   4. item id / feed name for a stable tie-break.
    return (
        0 if candidate.commodity_match else 1,
        0 if candidate.theme_match else 1,
        -candidate.effective_utc.timestamp(),
        candidate.item_id,
        candidate.feed_name,
    )


def select_headlines(
    conn: sqlite3.Connection,
    *,
    instrument: str,
    window_start_utc: datetime,
    window_end_utc: datetime,
    config: Any,
) -> HeadlineSelection:
    """Select and rank headlines for one instrument's move window."""

    start, end = _window_utc(window_start_utc, window_end_utc, config)
    max_headlines = max(1, int(limit(config, "max_headlines", 25)))
    wanted = instrument.strip().casefold()

    # The broad query deliberately leaves time comparison to Python: fixtures
    # and older rows may carry offsets, and COALESCE on text would then compare
    # non-canonical strings.  The items table is small relative to a cycle.
    rows = conn.execute(
        """
        SELECT i.id, i.title, i.description, i.pub_utc, i.first_seen_utc,
               i.commodities, i.themes, i.is_backlog,
               f.name AS feed_name, f.role AS feed_role
        FROM items i
        JOIN feeds f ON f.id = i.feed_id
        WHERE i.is_backlog = 0
        ORDER BY i.id ASC
        """
    ).fetchall()

    candidates: list[HeadlineCandidate] = []
    for row in rows:
        pub = parse_utc(row["pub_utc"], field="items.pub_utc") if row["pub_utc"] else None
        seen = parse_utc(row["first_seen_utc"], field="items.first_seen_utc")
        effective = pub or seen
        if effective < start or effective > end:
            continue
        commodities = json_string_list(row["commodities"])
        themes = json_string_list(row["themes"])
        feed_name = str(row["feed_name"])
        feed_role = str(row["feed_role"])
        is_fed = feed_role.casefold() == "official" and feed_name.casefold().startswith("fed_")
        candidates.append(
            HeadlineCandidate(
                item_id=int(row["id"]),
                feed_name=feed_name,
                feed_role=feed_role,
                title=str(row["title"]),
                description=str(row["description"] or ""),
                pub_utc=pub,
                first_seen_utc=seen,
                commodities=commodities,
                themes=themes,
                is_fed=is_fed,
                undated=pub is None,
                commodity_match=wanted in commodities,
                theme_match=bool(themes),
                effective_utc=effective,
            )
        )

    ranked = sorted(candidates, key=_rank_key)
    chosen_ids = [candidate.item_id for candidate in ranked[:max_headlines]]
    chosen_set = set(chosen_ids)

    # The official Fed override: inclusion is mandatory even when the cap is
    # already full.
    for candidate in ranked:
        if candidate.is_fed and candidate.item_id not in chosen_set:
            chosen_ids.append(candidate.item_id)
            chosen_set.add(candidate.item_id)

    if len(chosen_ids) > max_headlines:
        fed_ids = {candidate.item_id for candidate in ranked if candidate.is_fed}
        for candidate in reversed(ranked):
            if len(chosen_ids) <= max_headlines:
                break
            if candidate.item_id in chosen_set and candidate.item_id not in fed_ids:
                chosen_ids.remove(candidate.item_id)
                chosen_set.remove(candidate.item_id)

    chosen = [candidate for candidate in ranked if candidate.item_id in chosen_set]
    fed_count = sum(1 for candidate in chosen if candidate.is_fed)
    return HeadlineSelection(
        items=tuple(chosen),
        candidates_in_window=len(candidates),
        max_headlines=max_headlines,
        fed_count=fed_count,
        cap_exceeded_by_fed=len(chosen) > max_headlines,
    )


def news_window(
    window_start_utc: datetime,
    window_end_utc: datetime,
    config: Any,
) -> tuple[datetime, datetime]:
    """Public helper returning the inclusive news window for a move."""

    return _window_utc(window_start_utc, window_end_utc, config)


def window_bounds_text(window_start_utc: datetime, window_end_utc: datetime) -> tuple[str, str]:
    """Canonical strings, useful for logging and tests."""

    return (
        to_utc_iso(parse_utc(window_start_utc, field="window_start_utc")),
        to_utc_iso(parse_utc(window_end_utc, field="window_end_utc")),
    )


__all__ = [
    "HeadlineCandidate",
    "HeadlineSelection",
    "news_window",
    "select_headlines",
    "window_bounds_text",
]
