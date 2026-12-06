"""Build a continuous front-month 5-minute series without inventing moves.

The single rule that matters
----------------------------
Every return is computed **inside one source** (one ``instrument_token`` /
contract).  A roll from GOLD26DECFUT to GOLD27FEBFUT is therefore two
independent series, never a spliced one.  If a 30-minute window would need
bars from two sources, it is skipped.  That removes the roll jump by
construction: there is no adjustment factor to get wrong.

What this module does
---------------------
* merge bars from several contracts, sort them and de-duplicate repeated
  ``(source, timestamp)`` rows;
* drop bars outside the configured session (weekends and the 23:30-09:00
  break included);
* expose where session breaks fall, so callers can explain a gap instead of
  treating it as missing data;
* compute 30-minute rolling returns with a small gap tolerance (one missing
  5-minute bar is fine, a gap longer than 10 minutes is not).

``Bar.source`` carries the contract, for example ``kite:GOLD26DECFUT``.  It is
the series key.  Two bars at the same timestamp from different sources are
both kept, because they belong to different series.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, NamedTuple, Sequence

from ..config import InstrumentConfig, SessionConfig
from ..models import Bar
from ..timeutil import ensure_utc, to_ist
from .sessions import (
    expected_bar_gap,
    is_bar_in_session,
    minutes_since_session_start,
    same_session,
)


class ReturnWindow(NamedTuple):
    """One 30-minute return, always within a single source and session.

    A ``NamedTuple`` so it unpacks as the spec's
    ``(start, end, return_pct, source)`` while still offering attributes.
    """

    start_utc: datetime
    end_utc: datetime
    return_pct: float
    source: str


@dataclass(frozen=True, slots=True)
class SessionBreak:
    """Two adjacent bars separated by a session boundary."""

    previous_source: str
    previous_ts_utc: datetime
    next_source: str
    next_ts_utc: datetime
    gap_minutes: float


def merge_bars(bars: Iterable[Bar]) -> list[Bar]:
    """Sort bars by time and de-duplicate identical ``(source, timestamp)``.

    When the same source and timestamp appear twice (an overlapping fetch
    window, for example) the later occurrence wins.  Bars from different
    sources at the same timestamp are both retained: they are different
    contracts and must never be combined into one return.
    """

    by_key: dict[tuple[str, datetime], Bar] = {}
    for bar in bars:
        by_key[(bar.source, bar.ts_utc)] = bar
    return sorted(by_key.values(), key=lambda bar: (bar.ts_utc, bar.source))


def drop_outside_session(
    bars: Iterable[Bar],
    instrument_cfg: InstrumentConfig | SessionConfig | None,
) -> list[Bar]:
    """Keep only bars whose opening timestamp is inside the configured session."""

    return [bar for bar in bars if is_bar_in_session(bar.ts_utc, instrument_cfg)]


def prepare_bars(
    bars: Iterable[Bar],
    instrument_cfg: InstrumentConfig | SessionConfig | None,
) -> list[Bar]:
    """Merge, de-duplicate and session-filter a batch of bars."""

    return drop_outside_session(merge_bars(bars), instrument_cfg)


def continuous_series(
    bars: Iterable[Bar],
    instrument_cfg: InstrumentConfig | SessionConfig | None,
) -> list[Bar]:
    """The front-month stream: merged, ordered, de-duplicated, session-clipped.

    This is deliberately **not** a spliced single-price series.  ``Bar.source``
    stays on every row, and :func:`rolling_return` groups by it.  A display
    layer that wants one line must splice with an explicit adjustment and label
    the seam; the trigger path never does.
    """

    return prepare_bars(bars, instrument_cfg)


def session_breaks(
    bars: Sequence[Bar],
    instrument_cfg: InstrumentConfig | SessionConfig | None,
) -> list[SessionBreak]:
    """List adjacent pairs separated by a session boundary, in time order.

    Adjacent bars from different contracts are not called a session break;
    they are a roll.  The caller can tell them apart by the source fields.
    """

    ordered = merge_bars(bars)
    breaks: list[SessionBreak] = []
    for previous, following in zip(ordered, ordered[1:]):
        if previous.source != following.source:
            continue
        if same_session(previous.ts_utc, following.ts_utc, instrument_cfg):
            continue
        breaks.append(
            SessionBreak(
                previous_source=previous.source,
                previous_ts_utc=previous.ts_utc,
                next_source=following.source,
                next_ts_utc=following.ts_utc,
                gap_minutes=(following.ts_utc - previous.ts_utc).total_seconds() / 60.0,
            )
        )
    return breaks


def group_by_source(bars: Iterable[Bar]) -> dict[str, list[Bar]]:
    """Group bars into per-contract series, each sorted by timestamp."""

    grouped: dict[str, list[Bar]] = {}
    for bar in merge_bars(bars):
        grouped.setdefault(bar.source, []).append(bar)
    for source_bars in grouped.values():
        source_bars.sort(key=lambda bar: bar.ts_utc)
    return grouped


def _window_is_contiguous(
    window: Sequence[Bar],
    *,
    interval_minutes: int,
    max_gap_minutes: int,
) -> bool:
    """Whether a candidate window has no internal gap greater than allowed."""

    for previous, following in zip(window, window[1:]):
        gap = (following.ts_utc - previous.ts_utc).total_seconds() / 60.0
        if gap <= 0:
            return False
        if gap > max_gap_minutes:
            return False
        # The expected grid is every ``interval_minutes``; a one-bar gap is
        # 2x the interval, a two-bar gap (15 minutes) is not tolerated.
        if gap % interval_minutes != 0:
            return False
    return True


def rolling_return(
    bars: Iterable[Bar],
    minutes: int = 30,
    *,
    instrument_cfg: InstrumentConfig | SessionConfig | None = None,
    interval_minutes: int = 5,
) -> list[ReturnWindow]:
    """Return every usable rolling return over ``minutes`` minutes.

    Rules, all enforced per window:

    * both endpoint bars and every interior bar share one source;
    * all bars are in one trading session (no 23:30-09:00 gap);
    * the endpoints are exactly ``minutes`` apart, on the bar grid;
    * consecutive bars are at most two intervals apart (one missing 5-minute
      bar tolerated), never more than 10 minutes by default.

    ``instrument_cfg`` is optional so pure series tests do not need a config
    object; pass it whenever session boundaries matter.  When it is ``None``
    the first and last bar only need to be on the same IST date, which is the
    least surprising behaviour for a session-free synthetic fixture.
    """

    if minutes <= 0 or interval_minutes <= 0:
        raise ValueError("minutes and interval_minutes must be positive")

    grouped = group_by_source(bars)
    results: list[ReturnWindow] = []

    for source in sorted(grouped):
        source_bars = grouped[source]
        by_ts = {bar.ts_utc: index for index, bar in enumerate(source_bars)}
        max_internal_gap = interval_minutes * 2

        for end_index, end_bar in enumerate(source_bars):
            start_ts = end_bar.ts_utc - timedelta(minutes=minutes)
            start_index = by_ts.get(start_ts)
            if start_index is None or start_index >= end_index:
                continue
            window = source_bars[start_index : end_index + 1]
            if not _window_is_contiguous(
                window,
                interval_minutes=interval_minutes,
                max_gap_minutes=max_internal_gap,
            ):
                continue
            if instrument_cfg is not None:
                if not same_session(window[0].ts_utc, window[-1].ts_utc, instrument_cfg):
                    continue
            else:
                if to_ist(window[0].ts_utc).date() != to_ist(window[-1].ts_utc).date():
                    continue
            start_price = window[0].close
            if start_price <= 0:
                continue
            results.append(
                ReturnWindow(
                    start_utc=window[0].ts_utc,
                    end_utc=window[-1].ts_utc,
                    return_pct=(window[-1].close / start_price - 1.0) * 100.0,
                    source=source,
                )
            )

    results.sort(key=lambda item: (item.end_utc, item.source, item.start_utc))
    return results


def latest_bar(bars: Iterable[Bar]) -> Bar | None:
    """Most recent bar by opening time, or ``None`` for an empty input."""

    ordered = merge_bars(bars)
    return ordered[-1] if ordered else None


def bars_to_ticks(bars: Iterable[Bar]):
    """Convert bars to ticks (the database stores closes, not OHLC)."""

    return [bar.to_tick() for bar in merge_bars(bars)]


def synthetic_bar(
    instrument: str,
    ts_utc: datetime,
    price: float,
    *,
    source: str,
    volume: float = 0.0,
) -> Bar:
    """Build an OHLC bar from a stored close.

    ``price_ticks`` stores a single price per bar, so a bar reconstructed from
    the database has open=high=low=close.  Returns still use only closes, so
    this is lossless for the trigger rule.
    """

    stamp = ensure_utc(ts_utc, field="synthetic_bar.ts_utc")
    return Bar(
        instrument=instrument,
        ts_utc=stamp,
        open=price,
        high=price,
        low=price,
        close=price,
        volume=volume,
        source=source,
    )


def session_open_minutes(
    stamp: datetime,
    instrument_cfg: InstrumentConfig | SessionConfig | None,
) -> int | None:
    """Convenience re-export used by the trigger rule."""

    return minutes_since_session_start(stamp, instrument_cfg)


__all__ = [
    "ReturnWindow",
    "SessionBreak",
    "bars_to_ticks",
    "continuous_series",
    "drop_outside_session",
    "expected_bar_gap",
    "group_by_source",
    "latest_bar",
    "merge_bars",
    "prepare_bars",
    "rolling_return",
    "session_breaks",
    "session_open_minutes",
    "synthetic_bar",
]
