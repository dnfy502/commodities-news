"""Memory-fact lifecycle: sweep, read and apply validated operations.

Invariants
----------
* ``memory_facts`` rows are never hard-deleted.  An old fact becomes
  ``superseded`` (with a forward pointer) or ``expired``.
* ``structural`` facts (central-bank policy, OPEC+ quotas, tariffs, sanctions,
  long-term balances) never auto-expire.  They become ``stale`` after
  ``structural_stale_days`` without a confirmation.
* ``episodic`` / ``transient`` facts expire at ``expires_at_utc``.
* Every operation is validated; a malformed one is skipped with a log warning
  and must never crash a cycle.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping

from ..timeutil import ensure_utc, parse_utc, resolve_now, to_utc_iso

LOGGER = logging.getLogger(__name__)

LAST_PROCESSED_KEY = "last_processed_item_id"

FACT_SCOPES = ("MACRO", "gold", "silver", "copper", "crude")
FACT_HORIZONS = ("structural", "episodic", "transient")
FACT_SENTIMENTS = ("bullish", "bearish", "neutral", "mixed")
FACT_STATUSES = ("active", "stale", "superseded", "expired")

_HORIZON_ORDER = {name: index for index, name in enumerate(FACT_HORIZONS)}
_REF_RE = re.compile(r"^[Mm]?(\d+)$")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
#: Grammatical glue only.  Directional/economic words ("rise", "cut", "high")
#: stay in the token set because they carry the fact's meaning.
_STOPWORDS = frozenset(
    """
    a an and are as at be been being but by for from had has have he her his
    if in into is it its may might must no nor not of on or our she should so
    than that the their them then there these they this those to was we were
    what when where which while who will with would you your
    """.split()
)
SAME_SCOPE_JACCARD = 0.60
CROSS_SCOPE_JACCARD = 0.80


def _stamp(value: datetime) -> str:
    return to_utc_iso(value)


def _normalise_summary(value: str) -> str:
    return " ".join(str(value).casefold().split())


def _summary_tokens(value: str) -> frozenset[str]:
    """Lower-case alphanumeric tokens, minus common English stopwords."""

    return frozenset(
        token
        for token in _TOKEN_RE.findall(str(value).casefold())
        if token not in _STOPWORDS
    )


def _jaccard(left: frozenset[str], right: frozenset[str]) -> float:
    if not left or not right:
        return 0.0
    union = left | right
    return len(left & right) / len(union)


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip().strip("[]").rstrip(".,;:")
        match = _REF_RE.match(text)
        if match:
            return int(match.group(1))
    return None


def _fact_id(value: Any) -> int | None:
    """Accept an integer database id, a numeric string or ``M12``/``m12``."""

    return _as_int(value)


def _parse_instant(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return ensure_utc(value, field="memory timestamp")
    try:
        return parse_utc(str(value), field="memory timestamp")
    except ValueError:
        return None


def _item_pub(
    source_item_id: int | None,
    item_pub_map: Mapping[Any, Any] | None,
    now: datetime,
) -> datetime:
    """Evidence time for an ADD operation.

    ``item_pub_map`` carries the batch's ``{item_id: pub_utc}``; using the
    article's publication time keeps the memory dated even when the updater
    backfills several days of news in one run.  A missing/future timestamp
    falls back to ``now``.
    """

    if source_item_id is None or not item_pub_map:
        return now
    raw = item_pub_map.get(source_item_id)
    if raw is None:
        raw = item_pub_map.get(str(source_item_id))
    published = _parse_instant(raw)
    if published is None:
        return now
    return min(published, now)


def sweep_memory_facts(
    conn: sqlite3.Connection,
    now_utc: datetime | str,
    structural_stale_days: int = 45,
) -> int:
    """Apply the TTL policy and return the number of rows changed.

    * ``episodic``/``transient`` rows in ``active``/``stale`` whose
      ``expires_at_utc`` has passed become ``expired``.
    * ``structural`` rows in ``active`` whose last confirmation is older than
      the window become ``stale`` — they are never auto-expired.
    """

    now = resolve_now(now_utc, field="memory sweep now")
    stamp = _stamp(now)
    changed = 0

    cursor = conn.execute(
        """
        UPDATE memory_facts
        SET status = 'expired', updated_utc = ?
        WHERE horizon IN ('episodic', 'transient')
          AND status IN ('active', 'stale')
          AND expires_at_utc IS NOT NULL
          AND expires_at_utc <= ?
        """,
        (stamp, stamp),
    )
    changed += max(0, int(cursor.rowcount or 0))

    days = max(1, int(structural_stale_days))
    cutoff = _stamp(now - timedelta(days=days))
    cursor = conn.execute(
        """
        UPDATE memory_facts
        SET status = 'stale', updated_utc = ?
        WHERE horizon = 'structural'
          AND status = 'active'
          AND last_confirmed_utc <= ?
        """,
        (stamp, cutoff),
    )
    changed += max(0, int(cursor.rowcount or 0))
    conn.commit()
    return changed


def get_active_facts(
    conn: sqlite3.Connection,
    scopes: Iterable[str] | None = None,
    now_utc: datetime | str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Return ``active`` + ``stale`` facts in pack order.

    Ordering is ``structural`` → ``episodic`` → ``transient``, then requested
    scope order (instrument before MACRO), then newest ``last_confirmed_utc``
    first, then id ascending for determinism.  When ``scopes`` is supplied,
    only those scopes are considered.
    """

    params: list[Any] = []
    sql = "SELECT * FROM memory_facts WHERE status IN ('active', 'stale')"
    if isinstance(scopes, str):
        scopes = (scopes,)
    wanted = tuple(dict.fromkeys(str(scope) for scope in (scopes or ())))
    if wanted:
        sql += " AND scope IN (" + ", ".join("?" for _ in wanted) + ")"
        params.extend(wanted)
    sql += " ORDER BY id ASC"
    rows = conn.execute(sql, params).fetchall()

    now = resolve_now(now_utc, field="memory read now") if now_utc is not None else None
    facts: list[dict[str, Any]] = []
    for row in rows:
        fact = {key: row[key] for key in row.keys()}
        expires = _parse_instant(fact.get("expires_at_utc"))
        if now is not None and expires is not None and expires <= now:
            # A caller may read without sweeping first; a timed-out row is not
            # active background even if its status write has not happened yet.
            continue
        facts.append(fact)

    scope_order = {scope: index for index, scope in enumerate(wanted or FACT_SCOPES)}

    def order(fact: Mapping[str, Any]) -> tuple[int, int, float, int]:
        horizon = str(fact.get("horizon") or "")
        priority = _HORIZON_ORDER.get(horizon, len(FACT_HORIZONS))
        scope_priority = scope_order.get(str(fact.get("scope") or ""), len(FACT_SCOPES))
        confirmed = _parse_instant(fact.get("last_confirmed_utc"))
        timestamp = confirmed.timestamp() if confirmed is not None else 0.0
        return (priority, scope_priority, -timestamp, int(fact.get("id") or 0))

    facts.sort(key=order)
    if limit is not None:
        return facts[: max(0, int(limit))]
    return facts


def _insert_fact(
    conn: sqlite3.Connection,
    *,
    scope: str,
    horizon: str,
    sentiment: str,
    summary: str,
    source_item_id: int | None,
    first_seen: datetime,
    last_confirmed: datetime,
    expires_at: datetime | None,
    now: datetime,
) -> int:
    cursor = conn.execute(
        """
        INSERT INTO memory_facts (
            scope, horizon, summary, sentiment, source_item_id,
            first_seen_utc, last_confirmed_utc, expires_at_utc,
            status, superseded_by, updated_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', NULL, ?)
        """,
        (
            scope,
            horizon,
            summary,
            sentiment,
            source_item_id,
            _stamp(first_seen),
            _stamp(last_confirmed),
            _stamp(expires_at) if expires_at is not None else None,
            _stamp(now),
        ),
    )
    return int(cursor.lastrowid)


def _fetch_fact(conn: sqlite3.Connection, fact_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM memory_facts WHERE id = ?", (fact_id,)).fetchone()


def _find_duplicate(
    conn: sqlite3.Connection, scope: str, summary: str
) -> tuple[sqlite3.Row, float] | None:
    """Return the existing near-duplicate row and its similarity, if any.

    Same-scope facts match on an exact casefolded summary or on a lightweight
    token-set Jaccard similarity of at least ``SAME_SCOPE_JACCARD``.  A fact in
    a different scope matches only when it is the same news event worded almost
    identically (``CROSS_SCOPE_JACCARD``), which is how MACRO/commodity
    duplicates are caught without merging loosely related themes.
    """

    needle = _normalise_summary(summary)
    needle_tokens = _summary_tokens(summary)
    rows = conn.execute(
        "SELECT * FROM memory_facts WHERE status IN ('active', 'stale')"
    ).fetchall()
    best: tuple[sqlite3.Row, float] | None = None
    for row in rows:
        row_scope = str(row["scope"])
        row_summary = str(row["summary"])
        if row_scope == scope:
            if _normalise_summary(row_summary) == needle:
                return row, 1.0
            score = _jaccard(needle_tokens, _summary_tokens(row_summary))
            if score >= SAME_SCOPE_JACCARD:
                return row, score
            continue
        # Cross-scope: only MACRO <-> commodity, and only very-high similarity.
        if "MACRO" not in (row_scope, scope):
            continue
        score = _jaccard(needle_tokens, _summary_tokens(row_summary))
        if score >= CROSS_SCOPE_JACCARD and (best is None or score > best[1]):
            best = (row, score)
    return best


def _duplicate_exists(conn: sqlite3.Connection, scope: str, summary: str) -> bool:
    """Backward-compatible boolean view of :func:`_find_duplicate`."""

    return _find_duplicate(conn, scope, summary) is not None


def _ttl_for(horizon: str, episodic_ttl_days: int, transient_ttl_days: int) -> int | None:
    if horizon == "episodic":
        return max(1, int(episodic_ttl_days))
    if horizon == "transient":
        return max(1, int(transient_ttl_days))
    return None


def _warn(message: str, *args: Any) -> None:
    LOGGER.warning("memory op skipped: " + message, *args)


def apply_memory_ops(
    conn: sqlite3.Connection,
    ops: Any,
    valid_item_ids: Iterable[int] | None,
    item_pub_map: Mapping[Any, Any] | None,
    now_utc: datetime | str,
    episodic_ttl_days: int = 14,
    transient_ttl_days: int = 3,
) -> dict[str, int]:
    """Validate and apply a batch of memory operations.

    Supported ``op`` values are ``ADD``, ``CONFIRM``, ``SUPERSEDE`` and
    ``EXPIRE`` (case-insensitive; ``action`` is accepted as an alias).  The
    return value is an integer summary suitable for a trace's
    ``verdict_or_ops`` field.
    """

    now = resolve_now(now_utc, field="memory ops now")
    valid_ids = {int(value) for value in (valid_item_ids or ()) if _as_int(value) is not None}
    counts = {
        "total": 0,
        "applied": 0,
        "skipped": 0,
        "added": 0,
        "confirmed": 0,
        "superseded": 0,
        "expired": 0,
    }

    if ops is None:
        return counts
    if not isinstance(ops, (list, tuple)):
        _warn("ops must be a list, got %s", type(ops).__name__)
        counts["skipped"] += 1
        return counts

    for raw in ops:
        counts["total"] += 1
        if not isinstance(raw, Mapping):
            counts["skipped"] += 1
            _warn("operation is not an object: %r", raw)
            continue
        op = str(raw.get("op") or raw.get("action") or raw.get("type") or "").strip().upper()
        try:
            if op == "ADD":
                applied = _apply_add(
                    conn,
                    raw,
                    valid_ids,
                    item_pub_map,
                    now,
                    episodic_ttl_days,
                    transient_ttl_days,
                )
                counts["added"] += int(applied)
            elif op == "CONFIRM":
                applied = _apply_confirm(conn, raw, now, episodic_ttl_days, transient_ttl_days)
                counts["confirmed"] += int(applied)
            elif op == "SUPERSEDE":
                applied = _apply_supersede(
                    conn,
                    raw,
                    valid_ids,
                    item_pub_map,
                    now,
                    episodic_ttl_days,
                    transient_ttl_days,
                )
                counts["superseded"] += int(applied)
            elif op == "EXPIRE":
                applied = _apply_expire(conn, raw, now)
                counts["expired"] += int(applied)
            else:
                applied = 0
                _warn("unknown op %r", op or raw)
            if applied:
                counts["applied"] += 1
            else:
                counts["skipped"] += 1
        except (sqlite3.Error, TypeError, ValueError) as exc:  # never crash a cycle
            counts["skipped"] += 1
            _warn("%s failed: %s: %s", op or "operation", type(exc).__name__, exc)

    conn.commit()
    return counts


def _normalise_scope(value: Any) -> str:
    scope = str(value or "").strip()
    if scope.upper() == "MACRO":
        return "MACRO"
    return scope.lower()


def _apply_add(
    conn: sqlite3.Connection,
    raw: Mapping[str, Any],
    valid_ids: set[int],
    item_pub_map: Mapping[Any, Any] | None,
    now: datetime,
    episodic_ttl_days: int,
    transient_ttl_days: int,
) -> int:
    scope = _normalise_scope(raw.get("scope"))
    horizon = str(raw.get("horizon") or "").strip().lower()
    sentiment = str(raw.get("sentiment") or "").strip().lower()
    raw_summary = raw.get("summary")
    summary = raw_summary.strip() if isinstance(raw_summary, str) else ""
    if scope not in FACT_SCOPES:
        _warn("ADD has invalid scope %r", scope)
        return 0
    if horizon not in FACT_HORIZONS:
        _warn("ADD has invalid horizon %r", horizon)
        return 0
    if sentiment not in FACT_SENTIMENTS:
        _warn("ADD has invalid sentiment %r", sentiment)
        return 0
    if not summary:
        _warn("ADD has an empty summary")
        return 0

    source_item_id: int | None = None
    raw_source = raw.get("source_item_id", raw.get("item_id"))
    if raw_source is not None:
        source_item_id = _as_int(raw_source)
        if source_item_id is None or (valid_ids and source_item_id not in valid_ids):
            _warn("ADD source_item_id %r is not in this batch", raw_source)
            return 0

    evidence = _item_pub(source_item_id, item_pub_map, now)

    duplicate = _find_duplicate(conn, scope, summary)
    if duplicate is not None:
        existing, similarity = duplicate
        existing_id = int(existing["id"])
        previous = _parse_instant(existing["last_confirmed_utc"])
        refreshed = False
        if previous is None or evidence > previous:
            existing_horizon = str(existing["horizon"])
            ttl = _ttl_for(existing_horizon, episodic_ttl_days, transient_ttl_days)
            expires_at = evidence + timedelta(days=ttl) if ttl is not None else None
            conn.execute(
                """
                UPDATE memory_facts
                SET status = 'active',
                    last_confirmed_utc = ?,
                    expires_at_utc = ?,
                    updated_utc = ?
                WHERE id = ?
                """,
                (
                    _stamp(evidence),
                    _stamp(expires_at) if expires_at is not None else None,
                    _stamp(now),
                    existing_id,
                ),
            )
            refreshed = True
        LOGGER.warning(
            "memory ADD skipped: near-duplicate of fact %s in scope %s "
            "(similarity %.2f)%s",
            existing_id,
            scope,
            similarity,
            "; refreshed last_confirmed_utc" if refreshed else "",
        )
        return 0

    ttl = _ttl_for(horizon, episodic_ttl_days, transient_ttl_days)
    expires_at = evidence + timedelta(days=ttl) if ttl is not None else None
    _insert_fact(
        conn,
        scope=scope,
        horizon=horizon,
        sentiment=sentiment,
        summary=summary,
        source_item_id=source_item_id,
        first_seen=evidence,
        last_confirmed=evidence,
        expires_at=expires_at,
        now=now,
    )
    return 1


def _apply_confirm(
    conn: sqlite3.Connection,
    raw: Mapping[str, Any],
    now: datetime,
    episodic_ttl_days: int,
    transient_ttl_days: int,
) -> int:
    fact_id = _fact_id(raw.get("id", raw.get("fact_id", raw.get("ref"))))
    if fact_id is None:
        _warn("CONFIRM has no usable id")
        return 0
    row = _fetch_fact(conn, fact_id)
    if row is None:
        _warn("CONFIRM references missing fact %s", fact_id)
        return 0
    if str(row["status"]) == "superseded":
        _warn("CONFIRM references superseded fact %s", fact_id)
        return 0

    horizon = str(row["horizon"])
    ttl = _ttl_for(horizon, episodic_ttl_days, transient_ttl_days)
    expires_at = now + timedelta(days=ttl) if ttl is not None else None
    conn.execute(
        """
        UPDATE memory_facts
        SET status = 'active',
            last_confirmed_utc = ?,
            expires_at_utc = ?,
            updated_utc = ?
        WHERE id = ?
        """,
        (_stamp(now), _stamp(expires_at) if expires_at is not None else None, _stamp(now), fact_id),
    )
    return 1


def _apply_supersede(
    conn: sqlite3.Connection,
    raw: Mapping[str, Any],
    valid_ids: set[int],
    item_pub_map: Mapping[Any, Any] | None,
    now: datetime,
    episodic_ttl_days: int,
    transient_ttl_days: int,
) -> int:
    old_id = _fact_id(raw.get("id", raw.get("fact_id", raw.get("old_id", raw.get("ref")))))
    if old_id is None:
        _warn("SUPERSEDE has no usable id")
        return 0
    old = _fetch_fact(conn, old_id)
    if old is None:
        _warn("SUPERSEDE references missing fact %s", old_id)
        return 0
    if str(old["status"]) == "superseded":
        _warn("SUPERSEDE references already-superseded fact %s", old_id)
        return 0

    scope = _normalise_scope(raw.get("scope") or old["scope"])
    horizon = str(raw.get("horizon") or old["horizon"]).strip().lower()
    sentiment = str(raw.get("sentiment") or old["sentiment"]).strip().lower()
    raw_summary = raw.get("summary")
    summary = raw_summary.strip() if isinstance(raw_summary, str) else ""
    if scope not in FACT_SCOPES or horizon not in FACT_HORIZONS or sentiment not in FACT_SENTIMENTS or not summary:
        _warn("SUPERSEDE replacement fields are invalid")
        return 0

    source_item_id: int | None = None
    raw_source = raw.get("source_item_id", raw.get("item_id"))
    if raw_source is not None:
        source_item_id = _as_int(raw_source)
        if source_item_id is None or (valid_ids and source_item_id not in valid_ids):
            _warn("SUPERSEDE source_item_id %r is not in this batch", raw_source)
            return 0

    evidence = _item_pub(source_item_id, item_pub_map, now)
    ttl = _ttl_for(horizon, episodic_ttl_days, transient_ttl_days)
    expires_at = evidence + timedelta(days=ttl) if ttl is not None else None
    new_id = _insert_fact(
        conn,
        scope=scope,
        horizon=horizon,
        sentiment=sentiment,
        summary=summary,
        source_item_id=source_item_id,
        first_seen=evidence,
        last_confirmed=evidence,
        expires_at=expires_at,
        now=now,
    )
    conn.execute(
        """
        UPDATE memory_facts
        SET status = 'superseded', superseded_by = ?, updated_utc = ?
        WHERE id = ?
        """,
        (new_id, _stamp(now), old_id),
    )
    return 1


def _apply_expire(
    conn: sqlite3.Connection,
    raw: Mapping[str, Any],
    now: datetime,
) -> int:
    fact_id = _fact_id(raw.get("id", raw.get("fact_id", raw.get("ref"))))
    if fact_id is None:
        _warn("EXPIRE has no usable id")
        return 0
    row = _fetch_fact(conn, fact_id)
    if row is None:
        _warn("EXPIRE references missing fact %s", fact_id)
        return 0
    if str(row["status"]) not in ("active", "stale"):
        _warn("EXPIRE references fact %s with status %s", fact_id, row["status"])
        return 0
    conn.execute(
        "UPDATE memory_facts SET status = 'expired', updated_utc = ? WHERE id = ?",
        (_stamp(now), fact_id),
    )
    return 1


def get_last_processed_item_id(conn: sqlite3.Connection) -> int | None:
    """Read the ``memory_meta`` cursor, or ``None`` on a first run."""

    row = conn.execute(
        "SELECT value FROM memory_meta WHERE key = ?", (LAST_PROCESSED_KEY,)
    ).fetchone()
    if row is None:
        return None
    return _as_int(row["value"])


def set_last_processed_item_id(
    conn: sqlite3.Connection,
    item_id: int,
    now_utc: datetime | str,
) -> None:
    """Persist the highest fully processed ``items.id`` and commit."""

    now = resolve_now(now_utc, field="memory cursor now")
    conn.execute(
        """
        INSERT INTO memory_meta (key, value, updated_utc)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value = excluded.value,
            updated_utc = excluded.updated_utc
        """,
        (LAST_PROCESSED_KEY, str(int(item_id)), _stamp(now)),
    )
    conn.commit()


__all__ = [
    "FACT_HORIZONS",
    "FACT_SCOPES",
    "FACT_SENTIMENTS",
    "FACT_STATUSES",
    "LAST_PROCESSED_KEY",
    "apply_memory_ops",
    "get_active_facts",
    "get_last_processed_item_id",
    "set_last_processed_item_id",
    "sweep_memory_facts",
]
