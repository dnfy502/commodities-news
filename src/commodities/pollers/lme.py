"""LME warehouse stocks — official path blocked, Westmetall mirror probationary.

Official path
-------------
``https://www.lme.com/en/market-data/warehouse-stocks`` is behind a Cloudflare
bot challenge (HTTP 403, ``Just a moment...``).  The poller attempts it once,
politely, and classifies the challenge as ``status=blocked``.  It never
rotates user agents, proxies, or uses a browser to defeat the challenge.  No
verified free official LME API exists, and the official file format is
unverified, so a surprising HTTP 200 is a loud failure, not a guess.

Westmetall fallback
-------------------
``https://www.westmetall.com/en/markdaten.php`` publishes an ``LME Stocks``
table (metal, tonnes, change) one business day behind.  robots.txt is
permissive, but automation/redistribution permission is unproven.  The fallback
is therefore **disabled by default** and every row is labelled
``westmetall (mirror of LME, probationary)``.  Enable it deliberately with
``LME_WESTMETALL_FALLBACK=1`` after the permission question is answered.

The parser finds the table by header text, not by column position.  A missing
header, a missing copper row, or an unparseable number raises
:class:`SchemaChanged`; it never writes a zero.
"""

from __future__ import annotations

import html as html_module
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from typing import Mapping

from ..models import Observation
from ..timeutil import UTC
from .base import (
    PollerError,
    PollerResult,
    SchemaChanged,
    check_response,
    classify_block,
    default_now,
    load_fixture,
    write_observations,
)
from .http import HttpClient, HttpResponse, as_http_client
from .schedules import parse_month

LME_OFFICIAL_URL = "https://www.lme.com/en/market-data/warehouse-stocks"
WESTMETALL_URL = "https://www.westmetall.com/en/markdaten.php"
LME_OFFICIAL_SOURCE = "lme"
WESTMETALL_SOURCE = "westmetall (mirror of LME, probationary)"
LME_FALLBACK_ENV = "LME_WESTMETALL_FALLBACK"

LME_SERIES: dict[str, str] = {
    "copper": "lme_copper_stocks_t",
    "aluminium": "lme_aluminium_stocks_t",
}
_METAL_ALIASES = {
    "copper": "copper",
    "aluminium": "aluminium",
    "aluminum": "aluminium",
    "zinc": "zinc",
    "lead": "lead",
    "nickel": "nickel",
    "tin": "tin",
}

_DATE_PATTERNS = (
    re.compile(
        r"LME\s+Stocks\s+(?:as\s+of\s+|on\s+)?(?P<day>\d{1,2})\.?\s+(?P<month>[A-Za-z]+)\.?\s+(?P<year>\d{4})",
        re.IGNORECASE,
    ),
    re.compile(
        r"LME\s+Stocks\s*[:\-]?\s*(?P<month>[A-Za-z]+)\s+(?P<day>\d{1,2}),?\s+(?P<year>\d{4})",
        re.IGNORECASE,
    ),
)
_TABLE_RE = re.compile(r"<table\b[^>]*>(.*?)</table>", re.IGNORECASE | re.DOTALL)
_ROW_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_CELL_RE = re.compile(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(frozen=True, slots=True)
class LmeStockRow:
    metal: str
    stocks_t: float
    change_t: float | None = None


@dataclass(frozen=True, slots=True)
class WestmetallTable:
    as_of: date
    rows: tuple[LmeStockRow, ...]


def _clean_cell(value: str) -> str:
    text = _TAG_RE.sub(" ", value)
    text = html_module.unescape(text)
    text = text.replace("\u00a0", " ").replace("\u202f", " ")
    return re.sub(r"\s+", " ", text).strip()


def _parse_number(text: str, *, field_name: str, allow_suffix: bool = False) -> float | None:
    raw = text.strip()
    if not raw:
        return None
    if allow_suffix:
        raw = re.sub(r"\s*(?:t|tonnes?|tons?)$", "", raw, flags=re.IGNORECASE)
    raw = raw.replace("\u2212", "-").replace("\u2013", "-").replace("\u2014", "-")
    raw = raw.replace(",", "").replace(" ", "")
    if not raw or raw in ("-", "n/a", "na"):
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise SchemaChanged(f"Westmetall: {field_name}={text!r} is not numeric") from exc


def _table_date(page: str) -> date:
    for pattern in _DATE_PATTERNS:
        match = pattern.search(page)
        if not match:
            continue
        month = parse_month(match.group("month"))
        if month is None:
            continue
        try:
            return date(int(match.group("year")), month, int(match.group("day")))
        except ValueError as exc:
            raise SchemaChanged(f"Westmetall: LME Stocks date is not a real date: {match.group(0)!r}") from exc
    raise SchemaChanged("Westmetall: 'LME Stocks <date>' heading not found; the page moved or changed shape")


def _rows(table_html: str) -> list[list[str]]:
    parsed: list[list[str]] = []
    for row_html in _ROW_RE.findall(table_html):
        cells = [_clean_cell(cell) for cell in _CELL_RE.findall(row_html)]
        if cells:
            parsed.append(cells)
    return parsed


def parse_westmetall(payload: bytes | str, *, fetched_at: datetime | None = None) -> WestmetallTable:
    """Parse the Westmetall ``LME Stocks`` table.

    ``fetched_at`` is accepted for symmetry with the other parsers; the
    observation's ``as_of`` is the table date, not the fetch time.
    """

    if isinstance(payload, (bytes, bytearray)):
        page = bytes(payload).decode("utf-8-sig", errors="replace")
    else:
        page = str(payload)
    if not page.strip():
        raise SchemaChanged("Westmetall: empty response body")
    if "<title>just a moment" in page.lower():
        raise SchemaChanged("Westmetall: got a Cloudflare challenge page, not the stocks table")

    as_of = _table_date(page)
    selected_rows: list[LmeStockRow] | None = None
    header_seen = False

    for table_html in _TABLE_RE.findall(page):
        rows = _rows(table_html)
        metal_index = stock_index = change_index = None
        header_at = None
        for index, cells in enumerate(rows):
            lowered = [cell.casefold() for cell in cells]
            possible_metal = next(
                (i for i, cell in enumerate(lowered) if "metal" in cell or cell.strip() == "lme"),
                None,
            )
            possible_stock = next((i for i, cell in enumerate(lowered) if "stock" in cell), None)
            if possible_metal is not None and possible_stock is not None:
                metal_index, stock_index = possible_metal, possible_stock
                change_index = next((i for i, cell in enumerate(lowered) if "change" in cell), None)
                header_at = index
                header_seen = True
                break
        if header_at is None or metal_index is None or stock_index is None:
            continue

        parsed_rows: list[LmeStockRow] = []
        seen_metals: set[str] = set()
        for cells in rows[header_at + 1 :]:
            if len(cells) <= max(metal_index, stock_index):
                continue
            metal_text = cells[metal_index].strip()
            if not metal_text:
                continue
            metal_key = metal_text.casefold().strip(" .")
            if metal_key.startswith("total") or metal_key in ("metal", "lme"):
                continue
            canonical = _METAL_ALIASES.get(metal_key, metal_key.replace(" ", "_"))
            if canonical in seen_metals:
                raise SchemaChanged(f"Westmetall: duplicate metal row {metal_text!r}")
            stocks = _parse_number(
                cells[stock_index],
                field_name=f"{metal_text} stocks",
                allow_suffix=True,
            )
            if stocks is None:
                if canonical in LME_SERIES:
                    raise SchemaChanged(f"Westmetall: {metal_text} stock value is blank")
                continue
            change = None
            if change_index is not None and change_index < len(cells):
                change = _parse_number(cells[change_index], field_name=f"{metal_text} change")
            seen_metals.add(canonical)
            parsed_rows.append(LmeStockRow(metal=canonical, stocks_t=stocks, change_t=change))

        if not parsed_rows:
            continue
        if not any(row.metal == "copper" for row in parsed_rows):
            raise SchemaChanged("Westmetall: LME Stocks table found but no copper row")
        selected_rows = parsed_rows
        break

    if not header_seen:
        raise SchemaChanged("Westmetall: LME Stocks table header not found; the page changed shape")
    if selected_rows is None:
        raise SchemaChanged("Westmetall: LME Stocks table found but contained no stock rows")
    return WestmetallTable(as_of=as_of, rows=tuple(selected_rows))


def _fallback_enabled(explicit: bool | None, env: Mapping[str, str] | None) -> bool:
    if explicit is not None:
        return explicit
    source = env if env is not None else os.environ
    return str(source.get(LME_FALLBACK_ENV, "")).strip().lower() in ("1", "true", "yes", "on")


def _challenge_reason(response: HttpResponse) -> str | None:
    reason = classify_block(response.status, response.body)
    if reason is not None:
        return reason
    text = response.text.lower()
    if "just a moment" in text or "cf-browser-verification" in text or "__cf_bm" in text:
        return f"Cloudflare bot challenge (HTTP {response.status})"
    return None


def _observations_from_table(
    table: WestmetallTable,
    *,
    published_utc: datetime,
    source: str,
) -> list[Observation]:
    as_of = datetime(table.as_of.year, table.as_of.month, table.as_of.day, tzinfo=UTC)
    observations: list[Observation] = []
    for row in table.rows:
        series = LME_SERIES.get(row.metal)
        if series is None:
            continue
        observations.append(
            Observation(
                series=series,
                as_of_utc=as_of,
                published_utc=published_utc,
                value=row.stocks_t,
                unit="t",
                source=source,
            )
        )
    if not observations:
        raise SchemaChanged("Westmetall: no configured LME series (copper/aluminium) in the table")
    return observations


def run_lme(
    conn: sqlite3.Connection,
    *,
    now: str | datetime | None = None,
    dry_run: bool = False,
    fixture: bytes | str | None = None,
    http: HttpClient | None = None,
    allow_fallback: bool | None = None,
    env: Mapping[str, str] | None = None,
    name: str = "lme",
) -> PollerResult:
    """Attempt official LME, then optionally the probationary Westmetall mirror.

    A fixture is always treated as a Westmetall page, because that is the only
    format this project can parse.
    """

    instant = default_now(now)
    fallback = _fallback_enabled(allow_fallback, env)
    client = as_http_client(http)

    if fixture is not None:
        payload = load_fixture(fixture)
        table = parse_westmetall(payload, fetched_at=instant)
        observations = _observations_from_table(table, published_utc=instant, source=WESTMETALL_SOURCE)
        report = write_observations(conn, observations, now=instant, dry_run=dry_run)
        if dry_run:
            detail = (
                f"dry-run: fixture Westmetall table dated {table.as_of.isoformat()}; "
                f"{report.candidates} observation(s) would be written"
            )
        else:
            detail = (
                f"fixture: Westmetall table dated {table.as_of.isoformat()}; "
                f"{report.written} new observation(s), probationary source"
            )
        return PollerResult(
            name=name,
            status="ok",
            observations_written=report.written,
            events_written=0,
            detail=detail,
            fetched_at=instant,
        )

    official: HttpResponse = client.get(LME_OFFICIAL_URL, accept="text/html")
    official_block = _challenge_reason(official)

    if official_block is None and official.ok:
        raise PollerError(
            f"LME official returned HTTP {official.status}, but no verified official parser exists; "
            "refusing to guess a format. No observations written."
        )
    if official_block is None:
        check_response(official, source="LME official")

    assert official_block is not None
    if not fallback:
        return PollerResult(
            name=name,
            status="blocked",
            detail=(
                f"official LME blocked: {official_block}; Westmetall fallback is disabled "
                f"(probationary, set {LME_FALLBACK_ENV}=1 to opt in). No observations written."
            ),
            error=official_block,
            fetched_at=official.fetched_at,
        )

    mirror: HttpResponse = client.get(WESTMETALL_URL, accept="text/html")
    mirror_block = _challenge_reason(mirror)
    if mirror_block is not None:
        return PollerResult(
            name=name,
            status="blocked",
            detail=(
                f"official LME blocked: {official_block}; Westmetall fallback also blocked: "
                f"{mirror_block}. No observations written."
            ),
            error=f"official: {official_block}; westmetall: {mirror_block}",
            fetched_at=mirror.fetched_at,
        )
    check_response(mirror, source="Westmetall")

    table = parse_westmetall(mirror.body, fetched_at=mirror.fetched_at)
    observations = _observations_from_table(table, published_utc=mirror.fetched_at, source=WESTMETALL_SOURCE)
    report = write_observations(conn, observations, now=instant, dry_run=dry_run)

    if dry_run:
        detail = (
            f"official LME blocked ({official_block}); dry-run Westmetall fallback dated "
            f"{table.as_of.isoformat()}, {report.candidates} observation(s) would be written"
        )
    elif report.written:
        detail = (
            f"official LME blocked ({official_block}); wrote {report.written} observation(s) from "
            f"Westmetall dated {table.as_of.isoformat()} (probationary source)"
        )
    else:
        detail = (
            f"official LME blocked ({official_block}); Westmetall date {table.as_of.isoformat()} "
            "already stored"
        )

    return PollerResult(
        name=name,
        status="ok",
        observations_written=report.written,
        events_written=0,
        detail=detail,
        fetched_at=mirror.fetched_at,
    )


__all__ = [
    "LME_FALLBACK_ENV",
    "LME_OFFICIAL_SOURCE",
    "LME_OFFICIAL_URL",
    "LME_SERIES",
    "LmeStockRow",
    "WESTMETALL_SOURCE",
    "WESTMETALL_URL",
    "WestmetallTable",
    "parse_westmetall",
    "run_lme",
]
