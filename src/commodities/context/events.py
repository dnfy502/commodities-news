"""Scheduled events already stored in the database.

The assembler never fetches a calendar.  Pollers own that job; this module only
reads ``events`` rows.

Inclusion rules:

* events scheduled inside the move's news window
  (``[start - lookback, end + lookahead]``), and
* events from the last six hours before ``now`` that are relevant to the
  instrument (they may sit beyond the window when an analysis runs late).

An event is relevant when its ``instruments`` list contains the instrument or
``all``.  An empty list is treated as market-wide (FOMC-style) context rather
than silently dropping a calendar event whose poller did not tag it.

Just-passed (``scheduled_utc <= now``) and upcoming events are kept apart in
:attr:`SelectedEvent.phase`; the assembler encodes the phase in the pack's
``kind`` field because :class:`~commodities.models.ContextEvent` has no status
slot.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from ..timeutil import parse_utc, resolve_now
from ._util import json_string_list, limit

RECENT_EVENT_HOURS = 6.0
_CANCELLED = frozenset({"cancelled", "canceled"})


@dataclass(frozen=True, slots=True)
class SelectedEvent:
    """One event included in the pack, with its timing classification."""

    event_id: int
    name: str
    scheduled_utc: datetime
    kind: str
    status: str
    instruments: tuple[str, ...]
    phase: str  # "just_passed" | "upcoming"


def classify_event_time(scheduled_utc: datetime, now: datetime | str) -> str:
    """Return ``just_passed`` for a time at/before ``now``, else ``upcoming``."""

    scheduled = parse_utc(scheduled_utc, field="event.scheduled_utc")
    instant = parse_utc(now, field="event now")
    return "just_passed" if scheduled <= instant else "upcoming"


def _relevant(instruments: tuple[str, ...], wanted: str) -> bool:
    if not instruments:
        return True
    return wanted in instruments or "all" in instruments


def select_events(
    conn: sqlite3.Connection,
    *,
    instrument: str,
    window_start_utc: datetime,
    window_end_utc: datetime,
    config: Any,
    now: str | datetime | None = None,
) -> tuple[SelectedEvent, ...]:
    """Return nearby/recent events for one instrument, deterministic order."""

    start = parse_utc(window_start_utc, field="events.window_start_utc")
    end = parse_utc(window_end_utc, field="events.window_end_utc")
    if end <= start:
        raise ValueError("events window end must be after start")

    lookback = float(limit(config, "news_lookback_hours", 3.0))
    lookahead = int(limit(config, "context_lookahead_minutes", 30))
    instant = resolve_now(now, field="events now")
    wanted = instrument.strip().casefold()

    window_start = start - timedelta(hours=lookback)
    window_end = end + timedelta(minutes=lookahead)
    recent_start = instant - timedelta(hours=RECENT_EVENT_HOURS)

    rows = conn.execute(
        """
        SELECT id, name, scheduled_utc, kind, status, instruments
        FROM events
        ORDER BY scheduled_utc ASC, id ASC
        """
    ).fetchall()

    selected: dict[int, SelectedEvent] = {}
    for row in rows:
        scheduled = parse_utc(row["scheduled_utc"], field="events.scheduled_utc")
        status = str(row["status"] or "scheduled")
        if status.casefold() in _CANCELLED:
            continue
        instruments = json_string_list(row["instruments"])
        if not _relevant(instruments, wanted):
            continue
        in_window = window_start <= scheduled <= window_end
        in_recent = recent_start <= scheduled <= instant
        if not (in_window or in_recent):
            continue
        selected[int(row["id"])] = SelectedEvent(
            event_id=int(row["id"]),
            name=str(row["name"]),
            scheduled_utc=scheduled,
            kind=str(row["kind"] or "other"),
            status=status,
            instruments=instruments,
            phase="just_passed" if scheduled <= instant else "upcoming",
        )

    ordered = sorted(selected.values(), key=lambda event: (event.scheduled_utc, event.event_id))
    return tuple(ordered)


__all__ = [
    "RECENT_EVENT_HOURS",
    "SelectedEvent",
    "classify_event_time",
    "select_events",
]
