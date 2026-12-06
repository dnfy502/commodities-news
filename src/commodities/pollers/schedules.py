"""Schedules for structured-data pollers.

Two shapes are enough for every source in this build:

``daily``
    A local clock time each day, with a window (default 60 minutes) in which
    the poller counts as due.  A 30-minute cycle therefore gets at most two
    attempts and database dedupe makes the second one a no-op.

``weekly_window``
    A weekday and local clock time, plus a duration and an interval.
    This is the shape of a release window: EIA Wednesday 10:30 America/New_York
    for 90 minutes, CFTC Friday 15:30 America/New_York for 90 minutes.  The
    interval is the minimum gap between two actual attempts; ``run_due_pollers``
    enforces it from a persisted last-attempt timestamp, so the dedicated timer
    and the 30-minute cycle cannot poll the same source faster than this.

All arithmetic goes through :mod:`zoneinfo`, so daylight-saving transitions are
handled by the tz database rather than by hard-coded UTC offsets.  IST has no
DST, which is why the docs quote one IST pair for EDT and another for EST.

EIA holiday rule
----------------
The WPSR normally lands Wednesday 10:30 ET.  When the Wednesday is a US federal
holiday the release has historically moved to Thursday at 12:00 ET.  There is
no machine-readable holiday flag in the EIA API, so :func:`us_federal_holiday`
computes the observed federal holiday calendar and the EIA schedule shifts to
Thursday 12:00 ET for 120 minutes.  This is a conservative assumption: it may
shift a week that EIA would have published normally.  In that case the poller
simply finds no new data inside the window; it never writes a placeholder.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Iterator, Literal, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..timeutil import UTC, to_timezone, utc_now

WEEKDAY_NAMES: Mapping[str, int] = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}
WEEKDAY_LABELS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

_SCHEDULE_RE = re.compile(
    r"^(?:(?P<daily>daily)|(?P<weekday>Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday))"
    r"\s+(?P<clock>\d{1,2}:\d{2})\s+(?P<tz>[A-Za-z_]+/[A-Za-z_/+-]+)"
    r"(?:\s*,\s*every\s+(?P<every>\d+)\s+minutes?\s+for\s+(?P<duration>\d+)\s+minutes?)?\s*$",
    re.IGNORECASE,
)


class ScheduleError(ValueError):
    """A schedule is malformed or cannot be evaluated."""


@dataclass(frozen=True, slots=True)
class Schedule:
    """When a poller is allowed to run, in its source timezone."""

    kind: Literal["daily", "weekly_window"]
    timezone: str
    clock: str
    weekday: int | None = None
    duration_minutes: int = 60
    interval_minutes: int = 60
    holiday_shift: str = ""
    label: str = ""

    def __post_init__(self) -> None:
        if self.kind not in ("daily", "weekly_window"):
            raise ScheduleError(f"unknown schedule kind {self.kind!r}")
        if self.kind == "weekly_window" and self.weekday is None:
            raise ScheduleError("a weekly_window schedule needs a weekday")
        if self.kind == "daily" and self.weekday is not None:
            raise ScheduleError("a daily schedule must not set a weekday")
        if self.weekday is not None and not 0 <= self.weekday <= 6:
            raise ScheduleError(f"weekday must be 0..6, got {self.weekday}")
        if self.duration_minutes <= 0:
            raise ScheduleError("duration_minutes must be positive")
        if self.interval_minutes <= 0:
            raise ScheduleError("interval_minutes must be positive")
        if self.holiday_shift not in ("", "eia"):
            raise ScheduleError(f"unknown holiday_shift {self.holiday_shift!r}")
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ScheduleError(f"unknown timezone {self.timezone!r}") from exc
        # parse_hhmm is strict about the HH:MM shape; import locally to keep the
        # data-only import list above readable.
        from ..timeutil import TimeParseError, parse_hhmm

        try:
            parse_hhmm(self.clock, field="schedule.clock")
        except TimeParseError as exc:
            raise ScheduleError(str(exc)) from exc

    # -- construction helpers -------------------------------------------------

    @classmethod
    def daily(cls, clock: str, timezone: str, *, duration_minutes: int = 60, label: str = "") -> Schedule:
        return cls(
            kind="daily",
            timezone=timezone,
            clock=clock,
            duration_minutes=duration_minutes,
            interval_minutes=duration_minutes,
            label=label,
        )

    @classmethod
    def weekly(
        cls,
        weekday: int,
        clock: str,
        timezone: str,
        *,
        duration_minutes: int = 60,
        interval_minutes: int = 60,
        holiday_shift: str = "",
        label: str = "",
    ) -> Schedule:
        return cls(
            kind="weekly_window",
            timezone=timezone,
            clock=clock,
            weekday=weekday,
            duration_minutes=duration_minutes,
            interval_minutes=interval_minutes,
            holiday_shift=holiday_shift,
            label=label,
        )

    # -- timezone / window math ----------------------------------------------

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def _start_on(self, day: date, *, clock: str | None = None) -> datetime:
        parsed = _parse_clock(clock or self.clock)
        local = datetime(day.year, day.month, day.day, parsed.hour, parsed.minute, tzinfo=self.zone)
        return local.astimezone(UTC)

    def _occurrence_for(self, day: date) -> tuple[datetime, datetime] | None:
        """Return the window anchored on ``day``, or ``None`` if there is none."""

        if self.kind == "daily":
            start = self._start_on(day)
            return start, start + timedelta(minutes=self.duration_minutes)

        if day.weekday() != self.weekday:
            return None

        if self.holiday_shift == "eia" and us_federal_holiday(day):
            # The published WPSR holiday note moves the release to Thursday
            # 12:00 ET (and the full tables later the same afternoon).
            start = self._start_on(day + timedelta(days=1), clock="12:00")
            return start, start + timedelta(minutes=120)

        start = self._start_on(day)
        return start, start + timedelta(minutes=self.duration_minutes)

    def occurrences(self, from_day: date, days: int = 9) -> Iterator[tuple[date, datetime, datetime]]:
        for offset in range(days):
            day = from_day + timedelta(days=offset)
            occurrence = self._occurrence_for(day)
            if occurrence is not None:
                yield day, occurrence[0], occurrence[1]

    def is_due(self, now: datetime) -> bool:
        """Whether ``now`` falls inside one of this schedule's windows."""

        local_day = to_timezone(now, self.timezone).date()
        # Yesterday covers a window that crossed midnight or a holiday shift.
        for _, start, end in self.occurrences(local_day - timedelta(days=1), 3):
            if start <= now < end:
                return True
        return False

    @property
    def minimum_interval_minutes(self) -> int:
        """The shortest allowed gap between two actual attempts.

        A release window states its cadence explicitly (EIA 2m, CFTC 10m).  A
        ``daily`` schedule is a once-a-day request, so its attempt interval is
        a full day even though its arrival window is 60 minutes; the dedicated
        timer and the 30-minute cycle must not poll it inside the same window.
        """

        if self.kind == "daily":
            return 24 * 60
        return int(self.interval_minutes)

    def window_on(self, day: date) -> tuple[datetime, datetime] | None:
        """Public helper for tests and callers that need one day's window."""

        return self._occurrence_for(day)

    def next_window(self, now: datetime) -> tuple[datetime, datetime]:
        local_day = to_timezone(now, self.timezone).date()
        for _, start, end in self.occurrences(local_day - timedelta(days=1), 10):
            if end > now:
                return start, end
        raise ScheduleError(f"no {self.kind} window found within ten days of {now.isoformat()}")

    def shift_reason(self) -> str:
        """Human note for a shifted window, or an empty string."""

        start, _ = self.next_window(utc_now())
        local = start.astimezone(self.zone)
        if self.kind == "weekly_window" and self.holiday_shift and local.weekday() != self.weekday:
            return "holiday-shifted"
        return ""

    def same_window(self, other: Schedule) -> bool:
        return (
            self.kind == other.kind
            and self.timezone == other.timezone
            and self.clock == other.clock
            and self.weekday == other.weekday
            and self.duration_minutes == other.duration_minutes
            and self.interval_minutes == other.interval_minutes
            and self.holiday_shift == other.holiday_shift
        )

    # -- display --------------------------------------------------------------

    def describe(self, now: datetime | None = None) -> str:
        instant = now or utc_now()
        start, end = self.next_window(instant)
        local_start = start.astimezone(self.zone)
        local_end = end.astimezone(self.zone)
        ist_start = start.astimezone(ZoneInfo("Asia/Kolkata"))
        ist_end = end.astimezone(ZoneInfo("Asia/Kolkata"))

        if self.kind == "weekly_window":
            assert self.weekday is not None
            prefix = f"{WEEKDAY_LABELS[self.weekday]} "
        else:
            prefix = "daily "

        if local_start.date() == local_end.date():
            source_span = f"{local_start:%H:%M}-{local_end:%H:%M}"
        else:
            source_span = f"{local_start:%a %H:%M}-{local_end:%a %H:%M}"
        if ist_start.date() == ist_end.date():
            ist_span = f"{ist_start:%H:%M}-{ist_end:%H:%M}"
        else:
            ist_span = f"{ist_start:%a %H:%M}-{ist_end:%a %H:%M}"
        if ist_start.date() != local_start.date():
            ist_span = f"{ist_start:%a} {ist_span}"

        bits = [
            f"{prefix}{source_span} {self.timezone}",
            f"({ist_span} IST)",
        ]
        if self.kind == "weekly_window" and self.interval_minutes != self.duration_minutes:
            bits.append(f"every {self.interval_minutes}m")
        if self.holiday_shift and local_start.weekday() != self.weekday:
            bits.append("(holiday-shifted)")
        return " ".join(bits)


def _parse_clock(value: str) -> time:
    try:
        return time.fromisoformat(value.strip())
    except ValueError as exc:
        raise ScheduleError(f"clock={value!r} is not HH:MM") from exc


def parse_schedule_text(text: str) -> Schedule:
    """Parse the free-text ``poller.schedule`` values used by config.yaml.

    Accepted shapes::

        daily 06:00 Asia/Kolkata
        Friday 16:00 America/New_York
        Wednesday 10:35 America/New_York, every 2 minutes for 45 minutes

    The last form becomes a ``weekly_window``.  A missing "every ... for ..."
    clause gets a 60-minute single-attempt window.  Unrecognised text raises
    :class:`ScheduleError`; callers decide whether to fall back to the source's
    canonical schedule.
    """

    match = _SCHEDULE_RE.match((text or "").strip())
    if not match:
        raise ScheduleError(f"unrecognised schedule text: {text!r}")
    clock = match.group("clock")
    timezone_name = match.group("tz")
    every = int(match.group("every")) if match.group("every") else 60
    duration = int(match.group("duration")) if match.group("duration") else 60
    if match.group("daily"):
        return Schedule.daily(clock, timezone_name, duration_minutes=duration, label=text.strip())
    weekday = WEEKDAY_NAMES[match.group("weekday").lower()]
    return Schedule.weekly(
        weekday,
        clock,
        timezone_name,
        duration_minutes=duration,
        interval_minutes=every,
        label=text.strip(),
    )


# ---------------------------------------------------------------------------
# US federal holidays (for the EIA Wednesday rule)
# ---------------------------------------------------------------------------

_MONTH_NAMES = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "sept": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def _observed(day: date) -> date:
    if day.weekday() == 5:  # Saturday -> Friday
        return day - timedelta(days=1)
    if day.weekday() == 6:  # Sunday -> Monday
        return day + timedelta(days=1)
    return day


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    if month == 12:
        last = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        last = date(year, month + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _federal_holidays(year: int) -> dict[date, str]:
    days: dict[date, str] = {}
    for month, day_of_month, name in (
        (1, 1, "New Year's Day"),
        (6, 19, "Juneteenth National Independence Day"),
        (7, 4, "Independence Day"),
        (11, 11, "Veterans Day"),
        (12, 25, "Christmas Day"),
    ):
        days[_observed(date(year, month, day_of_month))] = name
    days[_nth_weekday(year, 1, 0, 3)] = "Martin Luther King Jr. Day"
    days[_nth_weekday(year, 2, 0, 3)] = "Washington's Birthday"
    days[_last_weekday(year, 5, 0)] = "Memorial Day"
    days[_nth_weekday(year, 9, 0, 1)] = "Labor Day"
    days[_nth_weekday(year, 10, 0, 2)] = "Columbus Day"
    days[_nth_weekday(year, 11, 3, 4)] = "Thanksgiving Day"
    # A Saturday 1 January is observed on 31 December of the previous year.
    days[_observed(date(year + 1, 1, 1))] = "New Year's Day"
    return days


def us_federal_holiday(day: date) -> str | None:
    """Return the observed US federal holiday name, or ``None``.

    Covers the eleven observed federal holidays.  It is used only for the EIA
    Wednesday rule; no other poller shifts on holidays.
    """

    for year in (day.year - 1, day.year, day.year + 1):
        name = _federal_holidays(year).get(day)
        if name:
            return name
    return None


def parse_month(value: str) -> int | None:
    return _MONTH_NAMES.get(value.strip().lower().rstrip("."))


__all__ = [
    "Schedule",
    "ScheduleError",
    "WEEKDAY_LABELS",
    "WEEKDAY_NAMES",
    "parse_month",
    "parse_schedule_text",
    "us_federal_holiday",
]
