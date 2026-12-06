"""MCX trading sessions.

The spec gives MCX a 09:00-23:30 Asia/Kolkata session, Monday to Friday.
Kite timestamps arrive in UTC, so every session decision is made after
converting to the session's IANA timezone (``Asia/Kolkata`` by default).

Why this module exists
----------------------
A 30-minute return computed across the 23:30 close and the next 09:00 open is
an overnight gap, not an intraday move.  The trigger rule must ignore those
windows, so sessions have to be explicit rather than inferred from bar gaps.

Daylight saving
---------------
India has no daylight saving time.  IST is UTC+05:30 all year, so the UTC
bounds of a session never move.  The code still goes through
``zoneinfo`` so a future instrument in a DST zone (for example a US session)
would be handled correctly; for the four MCX instruments DST is irrelevant.

Holidays
--------
The exchange holiday calendar is not configured.  A weekday holiday therefore
looks *open* to this module.  That is safe for triggers: no bars are written
on a holiday, and the stale-tick rule suppresses detection once the newest bar
is older than ``stale_tick_minutes``.  The heartbeat, not this module, is the
place to report a missing session.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ..config import InstrumentConfig, SessionConfig
from ..timeutil import ensure_utc, parse_hhmm, to_ist

#: The MCX session from the spec.  Used when a caller passes no config.
DEFAULT_SESSION = SessionConfig(start="09:00", end="23:30", timezone="Asia/Kolkata")


def _session(value: SessionConfig | InstrumentConfig | None) -> SessionConfig:
    if value is None:
        return DEFAULT_SESSION
    session = getattr(value, "session", None)
    if session is not None:
        return session  # type: ignore[return-value]
    return value  # type: ignore[return-value]


def _zone(session: SessionConfig) -> ZoneInfo:
    return ZoneInfo(session.timezone)


def _clock(value: str, field: str) -> time:
    return parse_hhmm(value, field=field)


def _is_weekday(day: date) -> bool:
    return day.weekday() < 5


def _localise(value: datetime, session: SessionConfig) -> datetime:
    return ensure_utc(value, field="timestamp").astimezone(_zone(session))


def _clock_on(day: date, clock: time, session: SessionConfig) -> datetime:
    zone = _zone(session)
    return datetime(day.year, day.month, day.day, clock.hour, clock.minute, tzinfo=zone)


def is_trading_day(day: date, instrument_cfg: SessionConfig | InstrumentConfig | None = None) -> bool:
    """Whether ``day`` is a Monday-Friday exchange day.

    This is deliberately the *start* day of the session, so an overnight
    session that begins on Friday is a trading day even though it ends on
    Saturday.  Holidays are not known here; see the module docstring.
    """

    return _is_weekday(day)


def session_bounds_utc(
    trading_date: date,
    instrument_cfg: SessionConfig | InstrumentConfig | None = None,
) -> tuple[datetime, datetime]:
    """Return the inclusive start and exclusive end of a session in UTC.

    ``trading_date`` is the local (IST) calendar date on which the session
    starts.  A session whose end is at or before its start is treated as
    overnight and ends on the following local day; a start equal to the end
    means a full 24-hour synthetic session (used by the offline replay, never
    by MCX).
    """

    session = _session(instrument_cfg)
    start_clock = _clock(session.start, f"session.start ({session.timezone})")
    end_clock = _clock(session.end, f"session.end ({session.timezone})")
    start_local = _clock_on(trading_date, start_clock, session)
    end_day = trading_date + timedelta(days=1) if end_clock <= start_clock else trading_date
    end_local = _clock_on(end_day, end_clock, session)
    return start_local.astimezone(ZoneInfo("UTC")), end_local.astimezone(ZoneInfo("UTC"))


def session_for_instant(
    value: datetime,
    instrument_cfg: SessionConfig | InstrumentConfig | None = None,
) -> date | None:
    """Return the trading date whose session contains ``value``, else ``None``.

    The returned date is the local start date of the session.  For the usual
    MCX hours this is simply the IST calendar date after the weekend check.
    """

    session = _session(instrument_cfg)
    local = _localise(value, session)
    day = local.date()
    clock = local.time().replace(tzinfo=None)
    start = _clock(session.start, "session.start")
    end = _clock(session.end, "session.end")

    if start == end:
        # Full-day synthetic session.  A Friday session ends at Saturday
        # 00:00, so Saturday itself is still closed.
        return day if _is_weekday(day) else None

    if start < end:
        if _is_weekday(day) and start <= clock < end:
            return day
        return None

    # Overnight session: after the start belongs to today; before the end
    # belongs to yesterday's session.
    if _is_weekday(day) and clock >= start:
        return day
    previous = day - timedelta(days=1)
    if _is_weekday(previous) and clock < end:
        return previous
    return None


def is_market_open(
    now_utc: datetime,
    instrument_cfg: SessionConfig | InstrumentConfig | None = None,
) -> bool:
    """Whether the instrument's session is open at ``now_utc``.

    Weekends and the session's own start/end boundaries are respected: 09:00
    local is open and 23:30 local is closed (the end bound is exclusive).
    """

    return session_for_instant(now_utc, instrument_cfg) is not None


def same_session(
    ts_a: datetime,
    ts_b: datetime,
    instrument_cfg: SessionConfig | InstrumentConfig | None = None,
) -> bool:
    """Whether two instants belong to the same trading session.

    Both instants must be inside a session; two times outside the session are
    not "the same session" for trigger purposes.  A rollover or a weekend
    break therefore returns ``False``.
    """

    session_a = session_for_instant(ts_a, instrument_cfg)
    if session_a is None:
        return False
    return session_a == session_for_instant(ts_b, instrument_cfg)


def trading_date_ist(value: datetime) -> date:
    """IST calendar date for a UTC instant.

    This is the display/date label, not necessarily the session start date of
    an overnight session.  For the 09:00-23:30 MCX session the two are the
    same because the session never crosses local midnight.
    """

    return to_ist(value).date()


def expected_bar_gap(interval_minutes: int = 5) -> timedelta:
    """Expected spacing between two consecutive bars of an interval."""

    if interval_minutes <= 0:
        raise ValueError("interval_minutes must be positive")
    return timedelta(minutes=interval_minutes)


def minutes_since_session_start(
    value: datetime,
    instrument_cfg: SessionConfig | InstrumentConfig | None = None,
) -> int | None:
    """Whole minutes from the session open to ``value``, or ``None`` if closed.

    Used to skip the first few minutes of a session, where the opening print
    is price discovery rather than a tradable 30-minute move.
    """

    session_date = session_for_instant(value, instrument_cfg)
    if session_date is None:
        return None
    session = _session(instrument_cfg)
    start, _ = session_bounds_utc(session_date, session)
    return int((ensure_utc(value) - start).total_seconds() // 60)


def is_bar_in_session(
    bar_ts_utc: datetime,
    instrument_cfg: SessionConfig | InstrumentConfig | None = None,
) -> bool:
    """Whether a bar's opening timestamp falls inside a session.

    A bar stamped exactly at the session end is *outside*: the end bound is
    exclusive, so the 23:30 bar from a 09:00-23:30 session is rejected.
    """

    return is_market_open(bar_ts_utc, instrument_cfg)


def session_break_between(
    earlier: datetime,
    later: datetime,
    instrument_cfg: SessionConfig | InstrumentConfig | None = None,
) -> bool:
    """Whether two consecutive bars are separated by a session boundary.

    A gap within one session (for example a missing bar) is not a session
    break; the caller's gap tolerance decides whether it is usable.
    """

    return not same_session(earlier, later, instrument_cfg)


def session_label(value: datetime, instrument_cfg: SessionConfig | InstrumentConfig | None = None) -> str:
    """Short human label such as ``2026-11-18 09:00-23:30 IST``."""

    session = _session(instrument_cfg)
    session_date = session_for_instant(value, session)
    if session_date is None:
        local = _localise(value, session)
        return f"{local.date().isoformat()} closed ({session.timezone})"
    return f"{session_date.isoformat()} {session.start}-{session.end} {session.timezone}"


def describe_session(instrument_cfg: SessionConfig | InstrumentConfig | None = None) -> dict[str, Any]:
    """Machine-readable session description for CLI/log summaries."""

    session = _session(instrument_cfg)
    return {"start": session.start, "end": session.end, "timezone": session.timezone}


__all__ = [
    "DEFAULT_SESSION",
    "describe_session",
    "expected_bar_gap",
    "is_bar_in_session",
    "is_market_open",
    "is_trading_day",
    "minutes_since_session_start",
    "same_session",
    "session_break_between",
    "session_bounds_utc",
    "session_for_instant",
    "session_label",
    "trading_date_ist",
]
