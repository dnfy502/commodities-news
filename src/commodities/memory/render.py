"""Deterministic Markdown snapshot of the durable memory.

The file is an operator convenience, not an input to any prompt: the analyst
reads ``ContextPack.background`` from SQLite.  Rendering therefore favours a
stable, human-readable layout that is byte-identical for an unchanged store.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from ..timeutil import parse_utc, resolve_now, to_utc_iso
from .store import FACT_HORIZONS, FACT_SCOPES

_HORIZON_ORDER = {name: index for index, name in enumerate(FACT_HORIZONS)}


def _parse_optional(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        return parse_utc(str(value), field="memory markdown date")
    except ValueError:
        return None


def _one_line(value: Any) -> str:
    return " ".join(str(value or "").split())


def _sort_key(row: Mapping[str, Any]) -> tuple[int, int]:
    return (
        _HORIZON_ORDER.get(str(row.get("horizon") or ""), len(FACT_HORIZONS)),
        int(row.get("id") or 0),
    )


def _fact_lines(row: Mapping[str, Any]) -> list[str]:
    status = str(row.get("status") or "")
    marker = " [STALE]" if status == "stale" else ""
    horizon = str(row.get("horizon") or "")
    sentiment = str(row.get("sentiment") or "")
    fact_id = int(row.get("id") or 0)
    first = _parse_optional(row.get("first_seen_utc"))
    confirmed = _parse_optional(row.get("last_confirmed_utc"))
    expires = _parse_optional(row.get("expires_at_utc"))

    dates = [
        f"first seen {to_utc_iso(first)}" if first is not None else "first seen unknown",
        f"confirmed {to_utc_iso(confirmed)}" if confirmed is not None else "confirmed unknown",
        f"expires {to_utc_iso(expires)}" if expires is not None else "no expiry",
    ]
    return [
        f"- [M{fact_id}] · {horizon} · {sentiment} · {status}{marker}",
        "  " + _one_line(row.get("summary")),
        "  " + " · ".join(dates),
    ]


def render_memory_markdown(
    conn: sqlite3.Connection,
    now_utc: datetime | str,
    output_path: str | Path,
) -> Path:
    """Write the active/stale memory snapshot and return its path.

    The write is atomic (temp file in the target directory + ``os.replace``)
    and the content is deterministic: only the database rows, the scope order
    and the supplied ``now_utc`` influence it.
    """

    now = resolve_now(now_utc, field="memory markdown now")
    rows = conn.execute(
        """
        SELECT id, scope, horizon, sentiment, summary, status,
               first_seen_utc, last_confirmed_utc, expires_at_utc
        FROM memory_facts
        WHERE status IN ('active', 'stale')
        ORDER BY scope ASC, id ASC
        """
    ).fetchall()
    facts: list[dict[str, Any]] = [{key: row[key] for key in row.keys()} for row in rows]

    active = sum(1 for fact in facts if str(fact.get("status")) == "active")
    stale = sum(1 for fact in facts if str(fact.get("status")) == "stale")

    lines: list[str] = [
        "# Market memory",
        "",
        f"as_of: {to_utc_iso(now)}",
        f"active: {active} · stale: {stale} · total: {len(facts)}",
        "",
    ]

    for scope in FACT_SCOPES:
        scoped = sorted(
            (fact for fact in facts if str(fact.get("scope")) == scope),
            key=_sort_key,
        )
        lines.append(f"## {scope}")
        lines.append("")
        if not scoped:
            lines.append("_No active facts._")
            lines.append("")
            continue
        for fact in scoped:
            lines.extend(_fact_lines(fact))
        lines.append("")

    target = Path(output_path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = "\n".join(lines).rstrip("\n") + "\n"

    handle = tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
        delete=False,
    )
    temp_path = Path(handle.name)
    try:
        with handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, target)
    except Exception:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


__all__ = ["render_memory_markdown"]
