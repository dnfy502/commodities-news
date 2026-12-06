"""FRED release calendar — dates only, five release ids, events table only.

This poller deliberately does **not** fetch or store series values.  FRED's
terms forbid caching its content in a database, and the release *dates* are
what the scheduler needs.  The required notice is in ``docs/POLLERS.md`` and
in :data:`FRED_NOTICE`:

    This product uses the FRED® API but is not endorsed or certified by the
    Federal Reserve Bank of St. Louis.

Contract
--------
* URL: ``https://api.stlouisfed.org/fred/release/dates``.
* Auth: ``FRED_API_KEY`` query parameter.
* Every request passes ``include_release_dates_with_no_data=true``; without
  it FRED silently drops future dates, which is the classic empty-calendar
  bug.
* Release ids: 10 CPI, 46 PPI, 50 Employment Situation (payrolls), 53 GDP,
  101 FOMC Press Release.
* Output: ``events`` rows with ``kind='fred_release'``, the release title,
  an assumed release time in America/New_York, and the affected instruments.
  No ``observations`` rows are ever written.
* The time of day is not part of FRED's date payload.  CPI/PPI/payrolls/GDP
  are assumed at 08:30 ET and the FOMC press release at 14:00 ET; that is a
  scheduling assumption, documented as such, not a FRED fact.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Mapping
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from ..models import Event
from ..timeutil import UTC, to_timezone, utc_now
from .base import (
    MissingCredential,
    PollerResult,
    SchemaChanged,
    check_response,
    decode_json,
    default_now,
    load_fixture,
    require_api_key,
    write_events,
)
from .http import HttpClient, HttpResponse, as_http_client

FRED_URL = "https://api.stlouisfed.org/fred/release/dates"
FRED_API_KEY_ENV = "FRED_API_KEY"
FRED_KIND = "fred_release"
FRED_NOTICE = (
    "This product uses the FRED® API but is not endorsed or certified by the "
    "Federal Reserve Bank of St. Louis."
)
FRED_EASTERN = ZoneInfo("America/New_York")
DEFAULT_HORIZON_DAYS = 60

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True, slots=True)
class FredRelease:
    release_id: int
    name: str
    instruments: tuple[str, ...]
    time_et: str = "08:30"


FRED_RELEASES: tuple[FredRelease, ...] = (
    FredRelease(10, "Consumer Price Index", ("gold", "silver", "copper"), "08:30"),
    FredRelease(46, "Producer Price Index", ("gold", "silver", "copper"), "08:30"),
    FredRelease(50, "Employment Situation", ("gold", "silver", "copper"), "08:30"),
    FredRelease(53, "Gross Domestic Product", ("copper", "crude"), "08:30"),
    FredRelease(101, "FOMC Press Release", ("gold", "silver"), "14:00"),
)
FRED_BY_ID: dict[int, FredRelease] = {release.release_id: release for release in FRED_RELEASES}


def fred_url(release_id: int, api_key: str, *, limit: int = 1000) -> str:
    params = [
        ("release_id", str(release_id)),
        ("api_key", api_key),
        ("file_type", "json"),
        ("include_release_dates_with_no_data", "true"),
        ("sort_order", "asc"),
        ("limit", str(max(1, int(limit)))),
    ]
    return f"{FRED_URL}?{urlencode(params)}"


def _event_scheduled(release: FredRelease, day: date) -> datetime:
    clock = time.fromisoformat(release.time_et)
    local = datetime(day.year, day.month, day.day, clock.hour, clock.minute, tzinfo=FRED_EASTERN)
    return local.astimezone(UTC)


def _release_date(value: Any, *, release_id: int) -> date:
    if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
        raise SchemaChanged(f"FRED release {release_id}: date={value!r} is not YYYY-MM-DD")
    raw = value.strip()
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise SchemaChanged(f"FRED release {release_id}: date={raw!r} is not a real date") from exc


def parse_fred_release(
    payload: bytes | str,
    release: FredRelease,
    *,
    now: datetime | None = None,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
) -> list[Event]:
    """Parse one ``release/dates`` response into future events.

    An empty list is valid: the release may have no dates in the horizon.
    A missing ``release_dates`` field, a mismatched release id, or a malformed
    date is a schema change and raises.
    """

    instant = now or utc_now()
    document = decode_json(payload, source=f"FRED release {release.release_id}")
    if not isinstance(document, dict):
        raise SchemaChanged(f"FRED release {release.release_id}: top level is not an object")
    rows = document.get("release_dates")
    if not isinstance(rows, list):
        raise SchemaChanged(
            f"FRED release {release.release_id}: release_dates is missing; "
            "the API shape changed (or include_release_dates_with_no_data was dropped)"
        )

    today_et = to_timezone(instant, "America/New_York").date()
    horizon_end = today_et + timedelta(days=max(0, int(horizon_days)))
    events: list[Event] = []
    seen: set[tuple[str, datetime]] = set()

    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise SchemaChanged(f"FRED release {release.release_id}: release_dates[{index}] is not an object")
        raw_id = row.get("release_id")
        try:
            row_release_id = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise SchemaChanged(
                f"FRED release {release.release_id}: release_dates[{index}].release_id={raw_id!r} is not an integer"
            ) from exc
        if row_release_id != release.release_id:
            raise SchemaChanged(
                f"FRED release {release.release_id}: response contains release_id={row_release_id}; refusing mixed data"
            )

        title = row.get("release_name") or release.name
        if not isinstance(title, str) or not title.strip():
            raise SchemaChanged(
                f"FRED release {release.release_id}: release_dates[{index}].release_name is missing"
            )
        day = _release_date(row.get("date"), release_id=release.release_id)
        if day < today_et or day > horizon_end:
            continue

        scheduled = _event_scheduled(release, day)
        key = (title.strip(), scheduled)
        if key in seen:
            continue
        seen.add(key)
        events.append(
            Event(
                name=title.strip(),
                scheduled_utc=scheduled,
                kind=FRED_KIND,
                status="scheduled",
                instruments=release.instruments,
            )
        )

    events.sort(key=lambda event: event.scheduled_utc)
    return events


def parse_fred_bundle(
    payload: bytes | str,
    *,
    now: datetime | None = None,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
) -> list[Event]:
    """Parse a fixture bundle keyed by release id.

    The live poller makes five requests, one per release.  A fixture is one
    file: ``{"10": {"release_dates": [...]}, "46": ...}``.  A raw single
    ``{"release_dates": [...]}`` body is rejected because it cannot say which
    release it belongs to.
    """

    document = decode_json(payload, source="FRED fixture")
    if not isinstance(document, dict):
        raise SchemaChanged("FRED fixture: top level is not an object")
    if "release_dates" in document:
        raise SchemaChanged(
            "FRED fixture: expected a bundle keyed by release id; a bare response needs a release id"
        )
    events: list[Event] = []
    for release in FRED_RELEASES:
        raw = document.get(str(release.release_id))
        if raw is None:
            raw = document.get(release.release_id)  # type: ignore[arg-type]
        if raw is None:
            raise SchemaChanged(f"FRED fixture: missing release id {release.release_id}")
        if isinstance(raw, list):
            raw = {"release_dates": raw}
        if not isinstance(raw, dict):
            raise SchemaChanged(f"FRED fixture: release {release.release_id} is not an object")
        events.extend(
            parse_fred_release(
                json.dumps(raw),
                release,
                now=now,
                horizon_days=horizon_days,
            )
        )

    # Two releases can share a minute; dedupe on the same key as the writer.
    unique: dict[tuple[str, datetime], Event] = {}
    for event in events:
        unique.setdefault((event.name, event.scheduled_utc), event)
    return sorted(unique.values(), key=lambda event: (event.scheduled_utc, event.name))


def run_fred_calendar(
    conn: sqlite3.Connection,
    *,
    now: str | datetime | None = None,
    dry_run: bool = False,
    fixture: bytes | str | None = None,
    http: HttpClient | None = None,
    api_key: str | None = None,
    api_key_env: str = FRED_API_KEY_ENV,
    env: Mapping[str, str] | None = None,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    name: str = "fred",
) -> PollerResult:
    """Fetch five release calendars and append dated events only.

    If any of the five requests fails, the whole run fails before writing:
    a partial calendar is worse than a visible failure.  No series values are
    requested or stored.
    """

    instant = default_now(now)
    fetched_at = instant

    if fixture is not None:
        payload = load_fixture(fixture)
        events = parse_fred_bundle(payload, now=instant, horizon_days=horizon_days)
    else:
        try:
            key = require_api_key(api_key, env=env, api_key_env=api_key_env, source="FRED")
        except MissingCredential as exc:
            return PollerResult(
                name=name,
                status="skipped",
                detail=str(exc),
                error=str(exc),
                fetched_at=instant,
            )
        client = as_http_client(http)
        events = []
        for release in FRED_RELEASES:
            response: HttpResponse = client.get(
                fred_url(release.release_id, key), accept="application/json"
            )
            check_response(response, source=f"FRED release {release.release_id}", detect_block=False)
            fetched_at = response.fetched_at
            events.extend(
                parse_fred_release(
                    response.body,
                    release,
                    now=instant,
                    horizon_days=horizon_days,
                )
            )
        unique: dict[tuple[str, datetime], Event] = {}
        for event in events:
            unique.setdefault((event.name, event.scheduled_utc), event)
        events = sorted(unique.values(), key=lambda event: (event.scheduled_utc, event.name))

    if not events:
        raise SchemaChanged(
            "FRED: all five release calendars returned no dates in the "
            f"{horizon_days}-day horizon; the include_release_dates_with_no_data flag "
            "or the release ids may have changed"
        )

    report = write_events(conn, events, now=instant, dry_run=dry_run)
    release_count = len(FRED_RELEASES)

    if dry_run:
        detail = (
            f"dry-run: {release_count} release calendar(s), {len(events)} event(s) in "
            f"{horizon_days}-day horizon, {report.candidates} new event(s) would be written; no FRED values"
        )
    elif report.written:
        detail = (
            f"{release_count} release calendar(s), {len(events)} event(s) in {horizon_days}-day horizon, "
            f"{report.written} new event(s); no FRED values stored"
        )
    else:
        detail = (
            f"no new events: {len(events)} event(s) in {horizon_days}-day horizon already stored; "
            "no FRED values stored"
        )

    return PollerResult(
        name=name,
        status="ok",
        observations_written=0,
        events_written=report.written,
        detail=detail,
        fetched_at=fetched_at,
    )


__all__ = [
    "DEFAULT_HORIZON_DAYS",
    "FRED_API_KEY_ENV",
    "FRED_BY_ID",
    "FRED_KIND",
    "FRED_NOTICE",
    "FRED_RELEASES",
    "FRED_URL",
    "FredRelease",
    "fred_url",
    "parse_fred_bundle",
    "parse_fred_release",
    "run_fred_calendar",
]
