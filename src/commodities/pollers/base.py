"""Shared contracts for the structured-data pollers.

Everything in this module is source-agnostic:

* :class:`PollerResult` is the one return shape every source produces.
* :class:`SchemaChanged` is raised when a payload no longer looks like the
  documented shape.  A parser must raise it rather than invent a zero.
* :func:`write_observations` / :func:`write_events` implement append-only,
  idempotent writes against the foundation schema.  A revision is a new row.
* :func:`classify_block` names a publisher block so CME and LME can report
  ``status=blocked`` instead of quietly writing nothing.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Literal, Mapping

from ..db import insert_event, insert_observation
from ..models import Event, Observation
from ..timeutil import ensure_utc, resolve_now, to_utc_iso

PollerStatus = Literal["ok", "skipped", "blocked", "failed"]


class PollerError(RuntimeError):
    """Base class for a poller that could not complete."""


class PollerParseError(PollerError):
    """The payload could not be parsed."""


class SchemaChanged(PollerParseError):
    """The payload no longer matches the documented contract.

    Raised for a missing field, a changed unit, a non-numeric value where a
    number is required, or an empty body where rows are required.  Never
    convert this into ``0`` or a partial write.
    """


class PollerSkipped(PollerError):
    """The poller deliberately did nothing (disabled, missing key, not due)."""


class MissingCredential(PollerSkipped):
    """A required API key environment variable is not set."""


class PollerBlocked(PollerError):
    """The publisher blocked automated access.

    ``reason`` is safe to show in a heartbeat.  ``evidence`` is a short,
    non-secret excerpt used for diagnosis (for example the CME block notice).
    """

    def __init__(self, reason: str, *, http_status: int | None = None, evidence: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.http_status = http_status
        self.evidence = evidence


@dataclass(frozen=True, slots=True)
class PollerResult:
    """Outcome of one poller run.

    ``observations_written`` and ``events_written`` count only rows actually
    inserted.  In a dry run both stay zero; ``detail`` says how many would have
    been written.
    """

    name: str
    status: PollerStatus
    observations_written: int = 0
    events_written: int = 0
    detail: str = ""
    error: str = ""
    fetched_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.status not in ("ok", "skipped", "blocked", "failed"):
            raise ValueError(f"invalid poller status {self.status!r}")
        if self.fetched_at is not None:
            object.__setattr__(self, "fetched_at", ensure_utc(self.fetched_at, field="PollerResult.fetched_at"))

    @property
    def ok(self) -> bool:
        return self.status in ("ok", "skipped")

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "observations_written": self.observations_written,
            "events_written": self.events_written,
            "detail": self.detail,
            "error": self.error,
            "fetched_at": to_utc_iso(self.fetched_at) if self.fetched_at else None,
        }


@dataclass(frozen=True, slots=True)
class WriteReport:
    written: int = 0
    candidates: int = 0

    @property
    def duplicates(self) -> int:
        return max(0, self.candidates - self.written)


# ---------------------------------------------------------------------------
# Small parsing helpers
# ---------------------------------------------------------------------------


def decode_text(payload: bytes | str, *, source: str) -> str:
    if isinstance(payload, str):
        return payload
    if not isinstance(payload, (bytes, bytearray)):
        raise SchemaChanged(f"{source}: expected bytes or text, got {type(payload).__name__}")
    if not payload:
        raise SchemaChanged(f"{source}: empty response body")
    try:
        return bytes(payload).decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SchemaChanged(f"{source}: body is not valid UTF-8: {exc}") from exc


def decode_json(payload: bytes | str, *, source: str) -> Any:
    text = decode_text(payload, source=source)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        snippet = text.strip().replace("\n", " ")[:160]
        raise SchemaChanged(
            f"{source}: expected JSON, got {snippet!r} ({exc.msg} at line {exc.lineno} column {exc.colno})"
        ) from exc


def as_number(value: Any, *, field_name: str, source: str) -> float:
    """Convert a payload number to float; reject null, blanks and booleans.

    A missing value is never zero.  Callers that legitimately allow a null
    (EIA's holiday-shortened weeks) handle it before calling this function.
    """

    if value is None:
        raise SchemaChanged(f"{source}: {field_name} is null")
    if isinstance(value, bool):
        raise SchemaChanged(f"{source}: {field_name} is a boolean, expected a number")
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        raw = value.strip().replace(",", "")
        if not raw:
            raise SchemaChanged(f"{source}: {field_name} is blank")
        try:
            number = float(raw)
        except ValueError as exc:
            raise SchemaChanged(f"{source}: {field_name}={value!r} is not numeric") from exc
    else:
        raise SchemaChanged(f"{source}: {field_name} has type {type(value).__name__}, expected a number")
    if not math.isfinite(number):
        raise SchemaChanged(f"{source}: {field_name} is not finite")
    return number


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def repo_root() -> Path:
    # .../src/commodities/pollers/base.py -> .../src/commodities/pollers -> src -> repo
    return Path(__file__).resolve().parents[3]


def fixture_path(relative: str) -> Path:
    return repo_root() / "fixtures" / "pollers" / relative


def load_fixture(fixture: bytes | bytearray | str | Path) -> bytes:
    if isinstance(fixture, (bytes, bytearray)):
        return bytes(fixture)
    path = Path(fixture).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"fixture not found: {path}")
    return path.read_bytes()


def resolve_api_key(
    explicit: str | None,
    *,
    env: Mapping[str, str] | None = None,
    api_key_env: str,
) -> str:
    if explicit is not None and explicit.strip():
        return explicit.strip()
    source = os.environ if env is None else env
    return (source.get(api_key_env) or "").strip()


def require_api_key(
    explicit: str | None,
    *,
    env: Mapping[str, str] | None = None,
    api_key_env: str,
    source: str,
) -> str:
    key = resolve_api_key(explicit, env=env, api_key_env=api_key_env)
    if not key:
        raise MissingCredential(
            f"{source}: {api_key_env} is not set. Put the free key in the environment "
            f"(for example .env) or use --fixture for an offline check."
        )
    return key


def default_now(now: str | datetime | None, *, field: str = "poller --now") -> datetime:
    return resolve_now(now, field=field)


# ---------------------------------------------------------------------------
# Block classification
# ---------------------------------------------------------------------------

_CLOUDFLARE_MARKERS = ("just a moment", "cf-chl", "cloudflare", "__cf_bm")
_CME_MARKERS = (
    "suspected web scraping",
    "scraping mechanisms",
    "cmegroup.com page",
    "cmegroup.com data terms",
)


def classify_block(status: int | None, body: bytes | str) -> str | None:
    """Return a human block reason for a 401/403/451 response, else ``None``.

    Only markers with a specific meaning are named.  A bare 403 still counts
    as a publisher block, because retrying it is pointless and pretending it
    is a generic failure hides the reason from the heartbeat.
    """

    if status not in (401, 403, 451):
        return None
    if isinstance(body, (bytes, bytearray)):
        text = bytes(body).decode("utf-8", errors="replace").lower()
    else:
        text = str(body).lower()
    if any(marker in text for marker in _CLOUDFLARE_MARKERS):
        return f"Cloudflare bot challenge (HTTP {status})"
    if any(marker in text for marker in _CME_MARKERS):
        return f"CME anti-scraping publisher block (HTTP {status})"
    return f"publisher block (HTTP {status})"


def check_response(
    response: Any,
    *,
    source: str,
    body_limit: int = 240,
    detect_block: bool = True,
) -> None:
    """Raise the right poller error for a non-2xx response.

    ``detect_block=False`` is for sources where a 401/403 is a configuration
    or request failure rather than a publisher anti-automation block.  A bare
    403 still fails loudly; it just is not labelled ``blocked``.
    """

    if detect_block:
        reason = classify_block(response.status, response.body)
        if reason is not None:
            evidence = response.text.strip().replace("\n", " ")[:body_limit]
            raise PollerBlocked(f"{source}: {reason}", http_status=response.status, evidence=evidence)
    if not response.ok:
        body = response.text.strip().replace("\n", " ")[:body_limit]
        raise PollerError(f"{source}: HTTP {response.status} {body}".strip())


# ---------------------------------------------------------------------------
# Idempotent writes
# ---------------------------------------------------------------------------


def _observation_exists(connection: sqlite3.Connection, observation: Observation) -> bool:
    row = connection.execute(
        """
        SELECT 1 FROM observations
        WHERE series = ? AND as_of_utc = ? AND source = ? AND ABS(value - ?) < 1e-9
        LIMIT 1
        """,
        (
            observation.series,
            to_utc_iso(observation.as_of_utc),
            observation.source,
            observation.value,
        ),
    ).fetchone()
    return row is not None


def _event_exists(connection: sqlite3.Connection, event: Event) -> bool:
    row = connection.execute(
        "SELECT 1 FROM events WHERE name = ? AND scheduled_utc = ? LIMIT 1",
        (event.name, to_utc_iso(event.scheduled_utc)),
    ).fetchone()
    return row is not None


def write_observations(
    connection: sqlite3.Connection,
    observations: list[Observation] | tuple[Observation, ...],
    *,
    now: datetime,
    dry_run: bool = False,
) -> WriteReport:
    """Append observations, skipping a row only when *value* already exists.

    The identity is ``(series, as_of_utc, source, value)``.  A different value
    for the same period is a revision and becomes a new row, exactly as the
    spec requires.
    """

    written = 0
    candidates = 0
    for observation in observations:
        if _observation_exists(connection, observation):
            continue
        candidates += 1
        if not dry_run:
            insert_observation(connection, observation, now=now)
            written += 1
    return WriteReport(written=written, candidates=candidates)


def write_events(
    connection: sqlite3.Connection,
    events: list[Event] | tuple[Event, ...],
    *,
    now: datetime,
    dry_run: bool = False,
) -> WriteReport:
    """Append events, deduped on ``(name, scheduled_utc)``."""

    written = 0
    candidates = 0
    for event in events:
        if _event_exists(connection, event):
            continue
        candidates += 1
        if not dry_run:
            insert_event(connection, event, now=now)
            written += 1
    return WriteReport(written=written, candidates=candidates)


def observation_count(connection: sqlite3.Connection, *, source: str | None = None) -> int:
    if source:
        row = connection.execute("SELECT COUNT(*) AS n FROM observations WHERE source = ?", (source,)).fetchone()
    else:
        row = connection.execute("SELECT COUNT(*) AS n FROM observations").fetchone()
    return int(row["n"])


def event_count(connection: sqlite3.Connection, *, kind: str | None = None) -> int:
    if kind:
        row = connection.execute("SELECT COUNT(*) AS n FROM events WHERE kind = ?", (kind,)).fetchone()
    else:
        row = connection.execute("SELECT COUNT(*) AS n FROM events").fetchone()
    return int(row["n"])


Runner = Callable[..., PollerResult]


__all__ = [
    "MissingCredential",
    "PollerBlocked",
    "PollerError",
    "PollerParseError",
    "PollerResult",
    "PollerSkipped",
    "PollerStatus",
    "Runner",
    "SchemaChanged",
    "WriteReport",
    "as_number",
    "check_response",
    "classify_block",
    "decode_json",
    "decode_text",
    "default_now",
    "event_count",
    "fixture_path",
    "load_fixture",
    "observation_count",
    "repo_root",
    "require_api_key",
    "resolve_api_key",
    "write_events",
    "write_observations",
]
