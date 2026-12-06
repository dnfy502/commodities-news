"""Time handling for the commodities tool.

Storage format
--------------
Every timestamp written to SQLite is UTC ISO 8601 with a literal ``Z`` suffix,
at second precision: ``2026-11-18T03:19:00Z``.  Microseconds are truncated on
write.  Parsing is deliberately more permissive: ``Z``, ``+00:00``, other UTC
offsets and naive values (assumed UTC) are accepted so fixtures and operator
input are not brittle.

Display format
--------------
Readers see Asia/Kolkata (IST, UTC+05:30, no DST).  Use :func:`format_ist` for
human-facing timestamps.  IST is a display concern only; never store it.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")
UTC_ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
UTC_ISO_MILLIS_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
DEFAULT_TIMEZONE = "Asia/Kolkata"


class TimeParseError(ValueError):
    """Raised when a timestamp or clock value cannot be interpreted."""


def utc_now() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""

    return datetime.now(tz=UTC)


def ensure_utc(value: datetime, *, field: str = "timestamp") -> datetime:
    """Return ``value`` as an aware UTC datetime.

    Naive datetimes are interpreted as UTC.  This is documented behaviour, not
    a guess: fixtures without an offset are UTC by definition.
    """

    if not isinstance(value, datetime):
        raise TimeParseError(f"{field} must be a datetime, got {type(value).__name__}")
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def parse_utc(value: str | date | datetime, *, field: str = "timestamp") -> datetime:
    """Parse an ISO 8601 value into an aware UTC datetime.

    Accepts ``Z``, ``+05:30``-style offsets, a space separator, fractional
    seconds and date-only input (midnight UTC).  Naive datetimes are UTC.
    """

    if isinstance(value, datetime):
        return ensure_utc(value, field=field)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    if not isinstance(value, str):
        raise TimeParseError(f"{field} must be an ISO 8601 string, got {type(value).__name__}")

    raw = value.strip()
    if not raw:
        raise TimeParseError(f"{field} is empty; expected ISO 8601, e.g. 2026-11-18T03:19:00Z")

    candidate = raw
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    # Python 3.11+ accepts a space separator, but not a trailing lowercase z.
    candidate = candidate.replace(" ", "T", 1) if " " in candidate and "T" not in candidate else candidate

    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        try:
            parsed_date = date.fromisoformat(raw)
        except ValueError as exc:
            raise TimeParseError(
                f"{field}={raw!r} is not valid ISO 8601; expected e.g. 2026-11-18T03:19:00Z"
            ) from exc
        return datetime(parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=UTC)

    return ensure_utc(parsed, field=field)


def to_utc_iso(value: datetime, *, field: str = "timestamp") -> str:
    """Serialise an aware datetime as UTC ISO 8601 with a ``Z`` suffix."""

    return ensure_utc(value, field=field).strftime(UTC_ISO_FORMAT)


def to_utc_iso_millis(value: datetime, *, field: str = "timestamp") -> str:
    """Serialise with milliseconds; reserved for high-resolution logs."""

    aware = ensure_utc(value, field=field)
    return aware.strftime("%Y-%m-%dT%H:%M:%S.") + f"{aware.microsecond // 1000:03d}Z"


def resolve_now(value: str | datetime | None = None, *, field: str = "--now") -> datetime:
    """Resolve an optional operator-supplied clock override.

    ``None`` means the real clock.  Strings are parsed with :func:`parse_utc`.
    The result is always aware UTC.
    """

    if value is None:
        return utc_now()
    return parse_utc(value, field=field)


def to_ist(value: datetime, *, field: str = "timestamp") -> datetime:
    """Convert a datetime to Asia/Kolkata."""

    return ensure_utc(value, field=field).astimezone(IST)


def to_timezone(value: datetime, timezone_name: str, *, field: str = "timestamp") -> datetime:
    """Convert a datetime to a named IANA timezone."""

    try:
        zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise TimeParseError(f"unknown timezone {timezone_name!r}") from exc
    return ensure_utc(value, field=field).astimezone(zone)


def format_ist(value: datetime, *, with_date: bool = True, with_utc: bool = False) -> str:
    """Format a timestamp for readers in IST.

    Example: ``18 Nov 2026 08:49 IST``.  With ``with_utc=True`` the source
    timestamp is appended as ``[2026-11-18T03:19:00Z]``.
    """

    local = to_ist(value)
    date_part = local.strftime("%d %b %Y ") if with_date else ""
    rendered = f"{date_part}{local.strftime('%H:%M')} IST"
    if with_utc:
        rendered = f"{rendered} [{to_utc_iso(value)}]"
    return rendered


def format_ist_time(value: datetime) -> str:
    """Short IST clock time, e.g. ``21:35 IST``."""

    return format_ist(value, with_date=False)


def parse_hhmm(value: str, *, field: str = "time") -> time:
    """Parse a ``HH:MM`` 24-hour clock string."""

    if not isinstance(value, str):
        raise TimeParseError(f"{field} must be an 'HH:MM' string")
    raw = value.strip()
    try:
        parsed = time.fromisoformat(raw)
    except ValueError as exc:
        raise TimeParseError(f"{field}={raw!r} is not valid HH:MM (24-hour)") from exc
    if parsed.second or parsed.microsecond:
        raise TimeParseError(f"{field}={raw!r} must not include seconds")
    return parsed


def validate_timezone(name: str, *, field: str = "timezone") -> str:
    """Validate an IANA timezone name and return it unchanged."""

    if not isinstance(name, str) or not name.strip():
        raise TimeParseError(f"{field} must be a non-empty IANA timezone name")
    try:
        ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise TimeParseError(f"{field}={name!r} is not a known IANA timezone") from exc
    return name


def _clock_on_date(day: date, clock: time, zone: ZoneInfo) -> datetime:
    local = datetime(day.year, day.month, day.day, clock.hour, clock.minute, tzinfo=zone)
    return local.astimezone(UTC)


def session_window_utc(
    day: date,
    start: str,
    end: str,
    timezone_name: str = DEFAULT_TIMEZONE,
) -> tuple[datetime, datetime]:
    """Return the UTC bounds of a trading session for one local calendar day.

    Sessions that end at or before their start are treated as overnight and
    end on the following local day.  The end bound is exclusive.
    """

    zone = ZoneInfo(timezone_name)
    start_time = parse_hhmm(start, field="session.start")
    end_time = parse_hhmm(end, field="session.end")
    start_utc = _clock_on_date(day, start_time, zone)
    end_day = day + timedelta(days=1) if end_time <= start_time else day
    end_utc = _clock_on_date(end_day, end_time, zone)
    return start_utc, end_utc


def in_session(
    value: datetime,
    start: str,
    end: str,
    timezone_name: str = DEFAULT_TIMEZONE,
) -> bool:
    """Whether a UTC instant falls inside a local-time session window."""

    local = to_timezone(value, timezone_name)
    start_time = parse_hhmm(start, field="session.start")
    end_time = parse_hhmm(end, field="session.end")
    now_time = local.time().replace(tzinfo=None)
    if start_time <= end_time:
        return start_time <= now_time < end_time
    return now_time >= start_time or now_time < end_time


def trading_date(value: datetime, timezone_name: str = DEFAULT_TIMEZONE) -> date:
    """Local calendar date used for session calculations."""

    return to_timezone(value, timezone_name).date()


def describe_duration(seconds: float) -> str:
    """Compact human duration used in CLI summaries."""

    if seconds < 1:
        return f"{seconds * 1000:.0f}ms"
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, remainder = divmod(int(seconds), 60)
    return f"{minutes}m{remainder:02d}s"


TimeFormat = Literal["utc-z"]

TIME_FORMAT: TimeFormat = "utc-z"
