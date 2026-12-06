"""Shared helpers for the context tests.

The filename matches ``test_context_*.py`` so unittest discovery imports it,
but it contains no test cases.  Everything is synthetic and local to a temp DB.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Iterable, Mapping

import _support as support  # noqa: F401 - inserts src/ on sys.path

from commodities.config import FeedConfig, load_config
from commodities.db import (
    init_db,
    insert_event,
    insert_item,
    insert_observation,
    insert_price_ticks,
    sync_feeds,
)
from commodities.models import Event, FeedItem, Observation, Tick
from commodities.timeutil import parse_utc


def _instrument(display_name: str, symbol: str, floor: float) -> dict[str, Any]:
    return {
        "display_name": display_name,
        "kite_symbol": symbol,
        "floor_pct": floor,
        "cooldown_minutes": 60,
        "enabled": True,
        "aliases": [],
        "session": {"start": "09:00", "end": "23:30", "timezone": "Asia/Kolkata"},
    }


FOUR_INSTRUMENTS: dict[str, Any] = {
    "gold": _instrument("Gold", "GOLD_FRONT", 0.6),
    "silver": _instrument("Silver", "SILVER_FRONT", 1.2),
    "copper": _instrument("Copper", "COPPER_FRONT", 1.0),
    "crude": _instrument("Crude", "CRUDE_FRONT", 1.5),
}


def context_config(
    tmp_path: Path,
    *,
    max_headlines: int = 25,
    news_lookback_hours: float = 3.0,
    context_lookahead_minutes: int = 30,
    context_token_cap: int = 24000,
    instruments: Mapping[str, Any] | None = None,
):
    """Write and load a valid four-instrument config with context limits."""

    data = support.base_config()
    data["instruments"] = copy.deepcopy(dict(instruments or FOUR_INSTRUMENTS))
    data["limits"].update(
        {
            "news_lookback_hours": news_lookback_hours,
            "context_lookahead_minutes": context_lookahead_minutes,
            "max_headlines": max_headlines,
            "context_token_cap": context_token_cap,
        }
    )
    path = support.write_config(Path(tmp_path), data)
    return load_config(path, load_env=False)


def make_conn(tmp_path: Path):
    return init_db(Path(tmp_path) / "context.db")


def seed_feed(conn, name: str, role: str = "wire") -> int:
    mapping = sync_feeds(
        conn,
        [
            FeedConfig(
                name=name,
                url=f"https://example.com/{name}.xml",
                role=role,
                enabled=True,
            )
        ],
    )
    return mapping[name]


def add_item(
    conn,
    feed_id: int,
    *,
    guid: str,
    title: str,
    first_seen: str,
    pub: str | None = None,
    description: str = "",
    commodities: Iterable[str] = (),
    themes: Iterable[str] = (),
    is_backlog: bool = False,
) -> int | None:
    return insert_item(
        conn,
        feed_id,
        FeedItem(
            feed_name="test_feed",
            guid=guid,
            link=f"https://example.com/context/{guid}",
            title=title,
            description=description,
            pub_utc=parse_utc(pub) if pub else None,
            first_seen_utc=parse_utc(first_seen),
            commodities=tuple(commodities),
            themes=tuple(themes),
            is_backlog=is_backlog,
        ),
    )


def add_observation(
    conn,
    *,
    series: str,
    as_of: str,
    value: float,
    unit: str = "",
    source: str = "",
    published: str | None = None,
) -> int:
    return insert_observation(
        conn,
        Observation(
            series=series,
            as_of_utc=parse_utc(as_of),
            published_utc=parse_utc(published) if published else None,
            value=value,
            unit=unit,
            source=source,
        ),
    )


def add_event(
    conn,
    *,
    name: str,
    scheduled: str,
    kind: str = "other",
    status: str = "scheduled",
    instruments: Iterable[str] = (),
) -> int:
    return insert_event(
        conn,
        Event(
            name=name,
            scheduled_utc=parse_utc(scheduled),
            kind=kind,
            status=status,
            instruments=tuple(instruments),
        ),
    )


def add_ticks(conn, rows: Iterable[tuple[str, str, float, str]]) -> int:
    """Rows are (instrument, ts_utc, price, source)."""

    ticks = [
        Tick(
            instrument=instrument,
            ts_utc=parse_utc(ts_utc),
            price=price,
            source=source,
        )
        for instrument, ts_utc, price, source in rows
    ]
    return insert_price_ticks(conn, ticks)


__all__ = [
    "FOUR_INSTRUMENTS",
    "add_event",
    "add_item",
    "add_observation",
    "add_ticks",
    "context_config",
    "make_conn",
    "seed_feed",
]
