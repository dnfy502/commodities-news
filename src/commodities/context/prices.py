"""Other-instrument moves from ``price_ticks``.

A return is only published when both ends of the window can be formed from
*one* source and *one* trading session.  A source such as
``kite:GOLD25DECFUT`` identifies the contract, so a roll day has no pair across
the two contracts and the instrument is omitted rather than showing a false
jump.  A missing endpoint or a session break is treated the same way.

The trigger instrument's own move is never recomputed here: the caller passes
it through from the trigger.  This module only looks at the other configured
instruments.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ..timeutil import ensure_utc, parse_hhmm, parse_utc, session_window_utc, to_utc_iso

KNOWN_INSTRUMENTS: tuple[str, ...] = ("gold", "silver", "copper", "crude")
DEFAULT_BOUNDARY_TOLERANCE_SECONDS = 300.0
USDINR_INSTRUMENT = "usd_inr"
CURRENCY_MATERIAL_PCT = 0.2
_USDINR_ALIASES = frozenset({"usd_inr", "usdinr", "usd/inr", "usd-inr", "usd inr"})
_DEFAULT_SESSION = ("09:00", "23:30", "Asia/Kolkata")


@dataclass(frozen=True, slots=True)
class InstrumentMove:
    """A return that survived the source/session checks."""

    instrument: str
    move_pct: float
    source: str
    start_utc: datetime
    end_utc: datetime
    start_price: float
    end_price: float
    session: tuple[datetime, datetime]


@dataclass(frozen=True, slots=True)
class _Tick:
    ts_utc: datetime
    price: float
    source: str


def _session_key(
    value: datetime,
    *,
    start: str,
    end: str,
    timezone_name: str,
) -> tuple[datetime, datetime] | None:
    """Return the UTC bounds of the session containing ``value``, or None.

    The end bound is exclusive, matching ``timeutil.in_session``.  Overnight
    sessions (``end <= start``) belong to the local date on which they opened.
    """

    zone = ZoneInfo(timezone_name)
    local = ensure_utc(value, field="price_ticks.ts_utc").astimezone(zone)
    start_time = parse_hhmm(start, field="session.start")
    end_time = parse_hhmm(end, field="session.end")
    clock = local.time().replace(tzinfo=None)

    if start_time <= end_time:
        if not (start_time <= clock < end_time):
            return None
        day = local.date()
    else:
        if clock >= start_time:
            day = local.date()
        elif clock < end_time:
            day = local.date() - timedelta(days=1)
        else:
            return None

    session_start, session_end = session_window_utc(day, start, end, timezone_name)
    return session_start, session_end


def _session_for(config: Any, instrument: str, fallback: Any | None) -> Any:
    instruments = getattr(config, "instruments", {}) or {}
    instrument_config = instruments.get(instrument)
    if instrument_config is not None and getattr(instrument_config, "session", None) is not None:
        return instrument_config.session
    if fallback is not None and getattr(fallback, "session", None) is not None:
        return fallback.session
    return None


def _bounds(session: Any) -> tuple[str, str, str]:
    if session is None:
        return _DEFAULT_SESSION
    return str(session.start), str(session.end), str(session.timezone)


def _round_move(value: float) -> float:
    rounded = round(value, 4)
    return 0.0 if rounded == 0 else rounded


def canonical_instrument(value: str) -> str:
    """One stable slug for a stored price instrument.

    The price monitor writes ``usdinr``; the structured-data vocabulary uses
    ``usd_inr``.  Both name the same context series, so a pack must not show
    two different ids for it.
    """

    text = str(value or "").strip().casefold()
    if text in _USDINR_ALIASES:
        return USDINR_INSTRUMENT
    return text


def compute_usdinr_move(
    conn: sqlite3.Connection,
    *,
    window_start_utc: datetime,
    window_end_utc: datetime,
    boundary_tolerance_seconds: float = DEFAULT_BOUNDARY_TOLERANCE_SECONDS,
) -> InstrumentMove | None:
    """The USD/INR move over exactly the trigger's window.

    FX quotes are not tied to the MCX session, so unlike the commodity moves
    there is no session check.  The source and boundary rules still apply: both
    endpoints must come from one source and sit within the normal tolerance.
    """

    start = parse_utc(window_start_utc, field="usdinr.window_start_utc")
    end = parse_utc(window_end_utc, field="usdinr.window_end_utc")
    if end <= start:
        return None
    tolerance = max(0.0, float(boundary_tolerance_seconds))
    rows = conn.execute(
        """
        SELECT instrument, ts_utc, price, source
        FROM price_ticks
        WHERE LOWER(instrument) IN ('usdinr', 'usd_inr', 'usd/inr', 'usd-inr', 'usd inr')
          AND ts_utc >= ? AND ts_utc <= ?
        ORDER BY source ASC, ts_utc ASC
        """,
        (to_utc_iso(start - timedelta(seconds=tolerance)), to_utc_iso(end)),
    ).fetchall()

    by_source: dict[str, list[_Tick]] = {}
    for row in rows:
        tick = _Tick(
            ts_utc=parse_utc(row["ts_utc"], field="price_ticks.ts_utc"),
            price=float(row["price"]),
            source=str(row["source"]),
        )
        by_source.setdefault(tick.source, []).append(tick)

    best: tuple[float, str, InstrumentMove] | None = None
    for source, ticks in by_source.items():
        ticks.sort(key=lambda tick: tick.ts_utc)
        baseline_candidates = [
            tick
            for tick in ticks
            if tick.ts_utc <= start and (start - tick.ts_utc).total_seconds() <= tolerance
        ]
        endpoint_candidates = [
            tick
            for tick in ticks
            if tick.ts_utc > start
            and tick.ts_utc <= end
            and (end - tick.ts_utc).total_seconds() <= tolerance
        ]
        if not baseline_candidates or not endpoint_candidates:
            continue
        baseline = baseline_candidates[-1]
        endpoint = endpoint_candidates[-1]
        if endpoint.ts_utc <= baseline.ts_utc or baseline.price <= 0:
            continue
        gap = (start - baseline.ts_utc).total_seconds() + (
            end - endpoint.ts_utc
        ).total_seconds()
        move = InstrumentMove(
            instrument=USDINR_INSTRUMENT,
            move_pct=_round_move((endpoint.price / baseline.price - 1.0) * 100.0),
            source=source,
            start_utc=baseline.ts_utc,
            end_utc=endpoint.ts_utc,
            start_price=baseline.price,
            end_price=endpoint.price,
            session=(start, end),
        )
        score = (float(gap), source)
        if best is None or score < (best[0], best[1]):
            best = (float(gap), source, move)
    return None if best is None else best[2]


def currency_note(
    usdinr_move: InstrumentMove | float | None,
    *,
    material_pct: float = CURRENCY_MATERIAL_PCT,
) -> str:
    """A code-computed currency line, or ``""`` when the move is immaterial.

    The number is always computed here from stored quotes.  The analyst may
    repeat it (it is in the pack) but never writes it.
    """

    if usdinr_move is None:
        return ""
    value = (
        usdinr_move.move_pct
        if isinstance(usdinr_move, InstrumentMove)
        else float(usdinr_move)
    )
    if abs(value) < float(material_pct):
        return ""
    return (
        f"USD/INR {value:+.1f}% over the same window; "
        "part of the rupee move may be currency."
    )


def compute_other_moves(
    conn: sqlite3.Connection,
    *,
    instrument: str,
    window_start_utc: datetime,
    window_end_utc: datetime,
    config: Any,
    boundary_tolerance_seconds: float = DEFAULT_BOUNDARY_TOLERANCE_SECONDS,
) -> tuple[InstrumentMove, ...]:
    """Compute other instruments' moves over the trigger's window.

    A source is usable when it has a tick at/just before the window start and a
    later tick at/just before the window end, both inside one trading session.
    "Just" means within ``boundary_tolerance_seconds`` (five minutes by
    default), so ordinary bar alignment is tolerated but a stale quote or a
    rollover gap is not.
    """

    start = parse_utc(window_start_utc, field="prices.window_start_utc")
    end = parse_utc(window_end_utc, field="prices.window_end_utc")
    if end <= start:
        raise ValueError("prices window end must be after start")

    tolerance = max(0.0, float(boundary_tolerance_seconds))
    wanted = canonical_instrument(instrument)
    instruments_config = getattr(config, "instruments", {}) or {}
    trigger_config = instruments_config.get(wanted)
    if trigger_config is None:
        trigger_config = next(
            (
                item
                for name, item in instruments_config.items()
                if str(name).casefold() == wanted
            ),
            None,
        )

    configured_others = sorted(
        canonical_instrument(name)
        for name, item in instruments_config.items()
        if canonical_instrument(name) != wanted and bool(getattr(item, "enabled", True))
    )

    # Fetch just enough history for a baseline and nothing after the window
    # end, so a later quote cannot leak into the return.
    query_start = to_utc_iso(start - timedelta(seconds=tolerance))
    query_end = to_utc_iso(end)
    rows = conn.execute(
        """
        SELECT instrument, ts_utc, price, source
        FROM price_ticks
        WHERE ts_utc >= ? AND ts_utc <= ?
        ORDER BY instrument ASC, source ASC, ts_utc ASC
        """,
        (query_start, query_end),
    ).fetchall()

    by_pair: dict[tuple[str, str], list[_Tick]] = {}
    observed: set[str] = set()
    for row in rows:
        name = canonical_instrument(str(row["instrument"]))
        observed.add(name)
        if name == wanted or name == USDINR_INSTRUMENT:
            # USD/INR is added below without a commodity-session check.
            continue
        tick = _Tick(
            ts_utc=parse_utc(row["ts_utc"], field="price_ticks.ts_utc"),
            price=float(row["price"]),
            source=str(row["source"]),
        )
        by_pair.setdefault((name, tick.source), []).append(tick)

    # Honour the configured instrument universe.  If a reduced config has no
    # other enabled instrument, fall back to the four product commodities seen
    # in the database so packs remain useful in small replays.
    if configured_others:
        candidates = set(configured_others)
    else:
        candidates = {name for name in observed if name in KNOWN_INSTRUMENTS} - {wanted}

    best: dict[str, tuple[tuple[float, str], InstrumentMove]] = {}
    for (name, source), ticks in by_pair.items():
        if name not in candidates:
            continue
        ticks.sort(key=lambda tick: tick.ts_utc)

        baseline_candidates = [
            tick for tick in ticks if tick.ts_utc <= start and (start - tick.ts_utc).total_seconds() <= tolerance
        ]
        endpoint_candidates = [
            tick
            for tick in ticks
            if tick.ts_utc > start
            and tick.ts_utc <= end
            and (end - tick.ts_utc).total_seconds() <= tolerance
        ]
        if not baseline_candidates or not endpoint_candidates:
            continue
        baseline = baseline_candidates[-1]
        endpoint = endpoint_candidates[-1]
        if endpoint.ts_utc <= baseline.ts_utc or baseline.price <= 0:
            continue

        session_config = _session_for(config, name, trigger_config)
        start_key = _session_key(
            baseline.ts_utc,
            start=_bounds(session_config)[0],
            end=_bounds(session_config)[1],
            timezone_name=_bounds(session_config)[2],
        )
        end_key = _session_key(
            endpoint.ts_utc,
            start=_bounds(session_config)[0],
            end=_bounds(session_config)[1],
            timezone_name=_bounds(session_config)[2],
        )
        if start_key is None or end_key is None or start_key != end_key:
            continue

        move_pct = (endpoint.price / baseline.price - 1.0) * 100.0
        gap = (start - baseline.ts_utc).total_seconds() + (end - endpoint.ts_utc).total_seconds()
        score = (float(gap), source)
        if name not in best or score < best[name][0]:
            best[name] = (
                score,
                InstrumentMove(
                    instrument=name,
                    move_pct=_round_move(move_pct),
                    source=source,
                    start_utc=baseline.ts_utc,
                    end_utc=endpoint.ts_utc,
                    start_price=baseline.price,
                    end_price=endpoint.price,
                    session=start_key,
                ),
            )

    moves = [best[name][1] for name in sorted(best)]
    if wanted != USDINR_INSTRUMENT:
        usdinr = compute_usdinr_move(
            conn,
            window_start_utc=start,
            window_end_utc=end,
            boundary_tolerance_seconds=tolerance,
        )
        if usdinr is not None:
            moves.append(usdinr)
            moves.sort(key=lambda move: move.instrument)
    return tuple(moves)


__all__ = [
    "CURRENCY_MATERIAL_PCT",
    "DEFAULT_BOUNDARY_TOLERANCE_SECONDS",
    "InstrumentMove",
    "KNOWN_INSTRUMENTS",
    "USDINR_INSTRUMENT",
    "canonical_instrument",
    "compute_other_moves",
    "compute_usdinr_move",
    "currency_note",
]
