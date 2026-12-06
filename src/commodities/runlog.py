"""One ``run_log`` row per job run.

Usage::

    with run_log(conn, "cycle", now=instant) as entry:
        entry.add("steps", 6)
        ...

The row is inserted at entry (``ok=0``, no finish time) and updated at exit.
That way a crashed process leaves evidence of an unfinished run instead of
silently losing it.  ``run_log`` is operational state, not a raw fact table, so
the update is intentional.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterator, Mapping

from .logging_setup import get_logger
from .timeutil import resolve_now, to_utc_iso, utc_now

_MAX_ERROR_CHARS = 2000


@dataclass
class RunLogEntry:
    id: int
    component: str
    started_utc: datetime
    finished_utc: datetime | None = None
    ok: bool = False
    detail: dict[str, Any] = field(default_factory=dict)
    explicit_failure: bool = False

    def add(self, key: str, value: Any) -> None:
        self.detail[key] = value

    def update(self, values: Mapping[str, Any]) -> None:
        self.detail.update(values)

    def mark_failed(self, reason: str) -> None:
        """Mark the run failed without raising; ``run_log`` writes ``ok=0``."""

        self.explicit_failure = True
        self.ok = False
        self.detail["failure_reason"] = reason

    def fail(self, exc: BaseException) -> None:
        self.explicit_failure = True
        self.ok = False
        self.detail["error"] = {
            "type": type(exc).__name__,
            "message": str(exc)[:_MAX_ERROR_CHARS],
        }

    @property
    def duration_seconds(self) -> float:
        if self.finished_utc is None:
            return 0.0
        return max(0.0, (self.finished_utc - self.started_utc).total_seconds())

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "component": self.component,
            "started_utc": to_utc_iso(self.started_utc),
            "finished_utc": to_utc_iso(self.finished_utc) if self.finished_utc else None,
            "ok": self.ok,
            "detail": self.detail,
        }


def _encode_detail(detail: Mapping[str, Any]) -> str:
    try:
        return json.dumps(detail, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return json.dumps({"unserialisable_detail": repr(detail)}, ensure_ascii=False)


@contextmanager
def run_log(
    connection: sqlite3.Connection,
    component: str,
    *,
    now: str | datetime | None = None,
    detail: Mapping[str, Any] | None = None,
    logger_name: str = "runlog",
) -> Iterator[RunLogEntry]:
    """Write exactly one ``run_log`` row for the enclosed job run.

    ``--now`` style overrides pin both the start and finish timestamps to the
    supplied instant, making dry runs reproducible.  Exceptions are recorded
    and re-raised; the caller decides the process exit code.
    """

    if not component or not component.strip():
        raise ValueError("run_log component must not be empty")

    logger = get_logger(logger_name)
    pinned = resolve_now(now) if now is not None else None

    def clock() -> datetime:
        return pinned if pinned is not None else utc_now()

    started = clock()
    entry = RunLogEntry(id=0, component=component, started_utc=started, detail=dict(detail or {}))
    cursor = connection.execute(
        """
        INSERT INTO run_log (component, started_utc, finished_utc, ok, detail, created_at)
        VALUES (?, ?, NULL, 0, ?, ?)
        """,
        (component, to_utc_iso(started), _encode_detail(entry.detail), to_utc_iso(started)),
    )
    connection.commit()
    entry.id = int(cursor.lastrowid)
    logger.debug("run start id=%s component=%s", entry.id, component)

    try:
        yield entry
    except BaseException as exc:
        try:
            connection.rollback()
        except sqlite3.Error:
            pass
        entry.fail(exc)
        entry.finished_utc = clock()
        try:
            connection.execute(
                "UPDATE run_log SET finished_utc = ?, ok = ?, detail = ? WHERE id = ?",
                (
                    to_utc_iso(entry.finished_utc),
                    0,
                    _encode_detail(entry.detail),
                    entry.id,
                ),
            )
            connection.commit()
        except sqlite3.Error:
            logger.exception("could not finalise failed run id=%s", entry.id)
        logger.error(
            "run failed id=%s component=%s error=%s: %s",
            entry.id,
            component,
            type(exc).__name__,
            str(exc)[:300],
        )
        raise

    entry.finished_utc = clock()
    entry.ok = not entry.explicit_failure
    entry.detail["duration_seconds"] = round(entry.duration_seconds, 3)
    connection.execute(
        "UPDATE run_log SET finished_utc = ?, ok = ?, detail = ? WHERE id = ?",
        (
            to_utc_iso(entry.finished_utc),
            1 if entry.ok else 0,
            _encode_detail(entry.detail),
            entry.id,
        ),
    )
    connection.commit()
    logger.debug("run ok id=%s component=%s", entry.id, component)


def recent_runs(
    connection: sqlite3.Connection, *, component: str | None = None, limit: int = 20
) -> list[sqlite3.Row]:
    """Return the most recent run rows, newest first."""

    if limit < 1:
        raise ValueError("limit must be >= 1")
    if component:
        return list(
            connection.execute(
                "SELECT * FROM run_log WHERE component = ? ORDER BY id DESC LIMIT ?",
                (component, limit),
            )
        )
    return list(connection.execute("SELECT * FROM run_log ORDER BY id DESC LIMIT ?", (limit,)))


__all__ = ["RunLogEntry", "recent_runs", "run_log"]
