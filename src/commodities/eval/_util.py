"""Shared, read-only helpers for the evaluation harness.

Nothing in this module writes to SQLite.  Queries go through :func:`fetch_all`
and :func:`fetch_one`, which force ``sqlite3.Row`` on the cursor so the harness
also works when a caller supplies a plain connection without a row factory.
"""

from __future__ import annotations

import json
import math
import sqlite3
import statistics
import textwrap
from dataclasses import asdict, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ..timeutil import ensure_utc, parse_utc, to_utc_iso

#: Markdown output never exceeds this many characters on one line.
MAX_MARKDOWN_WIDTH = 100


class EvalError(RuntimeError):
    """The evaluation cannot be built from the supplied database."""


def table_names(conn: sqlite3.Connection) -> set[str]:
    """Names of user tables in the database (read-only)."""

    try:
        rows = fetch_all(conn, "SELECT name FROM sqlite_master WHERE type = 'table'")
    except sqlite3.Error:
        return set()
    return {str(row["name"]) for row in rows}


def column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    """Column names for ``table``; empty when the table does not exist."""

    if not table.replace("_", "").isalnum():
        return set()
    if table not in table_names(conn):
        return set()
    rows = fetch_all(conn, f'PRAGMA table_info("{table}")')
    return {str(row["name"]).casefold() for row in rows}


def has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return column.casefold() in column_names(conn, table)


def fetch_all(
    conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()
) -> list[sqlite3.Row]:
    cursor = conn.execute(sql, tuple(params))
    cursor.row_factory = sqlite3.Row
    return list(cursor.fetchall())


def fetch_one(
    conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()
) -> sqlite3.Row | None:
    cursor = conn.execute(sql, tuple(params))
    cursor.row_factory = sqlite3.Row
    return cursor.fetchone()


def safe_json(value: Any) -> Any:
    """Parse a JSON value that may already be a Python object.

    Returns ``None`` for malformed input instead of raising: a bad historical
    row must not break an evaluation report.
    """

    if value is None:
        return None
    if isinstance(value, (dict, list, int, float, bool)):
        return value
    try:
        return json.loads(str(value))
    except (TypeError, ValueError):
        return None


def as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return []


def to_iso(value: datetime | None) -> str | None:
    return to_utc_iso(value) if value is not None else None


def from_iso(value: Any) -> datetime | None:
    """Parse a stored timestamp; ``None`` when empty or malformed."""

    if value is None or value == "":
        return None
    try:
        return parse_utc(value)
    except (TypeError, ValueError):
        return None


def context_trigger(value: Any) -> tuple[str | None, datetime | None, datetime | None]:
    """Extract ``(instrument, window_start, window_end)`` from a context pack.

    Only the shape documented by :mod:`commodities.models` is accepted.  A
    missing or malformed trigger yields ``(None, None, None)``.
    """

    context = safe_json(value)
    if not isinstance(context, Mapping):
        return None, None, None
    trigger = context.get("trigger")
    if not isinstance(trigger, Mapping):
        return None, None, None
    instrument = trigger.get("instrument")
    instrument = str(instrument).strip().casefold() if instrument else None
    window = trigger.get("window_utc")
    if not isinstance(window, (list, tuple)) or len(window) != 2:
        return instrument, None, None
    start = from_iso(window[0])
    end = from_iso(window[1])
    return instrument, start, end


def resolve_window(
    instrument: Any,
    start: Any,
    end: Any,
    context_json: Any,
) -> tuple[str | None, datetime | None, datetime | None]:
    """Prefer the trigger row, fall back to the stored context pack."""

    parsed_start = from_iso(start) if start is not None else None
    parsed_end = from_iso(end) if end is not None else None
    name = str(instrument).strip().casefold() if instrument else None
    if name and parsed_start is not None and parsed_end is not None:
        return name, parsed_start, parsed_end
    return context_trigger(context_json)


def ratio(numerator: float, denominator: float) -> float | None:
    if denominator <= 0:
        return None
    return numerator / denominator


def percentage(numerator: float, denominator: float) -> float | None:
    value = ratio(numerator, denominator)
    return None if value is None else value * 100.0


def percentile(values: Iterable[float], fraction: float) -> float | None:
    """Nearest-rank percentile (no interpolation).

    For ``n`` values, rank ``ceil(fraction * n)`` (1-based) is returned.  This
    is the convention used for the p90 lateness figure.
    """

    ordered = sorted(float(value) for value in values)
    if not ordered:
        return None
    if fraction <= 0:
        return ordered[0]
    if fraction >= 1:
        return ordered[-1]
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[min(rank - 1, len(ordered) - 1)]


def median(values: Iterable[float]) -> float | None:
    ordered = [float(value) for value in values]
    if not ordered:
        return None
    return float(statistics.median(ordered))


def round_opt(value: float | None, digits: int = 6) -> float | None:
    if value is None:
        return None
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    return float(round(float(value), digits))


def truthy(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().casefold() in {"1", "true", "yes", "y", "on"}


def jsonable(value: Any) -> Any:
    """Recursively convert report objects into deterministic JSON values."""

    if is_dataclass(value) and not isinstance(value, type):
        return jsonable(asdict(value))
    if isinstance(value, Mapping):
        return {
            str(key): jsonable(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    if isinstance(value, set):
        return [jsonable(item) for item in sorted(value, key=str)]
    if isinstance(value, datetime):
        return to_utc_iso(ensure_utc(value))
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return float(round(value, 6))
    return value


def format_seconds(value: float | None) -> str:
    """Compact latency label used in Markdown tables."""

    if value is None:
        return "n/a"
    if abs(value) < 120:
        return f"{value:.1f}s"
    if abs(value) < 7200:
        return f"{value / 60.0:.1f}m"
    return f"{value / 3600.0:.1f}h"


def _sanitise_cell(value: Any) -> str:
    if value is None:
        return "-"
    text = str(value).replace("\r", " ").replace("\n", " ")
    return text.replace("|", "\\|")


def _clip(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width <= 3:
        return text[:width]
    return text[: width - 3] + "..."


def render_markdown_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    max_width: int = MAX_MARKDOWN_WIDTH,
) -> list[str]:
    """Render a pipe table whose lines never exceed ``max_width`` characters.

    Wide tables are shrunk column by column, largest first, so a long evidence
    id or feed name cannot blow the 100-column limit.  All tables are plain
    ASCII apart from the data itself.
    """

    head = [_sanitise_cell(header) for header in headers]
    body = [[_sanitise_cell(cell) for cell in row] for row in rows]
    columns = len(head)
    if columns == 0:
        return []
    for row in body:
        if len(row) != columns:
            raise ValueError("markdown table rows must match the header width")

    widths = [
        max(len(head[index]), *(len(row[index]) for row in body))
        if body
        else len(head[index])
        for index in range(columns)
    ]
    overhead = 3 * columns + 1  # "| " + " | " between cells + " |"
    while sum(widths) + overhead > max_width:
        index = max(range(columns), key=lambda item: widths[item])
        if widths[index] <= 3:
            break
        widths[index] -= 1

    def line(cells: Sequence[str]) -> str:
        return "| " + " | ".join(
            _clip(cell, widths[index]) for index, cell in enumerate(cells)
        ) + " |"

    separator = "| " + " | ".join("-" * widths[index] for index in range(columns)) + " |"
    output = [line(head), separator]
    output.extend(line(row) for row in body)
    return output


def wrap_lines(text: str, *, width: int = MAX_MARKDOWN_WIDTH) -> list[str]:
    """Wrap prose so every returned line is at most ``width`` characters."""

    if not text:
        return [""]
    return textwrap.wrap(
        str(text),
        width=width,
        break_long_words=True,
        break_on_hyphens=False,
    ) or [""]


__all__ = [
    "EvalError",
    "MAX_MARKDOWN_WIDTH",
    "as_list",
    "column_names",
    "context_trigger",
    "fetch_all",
    "fetch_one",
    "format_seconds",
    "from_iso",
    "has_column",
    "jsonable",
    "median",
    "percentage",
    "percentile",
    "ratio",
    "render_markdown_table",
    "resolve_window",
    "round_opt",
    "safe_json",
    "table_names",
    "to_iso",
    "truthy",
    "wrap_lines",
]
