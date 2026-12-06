"""EIA weekly US crude stocks (API v2, route ``petroleum/stoc/wstk``).

Contract
--------
* URL: ``https://api.eia.gov/v2/petroleum/stoc/wstk/data/``
* Series: ``WCESTUS1`` — U.S. Ending Stocks excluding SPR of Crude Oil.
* Units: ``MBBL`` (thousand barrels).  A different unit is a schema change and
  fails the poller; it is never written as if it were MBBL.
* Auth: ``EIA_API_KEY`` query parameter.
* ``as_of_utc``: the EIA week-ending ``period`` (a Friday, midnight UTC).
* ``published_utc``: our fetch time.  EIA gives no release timestamp, so this
  is explicitly *not* an official publication time.
* Revisions: EIA returns only the current value per period.  We never update a
  row; a changed value creates a new observation with a new ``published_utc``.
* Schedule: Wednesday 10:30 America/New_York for 90 minutes, every two
  minutes.  See :mod:`commodities.pollers.schedules` for the holiday shift.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from typing import Mapping
from urllib.parse import urlencode

from ..models import Observation
from ..timeutil import UTC
from .base import (
    MissingCredential,
    PollerResult,
    SchemaChanged,
    as_number,
    check_response,
    decode_json,
    default_now,
    load_fixture,
    require_api_key,
    write_observations,
)
from .http import HttpClient, HttpResponse, as_http_client

EIA_URL = "https://api.eia.gov/v2/petroleum/stoc/wstk/data/"
EIA_SERIES_ID = "WCESTUS1"
EIA_SERIES = "weekly_us_crude_stocks"
EIA_UNIT = "MBBL"
EIA_SOURCE = "eia"
EIA_API_KEY_ENV = "EIA_API_KEY"
DEFAULT_HISTORY_ROWS = 12
EIA_REQUEST_LIMIT = 5000


def eia_url(
    api_key: str,
    *,
    length: int = DEFAULT_HISTORY_ROWS,
    now: datetime | None = None,
) -> str:
    """Build the one documented EIA v2 query.

    ``length`` is deliberately small and the query is bounded by ``start`` and
    ``end``.  Without a date bound the route reports
    ``warnings=[{"warning":"incomplete return"}]`` even when it returns the
    requested rows, because the series has 2,300+ weeks.  Bounding the window
    keeps the response genuinely narrow and avoids treating a harmless warning
    as a schema failure.
    """

    end = (now or default_now(None)).date()
    start = end - timedelta(days=max(28, int(length) * 7 + 14))
    params = [
        ("api_key", api_key),
        ("frequency", "weekly"),
        ("data[0]", "value"),
        ("facets[series][]", EIA_SERIES_ID),
        ("start", start.isoformat()),
        ("end", end.isoformat()),
        ("length", str(EIA_REQUEST_LIMIT)),
        ("sort[0][column]", "period"),
        ("sort[0][direction]", "desc"),
    ]
    return f"{EIA_URL}?{urlencode(params)}"


def _period_as_of(value: object, *, index: int) -> datetime:
    if not isinstance(value, str):
        raise SchemaChanged(f"EIA: row {index} period is {type(value).__name__}, expected YYYY-MM-DD")
    raw = value.strip()
    try:
        parsed = date.fromisoformat(raw)
    except ValueError as exc:
        raise SchemaChanged(f"EIA: row {index} period={raw!r} is not YYYY-MM-DD") from exc
    return datetime(parsed.year, parsed.month, parsed.day, tzinfo=UTC)


def parse_eia(payload: bytes | str, *, published_utc: datetime | None = None) -> list[Observation]:
    """Parse an EIA v2 JSON body into observations.

    Raises :class:`SchemaChanged` on a missing ``response.data``, a changed
    series id or unit, a non-numeric value, or a body with no usable values.
    A documented ``null`` value (holiday-shortened week) is skipped; if every
    row is null the poller fails rather than writing an empty week.
    """

    document = decode_json(payload, source="EIA")
    if not isinstance(document, dict):
        raise SchemaChanged(f"EIA: top level is {type(document).__name__}, expected an object")

    warnings = document.get("warnings")
    if isinstance(warnings, list):
        for warning in warnings:
            text = str(warning.get("warning", "") if isinstance(warning, dict) else warning).lower()
            if "incomplete return" in text:
                raise SchemaChanged(
                    "EIA: response was truncated ('incomplete return'); narrow the query instead of using partial data"
                )

    response = document.get("response")
    if not isinstance(response, dict):
        raise SchemaChanged("EIA: response object is missing")
    frequency = response.get("frequency")
    if frequency is not None and frequency != "weekly":
        raise SchemaChanged(f"EIA: response frequency={frequency!r}, expected 'weekly'")
    rows = response.get("data")
    if not isinstance(rows, list):
        raise SchemaChanged("EIA: response.data is missing or not a list")
    if not rows:
        raise SchemaChanged("EIA: response.data is empty")

    observations: list[Observation] = []
    seen_periods: set[datetime] = set()
    skipped_null = 0
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise SchemaChanged(f"EIA: row {index} is {type(row).__name__}, expected an object")
        series_id = row.get("series")
        if series_id != EIA_SERIES_ID:
            raise SchemaChanged(f"EIA: row {index} series={series_id!r}, expected {EIA_SERIES_ID!r}")
        units = row.get("units")
        if units != EIA_UNIT:
            raise SchemaChanged(f"EIA: row {index} units={units!r}, expected {EIA_UNIT!r}")
        as_of = _period_as_of(row.get("period"), index=index)
        value = row.get("value")
        if value is None:
            skipped_null += 1
            continue
        number = as_number(value, field_name=f"row {index} value", source="EIA")
        if as_of in seen_periods:
            raise SchemaChanged(f"EIA: duplicate period {as_of.date().isoformat()} in one response")
        seen_periods.add(as_of)
        observations.append(
            Observation(
                series=EIA_SERIES,
                as_of_utc=as_of,
                published_utc=published_utc,
                value=number,
                unit=EIA_UNIT,
                source=EIA_SOURCE,
            )
        )

    if not observations:
        detail = f" ({skipped_null} null weeks skipped)" if skipped_null else ""
        raise SchemaChanged(f"EIA: no usable values in response{detail}")
    return observations


def run_eia(
    conn: sqlite3.Connection,
    *,
    now: str | datetime | None = None,
    dry_run: bool = False,
    fixture: bytes | str | None = None,
    http: HttpClient | None = None,
    api_key: str | None = None,
    api_key_env: str = EIA_API_KEY_ENV,
    env: Mapping[str, str] | None = None,
    name: str = "eia",
) -> PollerResult:
    """Fetch (or read a fixture) and append new EIA observations.

    A missing key returns ``status=skipped`` with a clear message.  Transport
    and parse failures raise :class:`PollerError`; :func:`run_due_pollers`
    converts them into a failed result so one source cannot stop the others.
    """

    instant = default_now(now)
    fetched_at = instant

    if fixture is not None:
        payload = load_fixture(fixture)
    else:
        try:
            key = require_api_key(api_key, env=env, api_key_env=api_key_env, source="EIA")
        except MissingCredential as exc:
            return PollerResult(
                name=name,
                status="skipped",
                detail=str(exc),
                error=str(exc),
                fetched_at=instant,
            )
        response: HttpResponse = as_http_client(http).get(
            eia_url(key, now=instant), accept="application/json"
        )
        check_response(response, source="EIA", detect_block=False)
        fetched_at = response.fetched_at
        payload = response.body

    observations = parse_eia(payload, published_utc=fetched_at)
    report = write_observations(conn, observations, now=instant, dry_run=dry_run)
    latest = max(observation.as_of_utc for observation in observations)

    if dry_run:
        detail = (
            f"dry-run: {report.candidates} new observation(s) would be written "
            f"from {len(observations)} parsed row(s); latest week {latest.date().isoformat()}"
        )
    elif report.written:
        detail = (
            f"{report.written} new observation(s) from {len(observations)} parsed row(s); "
            f"latest week {latest.date().isoformat()}"
        )
    else:
        detail = (
            f"no new rows: {len(observations)} parsed row(s) already stored; "
            f"latest week {latest.date().isoformat()}"
        )

    return PollerResult(
        name=name,
        status="ok",
        observations_written=report.written,
        events_written=0,
        detail=detail,
        fetched_at=fetched_at,
    )


__all__ = [
    "DEFAULT_HISTORY_ROWS",
    "EIA_API_KEY_ENV",
    "EIA_SERIES",
    "EIA_SERIES_ID",
    "EIA_SOURCE",
    "EIA_UNIT",
    "EIA_URL",
    "eia_url",
    "parse_eia",
    "run_eia",
]
