"""SQLite connection, schema lifecycle and append-only row helpers.

All timestamps pass through :mod:`commodities.timeutil` and are stored as UTC
ISO 8601 with a ``Z`` suffix.  The database is the only shared state between
components; every helper here commits its own transaction so a failed cycle
cannot leave a half-written fact row silently open.

Raw fact tables (``items``, ``price_ticks``, ``observations``, ``analyses``)
reject UPDATEs at the schema level.  Configuration mirrors (``feeds``), event
status, email delivery state and ``run_log`` are operational state and may be
updated.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from .models import (
    Bar,
    EmailMessage,
    Event,
    FeedItem,
    Observation,
    Tick,
    Trigger,
    hash_link,
    normalise_title,
)
from .timeutil import parse_utc, resolve_now, to_utc_iso

SCHEMA_VERSION = 5
SCHEMA_PATH = Path(__file__).with_name("schema.sql")

#: Columns added by the v1 -> v2 migration.  ``ALTER TABLE ... ADD COLUMN``
#: cannot add a non-constant default, so every one of these is a constant.
_ANALYSES_V2_COLUMNS: tuple[tuple[str, str], ...] = (
    ("session_id", "TEXT NOT NULL DEFAULT ''"),
    ("cost_usd", "REAL NOT NULL DEFAULT 0"),
    ("allowance_usd", "REAL NOT NULL DEFAULT 0"),
    ("billing_source", "TEXT NOT NULL DEFAULT ''"),
    ("transport", "TEXT NOT NULL DEFAULT ''"),
    ("request_id", "TEXT"),
    ("latency_ms", "INTEGER NOT NULL DEFAULT 0"),
    ("fallback", "INTEGER NOT NULL DEFAULT 0"),
)

#: Columns added by the v2 -> v3 migration.
_ANALYSES_V3_COLUMNS: tuple[tuple[str, str], ...] = (
    ("requests_json", "TEXT"),
)

_TRIGGERS_V3_COLUMNS: tuple[tuple[str, str], ...] = (
    ("event_id", "INTEGER REFERENCES events(id) ON DELETE RESTRICT"),
)

#: Columns added by the v3 -> v4 migration.  HTML is a nullable presentation
#: copy; ``body`` stays the complete plain-text fallback and audit record.
_EMAILS_V4_COLUMNS: tuple[tuple[str, str], ...] = (
    ("html_body", "TEXT"),
)

#: Tables/indexes added by the v4 -> v5 migration.  ``CREATE ... IF NOT
#: EXISTS`` makes the migration idempotent; the matching definitions live in
#: ``schema.sql`` so a fresh database and a migrated one are identical.
_V5_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS memory_facts (
        id                 INTEGER PRIMARY KEY AUTOINCREMENT,
        scope              TEXT NOT NULL,
        horizon            TEXT NOT NULL CHECK (horizon IN ('structural', 'episodic', 'transient')),
        summary            TEXT NOT NULL,
        sentiment          TEXT NOT NULL CHECK (sentiment IN ('bullish', 'bearish', 'neutral', 'mixed')),
        source_item_id     INTEGER REFERENCES items(id),
        first_seen_utc     TEXT NOT NULL,
        last_confirmed_utc TEXT NOT NULL,
        expires_at_utc     TEXT,
        status             TEXT NOT NULL CHECK (status IN ('active', 'stale', 'superseded', 'expired')),
        superseded_by      INTEGER REFERENCES memory_facts(id),
        updated_utc        TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_memory_facts_scope_status
    ON memory_facts (scope, status, last_confirmed_utc)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_memory_facts_status_expiry
    ON memory_facts (status, expires_at_utc)
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_meta (
        key         TEXT PRIMARY KEY,
        value       TEXT NOT NULL,
        updated_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_traces (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_utc           TEXT NOT NULL,
        cycle_run_id     INTEGER,
        agent_role       TEXT NOT NULL CHECK (agent_role IN ('memory_updater', 'analyst', 'verifier')),
        trigger_id       INTEGER,
        instrument       TEXT,
        model            TEXT NOT NULL,
        attempt          INTEGER NOT NULL DEFAULT 1,
        prompt_json      TEXT NOT NULL,
        response_text    TEXT,
        parsed_json      TEXT,
        verdict_or_ops   TEXT,
        input_tokens     INTEGER NOT NULL DEFAULT 0,
        output_tokens    INTEGER NOT NULL DEFAULT 0,
        reasoning_tokens INTEGER NOT NULL DEFAULT 0,
        cost_usd         REAL NOT NULL DEFAULT 0.0,
        latency_ms       INTEGER NOT NULL DEFAULT 0,
        ok               INTEGER NOT NULL CHECK (ok IN (0, 1)),
        error            TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_agent_traces_role_ts
    ON agent_traces (agent_role, ts_utc)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_agent_traces_trigger
    ON agent_traces (trigger_id)
    """,
)
DEFAULT_DB_PATH = Path("var/commodities.db")


class SchemaError(RuntimeError):
    """The database is missing, older than this code, or newer than it."""


def connect(db_path: str | Path, *, create: bool = True) -> sqlite3.Connection:
    """Open a SQLite connection with foreign keys, WAL and sane timeouts.

    ``create=True`` creates parent directories (not the schema).  ``create=False``
    raises ``FileNotFoundError`` when the database file is absent.  Call
    :func:`init_db` to create or migrate the schema.
    """

    if str(db_path) == ":memory:":
        database = ":memory:"
    else:
        path = Path(db_path).expanduser()
        if create:
            path.parent.mkdir(parents=True, exist_ok=True)
        elif not path.exists():
            raise FileNotFoundError(f"database not found: {path}")
        database = str(path)

    connection = sqlite3.connect(database, timeout=30.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    if database != ":memory:":
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = NORMAL")
    return connection


def schema_version(connection: sqlite3.Connection) -> int | None:
    """Return the schema version, or ``None`` when the database is uninitialised."""

    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_meta'"
    ).fetchone()
    if not exists:
        return None
    row = connection.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
    if row is None:
        return None
    try:
        return int(row["value"])
    except (TypeError, ValueError) as exc:
        raise SchemaError(f"schema_meta.schema_version is not an integer: {row['value']!r}") from exc


def _set_meta(connection: sqlite3.Connection, key: str, value: str, now: datetime) -> None:
    connection.execute(
        """
        INSERT INTO schema_meta (key, value, created_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (key, value, to_utc_iso(now)),
    )


def get_meta(connection: sqlite3.Connection, key: str) -> str | None:
    """Read one operational ``schema_meta`` value, or ``None``."""

    row = connection.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row["value"])


def set_meta(
    connection: sqlite3.Connection,
    key: str,
    value: str,
    *,
    now: datetime | None = None,
) -> None:
    """Write one operational ``schema_meta`` value and commit.

    Poller last-attempt timestamps use this; they are operational state, not a
    fact row, so an overwrite is allowed.  They do not change the schema
    version and need no migration.
    """

    _set_meta(connection, key, str(value), resolve_now(now))
    connection.commit()


def apply_schema(connection: sqlite3.Connection, *, now: datetime | None = None) -> int:
    """Create schema objects if absent and stamp the current version."""

    stamp = resolve_now(now)
    script = SCHEMA_PATH.read_text(encoding="utf-8")
    connection.executescript(script)
    _set_meta(connection, "schema_version", str(SCHEMA_VERSION), stamp)
    _set_meta(connection, "application", "commodities-news", stamp)
    _set_meta(connection, "time_format", "utc-z", stamp)
    connection.execute(
        "INSERT OR IGNORE INTO schema_meta (key, value, created_at) VALUES (?, ?, ?)",
        ("schema_created_utc", to_utc_iso(stamp), to_utc_iso(stamp)),
    )
    connection.commit()
    return SCHEMA_VERSION


def _migrate_v1_to_v2(connection: sqlite3.Connection, *, now: datetime) -> int:
    """Add the v2 audit columns and index in one transaction.

    The migration is defensive about a database that was already partly
    altered: ``PRAGMA table_info`` decides each column and ``CREATE INDEX IF
    NOT EXISTS`` makes a second run a no-op.  SQLite DDL is transactional, so a
    failure leaves the v1 database untouched instead of half-migrated.
    """

    existing = {
        str(row["name"]).casefold()
        for row in connection.execute("PRAGMA table_info(analyses)").fetchall()
    }
    connection.execute("BEGIN IMMEDIATE")
    try:
        for name, declaration in _ANALYSES_V2_COLUMNS:
            if name.casefold() not in existing:
                connection.execute(f"ALTER TABLE analyses ADD COLUMN {name} {declaration}")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_triggers_instrument_created "
            "ON triggers (instrument, created_at)"
        )
        _set_meta(connection, "schema_version", "2", now)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return 2


def _migrate_v2_to_v3(connection: sqlite3.Connection, *, now: datetime) -> int:
    """Add event-scoped trigger dedupe and the request audit column.

    ``triggers.event_id`` links an event trigger to the one event it serves;
    the partial unique index makes a second trigger for the same
    ``(event, instrument)`` impossible even if two processes race.  A price
    trigger has ``event_id IS NULL`` and is unaffected.  ``analyses
    .requests_json`` stores the exact per-attempt request audit trail.
    """

    existing_triggers = {
        str(row["name"]).casefold()
        for row in connection.execute("PRAGMA table_info(triggers)").fetchall()
    }
    existing_analyses = {
        str(row["name"]).casefold()
        for row in connection.execute("PRAGMA table_info(analyses)").fetchall()
    }
    connection.execute("BEGIN IMMEDIATE")
    try:
        for name, declaration in _TRIGGERS_V3_COLUMNS:
            if name.casefold() not in existing_triggers:
                connection.execute(f"ALTER TABLE triggers ADD COLUMN {name} {declaration}")
        for name, declaration in _ANALYSES_V3_COLUMNS:
            if name.casefold() not in existing_analyses:
                connection.execute(f"ALTER TABLE analyses ADD COLUMN {name} {declaration}")
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_triggers_event_instrument "
            "ON triggers (event_id, instrument) WHERE event_id IS NOT NULL"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_triggers_event ON triggers (event_id)"
        )
        _set_meta(connection, "schema_version", "3", now)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return 3


def _migrate_v3_to_v4(connection: sqlite3.Connection, *, now: datetime) -> int:
    """Add ``emails.html_body`` for the multipart presentation copy.

    ``emails.body`` remains the complete plain-text fallback and audit record.
    The column is nullable so every pre-v4 row keeps reading normally.  The
    migration is defensive: a database that skipped the emails table entirely
    (the v1/v2 test fixtures) is completed by the idempotent schema script in
    :func:`migrate`, not by an ``ALTER TABLE`` on a missing table.
    """

    existing = {
        str(row["name"]).casefold()
        for row in connection.execute("PRAGMA table_info(emails)").fetchall()
    }
    connection.execute("BEGIN IMMEDIATE")
    try:
        if existing:
            for name, declaration in _EMAILS_V4_COLUMNS:
                if name.casefold() not in existing:
                    connection.execute(f"ALTER TABLE emails ADD COLUMN {name} {declaration}")
        _set_meta(connection, "schema_version", "4", now)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return 4


def _migrate_v4_to_v5(connection: sqlite3.Connection, *, now: datetime) -> int:
    """Add the agent-memory and trace tables introduced in v5.

    The migration only creates new objects.  Every existing table, row and
    append-only trigger is left untouched, so an older database (for example
    ``var/commodities.db``) keeps its full audit trail.  All statements use
    ``IF NOT EXISTS`` and run in one transaction, so a repeated or interrupted
    migration cannot duplicate an object.
    """

    connection.execute("BEGIN IMMEDIATE")
    try:
        for statement in _V5_SCHEMA_STATEMENTS:
            connection.execute(statement)
        _set_meta(connection, "schema_version", "5", now)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return 5


def migrate(connection: sqlite3.Connection, *, now: datetime | None = None) -> int:
    """Bring an existing database to the current schema version.

    v1 is the foundation schema; v2 adds the LLM audit/accounting columns on
    ``analyses`` and the ``triggers(instrument, created_at)`` index; v3 adds
    ``triggers.event_id`` (with a partial unique index for event dedupe) and
    ``analyses.requests_json``; v4 adds the nullable ``emails.html_body``
    presentation copy while keeping ``emails.body`` as the plain-text fallback;
    v5 adds the agent memory (``memory_facts``, ``memory_meta``) and
    ``agent_traces`` tables.  Existing databases upgrade in place.  A database
    from the future is refused rather than silently downgraded.
    """

    version = schema_version(connection)
    if version is None:
        return apply_schema(connection, now=now)
    if version > SCHEMA_VERSION:
        raise SchemaError(
            f"database schema v{version} is newer than this code (v{SCHEMA_VERSION}); "
            "upgrade the tool or use a different database"
        )
    stamp = resolve_now(now)
    while version < SCHEMA_VERSION:
        if version == 1:
            version = _migrate_v1_to_v2(connection, now=stamp)
            continue
        if version == 2:
            version = _migrate_v2_to_v3(connection, now=stamp)
            continue
        if version == 3:
            version = _migrate_v3_to_v4(connection, now=stamp)
            continue
        if version == 4:
            version = _migrate_v4_to_v5(connection, now=stamp)
            continue
        # A gap means this code has no migration path; creating a fresh schema
        # over data is unsafe, so fail loudly.
        raise SchemaError(
            f"database schema v{version} has no migration path to v{SCHEMA_VERSION}; "
            "back up the database and create a new one"
        )
    # Idempotent guards (e.g. the DELETE-blocking triggers) may be newer than
    # the version stamp.  CREATE ... IF NOT EXISTS makes this a no-op on a
    # current database and adds missing objects on one created by older code.
    connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    return version


def init_db(db_path: str | Path, *, now: datetime | None = None) -> sqlite3.Connection:
    """Open (creating if needed), migrate and return a ready connection."""

    connection = connect(db_path, create=True)
    try:
        migrate(connection, now=now)
    except Exception:
        connection.close()
        raise
    return connection


def open_initialized(db_path: str | Path) -> sqlite3.Connection:
    """Open an existing database and verify it has a usable schema."""

    connection = connect(db_path, create=False)
    try:
        version = schema_version(connection)
        if version is None:
            raise SchemaError(f"database {db_path} has no schema; run: commodities init-db --db {db_path}")
        if version > SCHEMA_VERSION:
            raise SchemaError(
                f"database schema v{version} is newer than this code (v{SCHEMA_VERSION})"
            )
        migrate(connection)
    except Exception:
        connection.close()
        raise
    return connection


# ---------------------------------------------------------------------------
# Small read helpers
# ---------------------------------------------------------------------------


def row_to_dict(row: sqlite3.Row | Mapping[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


def rows_to_dicts(rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def get_feed_by_name(connection: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    return connection.execute("SELECT * FROM feeds WHERE name = ?", (name,)).fetchone()


def count_rows(connection: sqlite3.Connection, table: str) -> int:
    if table not in {
        "schema_meta",
        "feeds",
        "items",
        "price_ticks",
        "observations",
        "events",
        "triggers",
        "analyses",
        "emails",
        "run_log",
        "memory_facts",
        "memory_meta",
        "agent_traces",
    }:
        raise ValueError(f"unknown table {table!r}")
    return int(connection.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------


def sync_feeds(
    connection: sqlite3.Connection,
    feeds: Iterable[Any],
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    """Mirror the configured feed list into ``feeds`` and return name → id.

    This is configuration state, not a fact row, so an upsert is allowed.  Feed
    health fields are left untouched.
    """

    stamp = to_utc_iso(resolve_now(now))
    mapping: dict[str, int] = {}
    for feed in feeds:
        connection.execute(
            """
            INSERT INTO feeds (name, url, role, enabled, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                url = excluded.url,
                role = excluded.role,
                enabled = excluded.enabled
            """,
            (feed.name, feed.url, feed.role, int(feed.enabled), stamp),
        )
        row = connection.execute("SELECT id FROM feeds WHERE name = ?", (feed.name,)).fetchone()
        assert row is not None
        mapping[feed.name] = int(row["id"])
    connection.commit()
    return mapping


def _fallback_guid(item: FeedItem) -> str:
    if item.link:
        return hash_link(item.link)
    return hashlib.sha256(normalise_title(item.title).encode("utf-8")).hexdigest()


def insert_item(
    connection: sqlite3.Connection,
    feed_id: int,
    item: FeedItem,
    *,
    now: datetime | None = None,
) -> int | None:
    """Insert one news item; return its id, or ``None`` on a dedupe conflict.

    Dedupe is enforced by ``UNIQUE(guid)`` and ``UNIQUE(link_hash)``.
    """

    stamp_dt = item.first_seen_utc or resolve_now(now)
    stamp = to_utc_iso(stamp_dt)
    created_stamp = to_utc_iso(resolve_now(now))
    guid = (item.guid or "").strip() or _fallback_guid(item)
    link = (item.link or "").strip()
    link_digest = hash_link(link) or hashlib.sha256(guid.encode("utf-8")).hexdigest()
    cursor = connection.execute(
        """
        INSERT OR IGNORE INTO items (
            feed_id, guid, link, link_hash, title, title_norm, description,
            pub_utc, first_seen_utc, commodities, themes, is_backlog, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            feed_id,
            guid,
            link,
            link_digest,
            item.title,
            normalise_title(item.title),
            item.description,
            to_utc_iso(item.pub_utc) if item.pub_utc else None,
            stamp,
            json.dumps(list(item.commodities), ensure_ascii=False),
            json.dumps(list(item.themes), ensure_ascii=False),
            int(item.is_backlog),
            created_stamp,
        ),
    )
    connection.commit()
    if cursor.rowcount == 0:
        return None
    return int(cursor.lastrowid)


def insert_price_tick(
    connection: sqlite3.Connection, tick: Tick, *, now: datetime | None = None
) -> int | None:
    """Insert a tick; duplicates on (instrument, ts_utc, source) are ignored."""

    stamp = to_utc_iso(resolve_now(now))
    cursor = connection.execute(
        """
        INSERT OR IGNORE INTO price_ticks (instrument, ts_utc, price, source, first_seen_utc, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (tick.instrument, to_utc_iso(tick.ts_utc), tick.price, tick.source, stamp, stamp),
    )
    connection.commit()
    return None if cursor.rowcount == 0 else int(cursor.lastrowid)


def insert_bar(connection: sqlite3.Connection, bar: Bar, *, now: datetime | None = None) -> int | None:
    """Store a bar's close as a tick; the schema deliberately stores prices only."""

    return insert_price_tick(connection, bar.to_tick(), now=now)


def insert_price_ticks(
    connection: sqlite3.Connection, ticks: Iterable[Tick], *, now: datetime | None = None
) -> int:
    """Insert many ticks in one transaction; return the number of new rows."""

    stamp = to_utc_iso(resolve_now(now))
    inserted = 0
    try:
        for tick in ticks:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO price_ticks (instrument, ts_utc, price, source, first_seen_utc, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (tick.instrument, to_utc_iso(tick.ts_utc), tick.price, tick.source, stamp, stamp),
            )
            inserted += 1 if cursor.rowcount else 0
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return inserted


def insert_observation(
    connection: sqlite3.Connection, observation: Observation, *, now: datetime | None = None
) -> int:
    stamp = to_utc_iso(resolve_now(now))
    cursor = connection.execute(
        """
        INSERT INTO observations (series, as_of_utc, published_utc, value, unit, source, first_seen_utc, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            observation.series,
            to_utc_iso(observation.as_of_utc),
            to_utc_iso(observation.published_utc) if observation.published_utc else None,
            observation.value,
            observation.unit,
            observation.source,
            stamp,
            stamp,
        ),
    )
    connection.commit()
    return int(cursor.lastrowid)


def insert_event(connection: sqlite3.Connection, event: Event, *, now: datetime | None = None) -> int:
    stamp = to_utc_iso(resolve_now(now))
    cursor = connection.execute(
        """
        INSERT INTO events (name, scheduled_utc, kind, status, instruments, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            event.name,
            to_utc_iso(event.scheduled_utc),
            event.kind,
            event.status,
            json.dumps(list(event.instruments), ensure_ascii=False),
            stamp,
        ),
    )
    connection.commit()
    return int(cursor.lastrowid)


def insert_trigger(connection: sqlite3.Connection, trigger: Trigger, *, now: datetime | None = None) -> int:
    stamp = to_utc_iso(resolve_now(now))
    cursor = connection.execute(
        """
        INSERT INTO triggers (
            instrument, kind, window_start_utc, window_end_utc,
            return_pct, threshold_used, status, event_id, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            trigger.instrument,
            trigger.kind,
            to_utc_iso(trigger.window_start_utc),
            to_utc_iso(trigger.window_end_utc),
            trigger.return_pct,
            trigger.threshold_used,
            trigger.status,
            trigger.event_id,
            stamp,
        ),
    )
    connection.commit()
    return int(cursor.lastrowid)


def _json_text(value: str | Mapping[str, Any] | list[Any] | None) -> str | None:
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def insert_analysis(
    connection: sqlite3.Connection,
    *,
    context_json: str | Mapping[str, Any] | list[Any],
    model_analyst: str,
    model_verifier: str,
    trigger_id: int | None = None,
    analyst_json: str | Mapping[str, Any] | None = None,
    verifier_json: str | Mapping[str, Any] | None = None,
    verdict: str | None = None,
    retries: int = 0,
    tokens_in: int = 0,
    tokens_out: int = 0,
    session_id: str = "",
    cost_usd: float = 0.0,
    allowance_usd: float = 0.0,
    billing_source: str = "",
    transport: str = "",
    request_id: str | None = None,
    latency_ms: int = 0,
    fallback: int | bool = 0,
    requests_json: str | Mapping[str, Any] | list[Any] | None = None,
    now: datetime | None = None,
) -> int:
    """Insert one analysis audit row.

    The v2/v3 keyword arguments have safe defaults so callers written against
    an older signature keep working unchanged.
    """

    stamp = to_utc_iso(resolve_now(now))
    cursor = connection.execute(
        """
        INSERT INTO analyses (
            trigger_id, context_json, analyst_json, verifier_json,
            model_analyst, model_verifier, verdict, retries,
            tokens_in, tokens_out, session_id, cost_usd, allowance_usd,
            billing_source, transport, request_id, latency_ms, fallback,
            requests_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            trigger_id,
            _json_text(context_json),
            _json_text(analyst_json),
            _json_text(verifier_json),
            model_analyst,
            model_verifier,
            verdict,
            retries,
            tokens_in,
            tokens_out,
            session_id,
            float(cost_usd),
            float(allowance_usd),
            billing_source,
            transport,
            request_id,
            int(latency_ms),
            1 if fallback else 0,
            _json_text(requests_json),
            stamp,
        ),
    )
    connection.commit()
    return int(cursor.lastrowid)


def get_trigger(connection: sqlite3.Connection, trigger_id: int) -> Trigger | None:
    """Read one ``triggers`` row as a :class:`commodities.models.Trigger`."""

    row = connection.execute("SELECT * FROM triggers WHERE id = ?", (trigger_id,)).fetchone()
    if row is None:
        return None
    return Trigger(
        instrument=str(row["instrument"]),
        kind=str(row["kind"]),  # type: ignore[arg-type]
        window_start_utc=parse_utc(str(row["window_start_utc"]), field="triggers.window_start_utc"),
        window_end_utc=parse_utc(str(row["window_end_utc"]), field="triggers.window_end_utc"),
        return_pct=float(row["return_pct"]),
        threshold_used=float(row["threshold_used"]),
        status=str(row["status"]),
        event_id=int(row["event_id"]) if row["event_id"] is not None else None,
    )


def trigger_ids_by_status(connection: sqlite3.Connection, status: str) -> list[int]:
    """Ids of triggers in ``status``, oldest first (stable work queue order)."""

    rows = connection.execute(
        "SELECT id FROM triggers WHERE status = ? ORDER BY id ASC", (status,)
    ).fetchall()
    return [int(row["id"]) for row in rows]


def update_trigger_status(connection: sqlite3.Connection, trigger_id: int, status: str) -> None:
    """Set one trigger's operational status and commit."""

    connection.execute("UPDATE triggers SET status = ? WHERE id = ?", (status, trigger_id))
    connection.commit()


def insert_email(
    connection: sqlite3.Connection, message: EmailMessage, *, now: datetime | None = None
) -> int:
    stamp = to_utc_iso(resolve_now(now))
    cursor = connection.execute(
        """
        INSERT INTO emails (
            analysis_id, kind, subject, body, html_body, recipients,
            sent_utc, status, error, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            message.analysis_id,
            message.kind,
            message.subject,
            message.body,
            message.html_body,
            json.dumps(list(message.recipients), ensure_ascii=False),
            to_utc_iso(message.sent_utc) if message.sent_utc else None,
            message.status,
            message.error,
            stamp,
        ),
    )
    connection.commit()
    return int(cursor.lastrowid)


def update_email_status(
    connection: sqlite3.Connection,
    email_id: int,
    *,
    status: str,
    sent_utc: datetime | None = None,
    error: str | None = None,
) -> None:
    connection.execute(
        "UPDATE emails SET status = ?, sent_utc = ?, error = ? WHERE id = ?",
        (status, to_utc_iso(sent_utc) if sent_utc else None, error, email_id),
    )
    connection.commit()


def update_feed_health(
    connection: sqlite3.Connection,
    feed_id: int,
    *,
    status: str,
    checked_utc: datetime,
    http_status: int | None = None,
    newest_item_utc: datetime | None = None,
    error: str | None = None,
) -> None:
    connection.execute(
        """
        UPDATE feeds
        SET last_status = ?, last_http_status = ?, last_checked_utc = ?,
            newest_item_utc = ?, last_error = ?
        WHERE id = ?
        """,
        (
            status,
            http_status,
            to_utc_iso(checked_utc),
            to_utc_iso(newest_item_utc) if newest_item_utc else None,
            error,
            feed_id,
        ),
    )
    connection.commit()


__all__ = [
    "Bar",
    "DEFAULT_DB_PATH",
    "SCHEMA_PATH",
    "SCHEMA_VERSION",
    "SchemaError",
    "apply_schema",
    "connect",
    "count_rows",
    "get_feed_by_name",
    "get_meta",
    "get_trigger",
    "hash_link",
    "init_db",
    "insert_analysis",
    "insert_bar",
    "insert_email",
    "insert_event",
    "insert_item",
    "insert_observation",
    "insert_price_tick",
    "insert_price_ticks",
    "insert_trigger",
    "migrate",
    "open_initialized",
    "row_to_dict",
    "rows_to_dicts",
    "schema_version",
    "set_meta",
    "sync_feeds",
    "trigger_ids_by_status",
    "update_email_status",
    "update_feed_health",
    "update_trigger_status",
]
