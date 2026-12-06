"""CFTC Commitments of Traders — legacy, futures only (Socrata ``6dca-aqww``).

Contract
--------
* URL: ``https://publicreporting.cftc.gov/resource/6dca-aqww.json``, no token.
* Contract codes are the stable key.  Names drift: in 2026 the WTI row is
  ``WTI-PHYSICAL - NEW YORK MERCANTILE EXCHANGE``, not the older
  ``CRUDE OIL, LIGHT SWEET``.  Exact code match only.
* We store the noncommercial net position (long minus short, spreads excluded)
  as ``cot_<instrument>_net`` and total open interest as
  ``cot_<instrument>_open_interest``, both in contracts.
* ``as_of_utc`` is the CFTC report date (a Tuesday, midnight UTC), not the
  Friday release time.
* ``published_utc`` is our fetch time: CFTC gives no per-row release stamp.
* Corrections: CFTC says historical data is not updated once published, so a
  correction arrives as a new week.  The append-only writer handles either.
* Schedule: Friday 15:30 America/New_York (90-minute window, every 10
  minutes).  See :mod:`commodities.pollers.schedules`.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime
from typing import Any
from urllib.parse import urlencode

from ..models import Observation
from ..timeutil import UTC
from .base import (
    PollerResult,
    SchemaChanged,
    as_number,
    check_response,
    decode_json,
    default_now,
    load_fixture,
    write_observations,
)
from .http import HttpClient, HttpResponse, as_http_client

CFTC_URL = "https://publicreporting.cftc.gov/resource/6dca-aqww.json"
CFTC_SOURCE = "cftc"
CFTC_UNIT = "contracts"

# Instrument name -> (contract code, market label in 2026, legacy fallback).
# The label is documentation only; the code is the key.
CFTC_CONTRACTS: dict[str, tuple[str, str]] = {
    "gold": ("088691", "GOLD - COMMODITY EXCHANGE INC."),
    "silver": ("084691", "SILVER - COMMODITY EXCHANGE INC."),
    "copper": ("085692", "COPPER- #1 - COMMODITY EXCHANGE INC."),
    "crude": ("067651", "WTI-PHYSICAL - NEW YORK MERCANTILE EXCHANGE"),
}
CFTC_CODES: dict[str, str] = {code: instrument for instrument, (code, _) in CFTC_CONTRACTS.items()}

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:T.*)?$")


def cftc_url(*, limit: int = 24) -> str:
    """Filtered Socrata query: only the four contract codes, newest first."""

    codes = sorted(CFTC_CODES)
    where = "cftc_contract_market_code in(" + ",".join(f"'{code}'" for code in codes) + ")"
    params = [
        ("$where", where),
        ("$order", "report_date_as_yyyy_mm_dd DESC"),
        ("$limit", str(max(1, int(limit)))),
    ]
    return f"{CFTC_URL}?{urlencode(params)}"


def _report_date(value: Any, *, row_index: int) -> date:
    if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
        raise SchemaChanged(
            f"CFTC: row {row_index} report_date_as_yyyy_mm_dd={value!r} is not YYYY-MM-DD[THH:MM:SS]"
        )
    raw = value.strip()[:10]
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise SchemaChanged(f"CFTC: row {row_index} report date={raw!r} is not a real date") from exc


def parse_cftc(payload: bytes | str, *, published_utc: datetime | None = None) -> list[Observation]:
    """Parse a Socrata response into net-position and open-interest rows.

    The latest report date must be present for *all four* contracts.  A
    missing code is treated as a schema/query change and fails the poller; it
    is never written as a zero position.
    """

    document = decode_json(payload, source="CFTC")
    if not isinstance(document, list):
        raise SchemaChanged(f"CFTC: top level is {type(document).__name__}, expected an array")
    if not document:
        raise SchemaChanged("CFTC: response array is empty")

    by_code: dict[str, list[tuple[date, dict[str, Any]]]] = {code: [] for code in CFTC_CODES}
    for index, row in enumerate(document):
        if not isinstance(row, dict):
            raise SchemaChanged(f"CFTC: row {index} is {type(row).__name__}, expected an object")
        raw_code = row.get("cftc_contract_market_code")
        if not isinstance(raw_code, str) or not raw_code.strip():
            raise SchemaChanged(
                f"CFTC: row {index} has no cftc_contract_market_code; "
                "the Socrata schema may have changed"
            )
        code = raw_code.strip()
        if code not in CFTC_CODES:
            # Near-misses (MICRO GOLD, WTI FINANCIAL, ICE Brent) are expected
            # if the filter is ever relaxed, and must not create series.
            continue
        by_code[code].append((_report_date(row.get("report_date_as_yyyy_mm_dd"), row_index=index), row))

    missing = [code for code, rows in by_code.items() if not rows]
    if missing:
        raise SchemaChanged(
            "CFTC: response is missing contract code(s) " + ", ".join(sorted(missing)) + "; refusing partial COT"
        )

    latest = max(day for rows in by_code.values() for day, _ in rows)
    selected: dict[str, dict[str, Any]] = {}
    for code, rows in by_code.items():
        at_latest = [row for day, row in rows if day == latest]
        if len(at_latest) != 1:
            raise SchemaChanged(
                f"CFTC: contract {code} has {len(at_latest)} rows for report date {latest.isoformat()}, expected 1"
            )
        selected[code] = at_latest[0]

    as_of = datetime(latest.year, latest.month, latest.day, tzinfo=UTC)
    observations: list[Observation] = []
    for instrument, (code, _label) in CFTC_CONTRACTS.items():
        row = selected[code]
        open_interest = as_number(row.get("open_interest_all"), field_name=f"{code} open_interest_all", source="CFTC")
        long_positions = as_number(
            row.get("noncomm_positions_long_all"),
            field_name=f"{code} noncomm_positions_long_all",
            source="CFTC",
        )
        short_positions = as_number(
            row.get("noncomm_positions_short_all"),
            field_name=f"{code} noncomm_positions_short_all",
            source="CFTC",
        )
        net = long_positions - short_positions
        observations.append(
            Observation(
                series=f"cot_{instrument}_net",
                as_of_utc=as_of,
                published_utc=published_utc,
                value=net,
                unit=CFTC_UNIT,
                source=CFTC_SOURCE,
            )
        )
        observations.append(
            Observation(
                series=f"cot_{instrument}_open_interest",
                as_of_utc=as_of,
                published_utc=published_utc,
                value=open_interest,
                unit=CFTC_UNIT,
                source=CFTC_SOURCE,
            )
        )
    return observations


def run_cftc(
    conn: sqlite3.Connection,
    *,
    now: str | datetime | None = None,
    dry_run: bool = False,
    fixture: bytes | str | None = None,
    http: HttpClient | None = None,
    name: str = "cftc",
) -> PollerResult:
    """Fetch the Socrata JSON (or fixture) and append new COT observations."""

    instant = default_now(now)
    fetched_at = instant
    if fixture is not None:
        payload = load_fixture(fixture)
    else:
        response: HttpResponse = as_http_client(http).get(cftc_url(), accept="application/json")
        check_response(response, source="CFTC", detect_block=False)
        fetched_at = response.fetched_at
        payload = response.body

    observations = parse_cftc(payload, published_utc=fetched_at)
    report = write_observations(conn, observations, now=instant, dry_run=dry_run)
    latest = max(observation.as_of_utc for observation in observations)

    if dry_run:
        detail = (
            f"dry-run: {report.candidates} new observation(s) would be written "
            f"from report {latest.date().isoformat()}"
        )
    elif report.written:
        detail = f"{report.written} new observation(s) from report {latest.date().isoformat()}"
    else:
        detail = f"no new rows: report {latest.date().isoformat()} already stored"

    return PollerResult(
        name=name,
        status="ok",
        observations_written=report.written,
        events_written=0,
        detail=detail,
        fetched_at=fetched_at,
    )


__all__ = [
    "CFTC_CODES",
    "CFTC_CONTRACTS",
    "CFTC_SOURCE",
    "CFTC_UNIT",
    "CFTC_URL",
    "cftc_url",
    "parse_cftc",
    "run_cftc",
]
