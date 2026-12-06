"""Scheduled morning/evening brief (build-order step 8).

A brief is plain code: it never calls an LLM.  It reads the store that the
price monitor, news collector, structured pollers and analyst/verifier already
wrote, and renders a fixed-shape email from the phase-6 templates:

* a four-row move table for gold, silver, copper and crude;
* drivers found in the period (verifier bullets or the top analyst driver);
* scheduled events in the next 24 hours;
* supply/positioning changes since the previous brief.

Period
------
The period is ``[previous successful brief of the same kind, now]``.  The
previous brief is found in ``run_log`` (component ``brief:morning`` or
``brief:evening``, ``ok=1``) and must have actually produced a sent/dry-run
email.  A suppressed run (daily cap, re-run lock) or a failed run is skipped,
so a quiet-but-suppressed day cannot silently shorten the next period.  With no
previous successful brief the period falls back to 12 hours; that covers the
first morning or evening run after installation without claiming a full day of
history that does not exist.

Quiet days still send: the body says "Nothing unusual since the last brief."
so silence never means a broken pipeline.

Move table
----------
A return is published only when both endpoints come from *one* source (one
contract) and *one* trading session.  A roll, an overnight gap or a missing
endpoint never produces a spliced number: the row is either the chosen
contract's own return or ``n/a``.  The table
reports the latest session inside the period: for a morning brief that is the
previous MCX session; for an evening brief it is the current session to date.
The full period is printed above the table, and every row shows its latest
tick time, so the reader can see both the reporting window and data freshness.

Mail rules
----------
Briefs share one short re-run lock with each other (default 60 minutes), but
never the per-instrument alert cooldown.  The global daily cap is enforced with
:class:`commodities.mail.limits.EmailPolicy`; a suppressed brief returns the
policy's reason.  The cap notice remains owned by the alert path.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Literal, Sequence

from ..config import AppConfig
from ..context.prices import CURRENCY_MATERIAL_PCT, compute_usdinr_move, currency_note
from ..mail import (
    MAX_WIDTH,
    BriefInput,
    DataPoint,
    DriverBullet,
    EmailPolicy,
    EventRow,
    Mailer,
    MoveRow,
    SourceRef,
    VERIFIED_WITHHELD_LINE,
    build_brief_subject,
    build_mailer,
    format_pct,
    format_window,
    qualitative_bullet_problem,
    render_brief,
)
from ..mail.templates import clean_text
from ..models import AnalystDraft, EmailMessage, VerifierResult
from ..prices.sessions import (
    DEFAULT_SESSION,
    same_session,
    session_bounds_utc,
    session_for_instant,
)
from ..runlog import run_log
from ..timeutil import format_ist, parse_utc, resolve_now, to_utc_iso

#: Fixed instrument order and set for the brief table.  A config with fewer
#: instruments still renders four rows (see ``BRIEF_INSTRUMENTS``).
BRIEF_INSTRUMENTS: tuple[str, ...] = ("gold", "silver", "copper", "crude")

#: Period used when no previous successful brief exists.
FALLBACK_PERIOD_HOURS = 12

#: One brief per this many minutes, shared by morning and evening.  It is a
#: re-run lock, not the alert cooldown: at exactly this many minutes a new brief
#: is allowed.
BRIEF_LOCK_MINUTES = 60

#: Endpoint tolerance for a move.  Five-minute bars land within one bar of a
#: session boundary; half a polling cycle is treated as normal alignment and
#: anything longer is reported as ``n/a`` rather than a partial-period number.
MOVE_BOUNDARY_TOLERANCE_MINUTES = 30

#: Maximum verified driver bullets in one brief.
MAX_DRIVERS = 8

#: Floors used when an instrument is absent from config.  They mirror the
#: production starting values only so a reduced test config still has a
#: sensible quiet-day definition.
_DEFAULT_FLOORS: dict[str, float] = {
    "gold": 0.6,
    "silver": 1.2,
    "copper": 1.0,
    "crude": 1.5,
}

_QUIET_SUMMARY = "Nothing unusual since the last brief."

_CITE_BRACKET_RE = re.compile(r"\[([^\]]*)\]")
_CITE_ID_RE = re.compile(r"\b([HDEM]\d+)\b")
_TRAILING_CITE_RE = re.compile(
    r"(?:\s*\[[HDEM]\d{1,3}(?:\s*[,;]\s*[HDEM]\d{1,3})*\]\s*[.;:,]?)+\s*$"
)
_WHITESPACE_RE = re.compile(r"\s+")
_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|token|password|passwd|pwd|secret)\b\s*[=:]\s*([^\s,;)\]]+)"
)

BriefKind = Literal["morning", "evening"]
BriefStatus = Literal["sent", "dry_run", "suppressed", "failed"]


def _redact_error(value: Any, *, limit: int = 500) -> str:
    """Keep a failure string on one line and out of credential shapes."""

    text = _SECRET_RE.sub(lambda match: f"{match.group(1)}=***", str(value))
    text = text.replace("\r", " ").replace("\n", " ")
    return _WHITESPACE_RE.sub(" ", text).strip()[:limit]


class BriefError(RuntimeError):
    """A brief cannot be built for an operational reason."""


@dataclass(frozen=True, slots=True)
class BriefRequest:
    """One scheduled brief request.

    ``dry_run`` is passed to :func:`build_mailer` when no mailer is injected;
    the default is dry-run so an accidental manual run writes to the outbox.
    """

    kind: BriefKind
    now: datetime
    dry_run: bool = True

    def __post_init__(self) -> None:
        if self.kind not in ("morning", "evening"):
            raise ValueError(f"brief kind must be morning or evening, got {self.kind!r}")
        object.__setattr__(self, "now", parse_utc(self.now, field="BriefRequest.now"))
        if not isinstance(self.dry_run, bool):
            raise ValueError("BriefRequest.dry_run must be a boolean")


@dataclass(frozen=True, slots=True)
class BriefResult:
    """Outcome of one brief run.

    ``status`` is independent of the process exit code: ``suppressed`` (cap or
    re-run lock) is a successful run that intentionally wrote no email.
    """

    status: BriefStatus
    kind: BriefKind
    period_start: datetime
    period_end: datetime
    subject: str
    recipients: tuple[str, ...]
    email_id: int | None
    reason: str
    counts: dict[str, int] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _MoveDetail:
    instrument: str
    display_name: str
    move_pct: float | None
    window_minutes: int | None
    latest_tick_utc: datetime | None
    source: str = ""
    start_utc: datetime | None = None
    end_utc: datetime | None = None


@dataclass(frozen=True, slots=True)
class _DriverReport:
    bullets: tuple[DriverBullet, ...]
    analyses_seen: int
    analyses_used: int
    skipped: int
    warnings: tuple[str, ...]
    rejected: int = 0
    withheld: int = 0


@dataclass(frozen=True, slots=True)
class _Tick:
    ts_utc: datetime
    price: float
    source: str


# ---------------------------------------------------------------------------
# Period, lock and cap
# ---------------------------------------------------------------------------


def _detail_status(detail: Any) -> str | None:
    if not detail:
        return None
    if isinstance(detail, dict):
        status = detail.get("status")
        return str(status).strip().casefold() if status is not None else None
    try:
        parsed = json.loads(str(detail))
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    status = parsed.get("status")
    return str(status).strip().casefold() if status is not None else None


def previous_successful_brief(
    conn: sqlite3.Connection, kind: BriefKind, now: datetime
) -> datetime | None:
    """Start instant of the previous brief that actually produced an email.

    ``ok=1`` alone is not enough: a suppressed run is a successful job whose
    period must not become the next anchor.  Rows without a ``status`` detail
    are accepted for compatibility with hand-written/older run-log rows.
    """

    component = f"brief:{str(kind).casefold()}"
    cutoff = to_utc_iso(parse_utc(now, field="brief now"))
    rows = conn.execute(
        """
        SELECT started_utc, detail
        FROM run_log
        WHERE component = ? AND ok = 1 AND started_utc < ?
        ORDER BY started_utc DESC, id DESC
        LIMIT 100
        """,
        (component, cutoff),
    ).fetchall()
    for row in rows:
        status = _detail_status(row["detail"])
        if status is None or status in ("sent", "dry_run"):
            return parse_utc(row["started_utc"], field="run_log.started_utc")
    return None


def brief_period(
    conn: sqlite3.Connection, kind: BriefKind, now: datetime
) -> tuple[datetime, datetime]:
    """Return ``(period_start, period_end)`` for one brief."""

    end = parse_utc(now, field="brief now")
    start = previous_successful_brief(conn, kind, end)
    if start is None:
        start = end - timedelta(hours=FALLBACK_PERIOD_HOURS)
    if start >= end:  # a clock anomaly must not create an empty period
        start = end - timedelta(hours=FALLBACK_PERIOD_HOURS)
    return start, end


def _recent_brief_email(conn: sqlite3.Connection, now: datetime) -> sqlite3.Row | None:
    """The most recent sent/dry-run brief inside the shared re-run lock."""

    cutoff = now - timedelta(minutes=BRIEF_LOCK_MINUTES)
    return conn.execute(
        """
        SELECT id, subject, COALESCE(sent_utc, created_at) AS sent_at
        FROM emails
        WHERE kind = 'brief'
          AND status IN ('sent', 'dry_run')
          AND COALESCE(sent_utc, created_at) > ?
          AND COALESCE(sent_utc, created_at) <= ?
        ORDER BY sent_at DESC, id DESC
        LIMIT 1
        """,
        (to_utc_iso(cutoff), to_utc_iso(now)),
    ).fetchone()


def _lock_reason(row: sqlite3.Row, now: datetime) -> str:
    sent_at = parse_utc(row["sent_at"], field="emails.sent_utc")
    if sent_at >= now:
        return (
            "a brief email already exists for this exact run instant "
            f"({format_ist(sent_at, with_date=True, with_utc=True)}); "
            "re-running the same clock does not send a second brief"
        )
    minutes = max(0, int((now - sent_at).total_seconds() // 60))
    return (
        f"brief lock: another brief was sent at "
        f"{format_ist(sent_at, with_date=True, with_utc=True)}, {minutes} min ago. "
        f"Morning and evening briefs share a {BRIEF_LOCK_MINUTES}-minute re-run lock; "
        "the per-instrument alert cooldown does not apply to briefs."
    )


# ---------------------------------------------------------------------------
# Move table
# ---------------------------------------------------------------------------


def _session_config(config: AppConfig, instrument: str) -> Any:
    cfg = config.instruments.get(instrument)
    return cfg if cfg is not None else DEFAULT_SESSION


def _display_name(config: AppConfig, instrument: str) -> str:
    cfg = config.instruments.get(instrument)
    if cfg is not None:
        return cfg.display_name
    return instrument.replace("_", " ").title()


def _floor(config: AppConfig, instrument: str) -> float:
    cfg = config.instruments.get(instrument)
    if cfg is not None:
        return float(cfg.floor_pct)
    return _DEFAULT_FLOORS.get(instrument, 0.0)


def _load_period_ticks(
    conn: sqlite3.Connection,
    instrument: str,
    period_start: datetime,
    period_end: datetime,
) -> list[_Tick]:
    # Look back far enough to find the last tick at/before the period start.
    # It is allowed to be hours earlier when the market was open; the rendered
    # window shows the actual baseline, so the return is never presented as a
    # tighter period than it is.
    lookback = period_start - timedelta(hours=48)
    rows = conn.execute(
        """
        SELECT ts_utc, price, source
        FROM price_ticks
        WHERE instrument = ? AND ts_utc >= ? AND ts_utc <= ?
        ORDER BY ts_utc ASC, id ASC
        """,
        (
            instrument,
            to_utc_iso(lookback),
            to_utc_iso(period_end),
        ),
    ).fetchall()
    return [
        _Tick(
            ts_utc=parse_utc(row["ts_utc"], field="price_ticks.ts_utc"),
            price=float(row["price"]),
            source=str(row["source"]),
        )
        for row in rows
    ]


def compute_move(
    conn: sqlite3.Connection,
    config: AppConfig,
    instrument: str,
    period_start: datetime,
    period_end: datetime,
) -> _MoveDetail:
    """Compute one instrument's latest-session return inside the period.

    Rules, in order:

    1. Pick the latest trading session that has at least one tick in the period.
    2. Restrict the reporting window to that session, clipped to the period.
    3. Use the source of the latest tick in the window; never mix contracts.
    4. Use the last tick at/before the window start as the baseline and require
       an endpoint within tolerance of the window end, both in the same
       session.  The rendered window shows the actual baseline, so a sparse
       tick history cannot be mistaken for a shorter reporting period.
    5. Anything else is ``n/a``.  ``latest_tick_utc`` is still reported, so a
       reader can tell "no data" from "data stopped".
    """

    session_cfg = _session_config(config, instrument)
    tolerance = timedelta(minutes=MOVE_BOUNDARY_TOLERANCE_MINUTES)
    period_start = parse_utc(period_start, field="brief period_start")
    period_end = parse_utc(period_end, field="brief period_end")
    ticks = _load_period_ticks(conn, instrument, period_start, period_end)
    latest_tick = ticks[-1].ts_utc if ticks else None
    display = _display_name(config, instrument)

    if not ticks:
        return _MoveDetail(instrument, display, None, None, None)

    session_dates: list[tuple[_Tick, date]] = []
    for tick in ticks:
        trading_date = session_for_instant(tick.ts_utc, session_cfg)
        if trading_date is not None:
            session_dates.append((tick, trading_date))
    if not session_dates:
        return _MoveDetail(instrument, display, None, None, latest_tick)

    latest_date = max(trading_date for _, trading_date in session_dates)
    session_start, session_end = session_bounds_utc(latest_date, session_cfg)
    window_start = max(period_start, session_start)
    window_end = min(period_end, session_end)
    if window_end <= window_start:
        return _MoveDetail(instrument, display, None, None, latest_tick)

    session_ticks = [tick for tick, trading_date in session_dates if trading_date == latest_date]
    if not session_ticks:
        return _MoveDetail(instrument, display, None, None, latest_tick)

    # The latest contract in the session is the one a reader cares about.  A
    # roll therefore never splices the old contract's return into the new one.
    source = session_ticks[-1].source
    source_ticks = [tick for tick in session_ticks if tick.source == source]

    endpoint_candidates = [tick for tick in source_ticks if tick.ts_utc <= window_end]
    if not endpoint_candidates:
        return _MoveDetail(instrument, display, None, None, latest_tick, source=source)
    endpoint = endpoint_candidates[-1]
    if (window_end - endpoint.ts_utc) > tolerance:
        return _MoveDetail(instrument, display, None, None, latest_tick, source=source)

    baseline_candidates = [
        tick for tick in source_ticks if tick.ts_utc <= window_start
    ]
    if not baseline_candidates:
        return _MoveDetail(instrument, display, None, None, latest_tick, source=source)
    baseline = baseline_candidates[-1]

    if endpoint.ts_utc <= baseline.ts_utc or baseline.price <= 0:
        return _MoveDetail(instrument, display, None, None, latest_tick, source=source)
    if not same_session(baseline.ts_utc, endpoint.ts_utc, session_cfg):
        return _MoveDetail(instrument, display, None, None, latest_tick, source=source)

    move_pct = round((endpoint.price / baseline.price - 1.0) * 100.0, 4)
    if move_pct == 0:
        move_pct = 0.0
    window_minutes = max(
        1, int(round((endpoint.ts_utc - baseline.ts_utc).total_seconds() / 60.0))
    )
    return _MoveDetail(
        instrument=instrument,
        display_name=display,
        move_pct=move_pct,
        window_minutes=window_minutes,
        latest_tick_utc=latest_tick,
        source=source,
        start_utc=baseline.ts_utc,
        end_utc=endpoint.ts_utc,
    )


def _move_table_lines(
    details: Sequence[_MoveDetail],
    period_start: datetime,
    period_end: datetime,
) -> list[str]:
    """Render the period + four-row table.

    The phase-6 ``BriefInput`` contract requires a numeric move for every row,
    so this job renders the table itself after the templates validate the rest
    of the body.  That is the only way to show ``n/a`` and the latest tick
    without pretending a missing return is ``flat``.
    """

    names = [
        clean_text(detail.display_name, field="instrument display_name")
        for detail in details
    ]
    name_width = max(len("Instrument"), *(len(name) for name in names))
    move_texts = [
        format_pct(detail.move_pct) if detail.move_pct is not None else "n/a"
        for detail in details
    ]
    window_texts = [
        format_window(detail.window_minutes) if detail.window_minutes is not None else "-"
        for detail in details
    ]
    move_width = max(len("Move"), *(len(text) for text in move_texts))
    window_width = max(len("Window"), *(len(text) for text in window_texts))

    lines = [
        "MOVES SINCE LAST BRIEF",
        f"  Period: {format_ist(period_start, with_date=True)} to "
        f"{format_ist(period_end, with_date=True)}",
        f"  UTC:    {to_utc_iso(period_start)} to {to_utc_iso(period_end)}",
        "  One source and one session; gaps are never spliced.",
        f"  {'Instrument':<{name_width}}  {'Move':>{move_width}}  "
        f"{'Window':>{window_width}}  Latest tick",
    ]
    for name, detail, move_text, window_text in zip(names, details, move_texts, window_texts):
        latest = (
            format_ist(detail.latest_tick_utc, with_date=True, with_utc=True)
            if detail.latest_tick_utc is not None
            else "-"
        )
        line = (
            f"  {name:<{name_width}}  {move_text:>{move_width}}  "
            f"{window_text:>{window_width}}  {latest}"
        )
        if detail.latest_tick_utc is not None and len(line) > MAX_WIDTH:
            latest = format_ist(detail.latest_tick_utc, with_date=False, with_utc=True)
            line = (
                f"  {name:<{name_width}}  {move_text:>{move_width}}  "
                f"{window_text:>{window_width}}  {latest}"
            )
        if detail.latest_tick_utc is not None and len(line) > MAX_WIDTH:
            latest = format_ist(detail.latest_tick_utc, with_date=False)
            line = (
                f"  {name:<{name_width}}  {move_text:>{move_width}}  "
                f"{window_text:>{window_width}}  {latest}"
            )
        lines.append(line)
    return lines


def _patch_move_table(
    body: str,
    details: Sequence[_MoveDetail],
    period_start: datetime,
    period_end: datetime,
) -> str:
    lines = body.splitlines()
    try:
        heading = lines.index("MOVES SINCE LAST BRIEF")
    except ValueError:  # pragma: no cover - template change guard
        return body
    block_end = heading + 1
    while block_end < len(lines) and lines[block_end].strip():
        block_end += 1
    replacement = _move_table_lines(details, period_start, period_end)
    patched = lines[:heading] + replacement + lines[block_end:]
    return "\n".join(patched) + ("\n" if body.endswith("\n") else "")


# ---------------------------------------------------------------------------
# Drivers
# ---------------------------------------------------------------------------


def _safe_json(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value))
    except (TypeError, ValueError):
        return None


def _context_refs(context_json: Any) -> tuple[dict[str, SourceRef], str | None]:
    data = _safe_json(context_json)
    if not isinstance(data, dict):
        return {}, None

    refs: dict[str, SourceRef] = {}
    for raw in data.get("items", []) or []:
        if not isinstance(raw, dict):
            continue
        try:
            ref = SourceRef(
                id=str(raw.get("id", "")),
                label=str(raw.get("source", "")),
                published_utc=parse_utc(str(raw.get("pub_utc")), field="context item pub_utc"),
                seen_utc=parse_utc(str(raw.get("seen_utc")), field="context item seen_utc"),
                headline_only=bool(raw.get("headline_only", False))
                or not str(raw.get("text", "")).strip(),
                kind="item",
            )
        except (TypeError, ValueError):
            continue
        refs[ref.id] = ref

    for raw in data.get("data", []) or []:
        if not isinstance(raw, dict):
            continue
        label = str(raw.get("series", ""))
        source = str(raw.get("source", "")).strip()
        if source:
            label = f"{label}, {source}"
        try:
            ref = SourceRef(
                id=str(raw.get("id", "")),
                label=label,
                time_utc=parse_utc(str(raw.get("as_of_utc")), field="context data as_of_utc"),
                kind="data",
            )
        except (TypeError, ValueError):
            continue
        refs[ref.id] = ref

    for raw in data.get("events", []) or []:
        if not isinstance(raw, dict):
            continue
        try:
            ref = SourceRef(
                id=str(raw.get("id", "")),
                label=str(raw.get("name", "")),
                time_utc=parse_utc(str(raw.get("time_utc")), field="context event time_utc"),
                kind="event",
            )
        except (TypeError, ValueError):
            continue
        refs[ref.id] = ref

    for raw in data.get("background", []) or []:
        if not isinstance(raw, dict):
            continue
        try:
            ref = SourceRef(
                id=str(raw.get("ref", "")),
                label=f"Memory: {raw.get('scope', '')} ({raw.get('horizon', '')})",
                time_utc=parse_utc(
                    str(raw.get("last_confirmed_utc")), field="context background last_confirmed_utc"
                ),
                kind="data",
            )
        except (TypeError, ValueError):
            continue
        refs[ref.id] = ref

    instrument = None
    trigger = data.get("trigger")
    if isinstance(trigger, dict) and trigger.get("instrument"):
        instrument = str(trigger["instrument"]).strip().casefold()
    return refs, instrument


def _citation_refs(text: str, refs: dict[str, SourceRef]) -> tuple[SourceRef, ...]:
    ids: list[str] = []
    for bracket in _CITE_BRACKET_RE.findall(text):
        ids.extend(_CITE_ID_RE.findall(bracket))
    if not ids:
        return ()
    selected: list[SourceRef] = []
    seen: set[str] = set()
    for ident in ids:
        if ident in seen:
            continue
        ref = refs.get(ident)
        if ref is not None:
            seen.add(ident)
            selected.append(ref)
    return tuple(selected)


def _driver_refs(cites: Sequence[str], refs: dict[str, SourceRef]) -> tuple[SourceRef, ...]:
    selected: list[SourceRef] = []
    seen: set[str] = set()
    for ident in cites:
        if ident in seen:
            continue
        ref = refs.get(str(ident))
        if ref is not None:
            seen.add(str(ident))
            selected.append(ref)
    return tuple(selected)


def _top_driver(analyst_json: Any) -> Any:
    if analyst_json is None:
        return None
    try:
        if isinstance(analyst_json, dict):
            draft = AnalystDraft.from_dict(analyst_json)
        else:
            draft = AnalystDraft.from_json(str(analyst_json))
    except Exception:  # noqa: BLE001 - a bad historical row must not break the brief
        return None
    if not draft.drivers:
        return None
    return sorted(draft.drivers, key=lambda driver: driver.rank)[0]


def _driver_timing(analyst_json: Any, citations: Sequence[SourceRef]) -> str | None:
    """Attach the analyst's before/after label only on a shared cite id."""

    if analyst_json is None:
        return None
    try:
        if isinstance(analyst_json, dict):
            draft = AnalystDraft.from_dict(analyst_json)
        else:
            draft = AnalystDraft.from_json(str(analyst_json))
    except Exception:  # noqa: BLE001
        return None
    cite_ids = {ref.id for ref in citations}
    for driver in draft.drivers:
        if driver.timing in ("before", "after", "unclear") and cite_ids & set(driver.cites):
            return driver.timing
    return None


def _dedupe_key(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text.casefold()).strip(" .;:")


def _prefix_display(display: str, text: str) -> str:
    text = _TRAILING_CITE_RE.sub("", text).strip()
    lowered = text.casefold()
    prefix = display.casefold()
    if (
        lowered.startswith(prefix + " ")
        or lowered.startswith(prefix + ":")
        or lowered.startswith(prefix + ",")
    ):
        return text
    return f"{display}: {text}"


def _fallback_column_present(conn: sqlite3.Connection) -> bool:
    try:
        rows = conn.execute("PRAGMA table_info(analyses)").fetchall()
    except sqlite3.Error:
        return False
    return any(str(row["name"]).casefold() == "fallback" for row in rows)


def collect_drivers(
    conn: sqlite3.Connection,
    config: AppConfig,
    period_start: datetime,
    period_end: datetime,
) -> _DriverReport:
    """Collect verified driver bullets from analyses in the period.

    Only ``analyses.verdict = 'pass'`` rows are drivers.  A ``fallback=1`` row
    is the spec's plain move alert ("driver unclear"), never a source of a
    verified claim: its verifier verdict is ``fail`` and its bullets were
    rejected or are ambiguous.  Verified bullets are preferred; a passing
    analysis without usable bullets contributes its top analyst driver label.
    There is no LLM call here.
    """

    pass_clause = "LOWER(a.verdict) = 'pass'"
    if _fallback_column_present(conn):
        pass_clause = f"({pass_clause} AND COALESCE(a.fallback, 0) = 0)"

    start = parse_utc(period_start, field="brief period_start")
    end = parse_utc(period_end, field="brief period_end")
    rows = conn.execute(
        f"""
        SELECT a.id, a.trigger_id, a.context_json, a.analyst_json, a.verifier_json,
               a.verdict, a.created_at, t.instrument AS instrument
        FROM analyses a
        LEFT JOIN triggers t ON t.id = a.trigger_id
        WHERE a.created_at >= ? AND a.created_at <= ?
          AND {pass_clause}
        ORDER BY a.created_at DESC, a.id DESC
        """,
        (to_utc_iso(start), to_utc_iso(end)),
    ).fetchall()

    warnings: list[str] = []
    selected: list[tuple[tuple[str, int], int, DriverBullet]] = []
    seen_keys: set[str] = set()
    analyses_seen = 0
    analyses_used = 0
    skipped = 0
    withheld = 0

    for row in rows:
        refs, context_instrument = _context_refs(row["context_json"])
        instrument = str(row["instrument"] or context_instrument or "").strip().casefold()
        if instrument not in BRIEF_INSTRUMENTS:
            skipped += 1
            continue
        analyses_seen += 1
        display = _display_name(config, instrument)
        order_key = (str(row["created_at"]), int(row["id"]))

        candidates: list[tuple[str, tuple[SourceRef, ...], str | None]] = []
        verifier_raw = row["verifier_json"]
        if verifier_raw:
            try:
                verifier = VerifierResult.from_json(str(verifier_raw))
            except Exception as exc:  # noqa: BLE001
                if len(warnings) < 3:
                    warnings.append(
                        f"analysis {row['id']}: verifier JSON could not be parsed ({type(exc).__name__})"
                    )
                verifier = None
            if verifier is not None and str(verifier.verdict).casefold() == "pass":
                for text in verifier.bullets:
                    citations = _citation_refs(text, refs)
                    if citations:
                        candidates.append(
                            (
                                text,
                                citations,
                                _driver_timing(row["analyst_json"], citations),
                            )
                        )

        if not candidates:
            driver = _top_driver(row["analyst_json"])
            if driver is not None:
                citations = _driver_refs(driver.cites, refs)
                if citations:
                    candidates.append((driver.claim, citations, driver.timing))

        if not candidates:
            skipped += 1
            continue

        used_here = False
        withheld_here = False
        for bullet_index, (text, citations, timing) in enumerate(candidates):
            key = _dedupe_key(_TRAILING_CITE_RE.sub("", text))
            if not key or key in seen_keys:
                continue
            try:
                bullet = DriverBullet(_prefix_display(display, text), citations, timing=timing)
            except Exception:  # noqa: BLE001 - malformed template input, skip it
                if qualitative_bullet_problem(text):
                    withheld_here = True
                continue
            seen_keys.add(key)
            selected.append((order_key, bullet_index, bullet))
            used_here = True
            if len(selected) >= MAX_DRIVERS:
                break
        if used_here:
            analyses_used += 1
        elif withheld_here:
            # A verified pass whose only bullets carried model-authored
            # numbers.  It is not a rejection and not "no verified driver".
            withheld += 1
        if len(selected) >= MAX_DRIVERS:
            break

    ordered = [
        bullet
        for _, _, bullet in sorted(selected, key=lambda item: (item[0], item[1]))
    ]
    return _DriverReport(
        bullets=tuple(ordered),
        analyses_seen=analyses_seen,
        analyses_used=analyses_used,
        skipped=skipped,
        warnings=tuple(warnings),
        rejected=_rejected_analysis_count(conn, start, end),
        withheld=withheld,
    )


def _rejected_analysis_count(
    conn: sqlite3.Connection, start: datetime, end: datetime
) -> int:
    """Period analyses that are not verified pass rows (fallback or failed)."""

    clause = "LOWER(a.verdict) <> 'pass'"
    if _fallback_column_present(conn):
        clause = f"({clause} OR COALESCE(a.fallback, 0) = 1)"
    row = conn.execute(
        f"""
        SELECT COUNT(*) AS n
        FROM analyses a
        LEFT JOIN triggers t ON t.id = a.trigger_id
        WHERE a.created_at >= ? AND a.created_at <= ?
          AND {clause}
          AND (t.instrument IN ('gold', 'silver', 'copper', 'crude')
               OR t.instrument IS NULL)
        """,
        (to_utc_iso(start), to_utc_iso(end)),
    ).fetchone()
    return int(row["n"]) if row is not None else 0


# ---------------------------------------------------------------------------
# Events and observations
# ---------------------------------------------------------------------------


def collect_events(
    conn: sqlite3.Connection,
    now: datetime,
    period_start: datetime | None = None,
) -> tuple[EventRow, ...]:
    """Events ahead plus any event the cycle noted below half-threshold.

    A below-threshold event is never alerted; SPEC says it goes into the next
    brief.  ``hook_event_triggers`` keeps an event ``scheduled`` for the whole
    20-minute reaction window and writes ``status='below_threshold'`` only when
    that window closes without a trigger, so this note always means "assessed
    through the window close", never "below threshold on the first tick".
    This query picks it up for the period that contains it.
    """

    instant = parse_utc(now, field="brief now")
    horizon = instant + timedelta(hours=24)
    start = (
        parse_utc(period_start, field="brief period_start")
        if period_start is not None
        else instant - timedelta(hours=FALLBACK_PERIOD_HOURS)
    )
    rows = conn.execute(
        """
        SELECT name, scheduled_utc, kind, status
        FROM events
        WHERE (
                scheduled_utc >= ? AND scheduled_utc <= ?
                AND LOWER(status) NOT IN ('cancelled', 'canceled')
              )
           OR (
                LOWER(status) = 'below_threshold'
                AND scheduled_utc >= ? AND scheduled_utc <= ?
              )
        ORDER BY scheduled_utc ASC, id ASC
        """,
        (to_utc_iso(instant), to_utc_iso(horizon), to_utc_iso(start), to_utc_iso(instant)),
    ).fetchall()
    events: list[EventRow] = []
    for row in rows:
        kind = str(row["kind"] or "").strip()
        status = str(row["status"] or "").strip().casefold()
        kind_note = kind if kind and kind.casefold() != "other" else ""
        note = kind_note
        if status == "below_threshold":
            # Keep the kind: _has_fred_material sees "fred_release" and the
            # required FRED notice is rendered even on this path.  The wording
            # is explicit that this is the window-close verdict: an in-window
            # assessment below half the threshold leaves the event scheduled
            # and produces no brief note.
            note = (
                f"{kind_note}; below threshold at window close; no alert"
                if kind_note
                else "below threshold at window close; no alert"
            )
        events.append(
            EventRow(
                name=str(row["name"]),
                time_utc=parse_utc(row["scheduled_utc"], field="events.scheduled_utc"),
                note=note,
            )
        )
    return tuple(events)


def collect_observations(
    conn: sqlite3.Connection, period_start: datetime, now: datetime
) -> tuple[DataPoint, ...]:
    """Latest vs previous observation for every series with new data.

    "New" means first seen or published in this brief's period.  The
    comparison value is always the previous observation *by as-of time*, so a
    late correction with an old as-of still compares against the older value,
    not against the row that happened to be inserted just before it.
    """

    start = parse_utc(period_start, field="brief period_start")
    instant = parse_utc(now, field="brief now")
    rows = conn.execute(
        """
        SELECT series, as_of_utc, published_utc, first_seen_utc, value, unit, source
        FROM observations
        WHERE as_of_utc <= ?
        ORDER BY series ASC, as_of_utc DESC, id DESC
        """,
        (to_utc_iso(instant),),
    ).fetchall()

    grouped: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        series = str(row["series"])
        bucket = grouped.setdefault(series, [])
        if len(bucket) < 2:
            bucket.append(row)

    points: list[DataPoint] = []
    for series, bucket in grouped.items():
        latest = bucket[0]
        first_seen = parse_utc(latest["first_seen_utc"], field="observations.first_seen_utc")
        published = (
            parse_utc(latest["published_utc"], field="observations.published_utc")
            if latest["published_utc"]
            else None
        )
        if first_seen < start and (published is None or published < start):
            continue
        previous = bucket[1] if len(bucket) > 1 else None
        change = (
            float(latest["value"]) - float(previous["value"])
            if previous is not None
            else None
        )
        if change is not None and change == 0:
            change = 0.0
        points.append(
            DataPoint(
                series=series,
                value=float(latest["value"]),
                as_of_utc=parse_utc(latest["as_of_utc"], field="observations.as_of_utc"),
                unit=str(latest["unit"] or ""),
                source=str(latest["source"] or ""),
                change=change,
            )
        )

    points.sort(key=lambda point: (point.as_of_utc, point.series), reverse=True)
    return tuple(points)


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def _has_fred_material(
    events: Sequence[EventRow], observations: Sequence[DataPoint]
) -> bool:
    """True when the rendered brief carries FRED-derived events or data."""

    for event in events:
        if "fred" in f"{event.name} {event.note}".casefold():
            return True
    for point in observations:
        if "fred" in f"{point.series} {point.source}".casefold():
            return True
    return False


def _brief_currency_note(
    conn: sqlite3.Connection,
    config: AppConfig,
    period_start: datetime,
    period_end: datetime,
) -> str:
    move = compute_usdinr_move(
        conn,
        window_start_utc=period_start,
        window_end_utc=period_end,
    )
    material = float(
        getattr(config.limits, "currency_material_pct", CURRENCY_MATERIAL_PCT)
    )
    return currency_note(move, material_pct=material)


def _brief_message(
    config: AppConfig,
    request: BriefRequest,
    now: datetime,
    period_start: datetime,
    moves: Sequence[_MoveDetail],
    drivers: Sequence[DriverBullet],
    events: Sequence[EventRow],
    observations: Sequence[DataPoint],
    *,
    rejected_analyses: int = 0,
    withheld_analyses: int = 0,
    currency_note: str = "",
    fred_notice: bool = False,
) -> tuple[EmailMessage, bool]:
    """Render the brief once and patch the move table's ``n/a`` rows."""

    qualifying = [
        detail
        for detail in moves
        if detail.move_pct is not None
        and abs(detail.move_pct) >= _floor(config, detail.instrument)
    ]
    quiet = not drivers and not qualifying and not rejected_analyses and not withheld_analyses
    if quiet:
        summary = _QUIET_SUMMARY
    elif withheld_analyses and not drivers:
        summary = VERIFIED_WITHHELD_LINE
        if qualifying:
            summary += (
                " Above-threshold move: "
                + ", ".join(
                    f"{detail.display_name} {format_pct(detail.move_pct)}"
                    for detail in qualifying
                )
                + "."
            )
    elif not drivers:
        summary = "No verified driver was found since the last brief."
        if qualifying:
            summary = (
                "Above-threshold move: "
                + ", ".join(
                    f"{detail.display_name} {format_pct(detail.move_pct)}"
                    for detail in qualifying
                )
                + ". No verified driver was found."
            )
    elif qualifying:
        summary = "Above-threshold move: " + ", ".join(
            f"{detail.display_name} {format_pct(detail.move_pct)}"
            for detail in qualifying
        ) + "."
    else:
        summary = "Drivers were found since the last brief."
    move_rows = tuple(
        MoveRow(
            instrument=detail.instrument,
            display_name=detail.display_name,
            move_pct=detail.move_pct if detail.move_pct is not None else 0.0,
            window_minutes=detail.window_minutes,
        )
        for detail in moves
    )
    payload = BriefInput(
        kind=request.kind,
        now_utc=now,
        period_start_utc=period_start,
        moves=move_rows,
        recipients=tuple(config.recipients.to),
        sender=config.recipients.sender,
        drivers=tuple(drivers),
        events=tuple(events),
        data=tuple(observations),
        summary=summary,
        drivers_withheld=withheld_analyses,
        currency_note=currency_note,
        fred_notice=fred_notice,
    )
    message = render_brief(payload)
    message.body = _patch_move_table(message.body, moves, period_start, now)
    return message, quiet


def _result(
    *,
    status: BriefStatus,
    kind: BriefKind,
    period_start: datetime,
    period_end: datetime,
    subject: str,
    recipients: tuple[str, ...],
    email_id: int | None,
    reason: str,
    counts: dict[str, int],
    warnings: Sequence[str] = (),
) -> BriefResult:
    return BriefResult(
        status=status,
        kind=kind,
        period_start=period_start,
        period_end=period_end,
        subject=subject,
        recipients=recipients,
        email_id=email_id,
        reason=reason,
        counts=dict(counts),
        warnings=tuple(warnings),
    )


def _run_once(
    config: AppConfig,
    conn: sqlite3.Connection,
    request: BriefRequest,
    now: datetime,
    mailer: Mailer | None,
) -> BriefResult:
    kind = request.kind
    subject = build_brief_subject(kind, now)
    recipients = tuple(config.recipients.to)
    period_start, period_end = brief_period(conn, kind, now)

    counts: dict[str, int] = {}
    warnings: list[str] = []

    # The global cap is the broadest rule; report it first when both the cap
    # and the re-run lock would suppress this brief.
    policy = EmailPolicy.from_config(config, conn, now_utc=now, warn=warnings.append)
    decision = policy.check("brief", now_utc=now)
    if not decision.allowed:
        warnings.extend(decision.warnings)
        return _result(
            status="suppressed",
            kind=kind,
            period_start=period_start,
            period_end=period_end,
            subject=subject,
            recipients=recipients,
            email_id=None,
            reason=decision.reason,
            counts=counts,
            warnings=warnings,
        )

    # A re-run (same clock or too soon after another brief) must not double-send.
    lock = _recent_brief_email(conn, now)
    if lock is not None:
        return _result(
            status="suppressed",
            kind=kind,
            period_start=period_start,
            period_end=period_end,
            subject=subject,
            recipients=recipients,
            email_id=None,
            reason=_lock_reason(lock, now),
            counts=counts,
            warnings=warnings,
        )

    moves = tuple(
        compute_move(conn, config, instrument, period_start, period_end)
        for instrument in BRIEF_INSTRUMENTS
    )
    drivers = collect_drivers(conn, config, period_start, period_end)
    events = collect_events(conn, now, period_start)
    observations = collect_observations(conn, period_start, now)
    currency = _brief_currency_note(conn, config, period_start, now)
    fred_notice = _has_fred_material(events, observations)

    counts.update(
        {
            "moves": len(BRIEF_INSTRUMENTS),
            "moves_available": sum(1 for move in moves if move.move_pct is not None),
            "moves_unavailable": sum(1 for move in moves if move.move_pct is None),
            "qualifying_moves": sum(
                1
                for move in moves
                if move.move_pct is not None
                and abs(move.move_pct) >= _floor(config, move.instrument)
            ),
            "drivers": len(drivers.bullets),
            "analyses_seen": drivers.analyses_seen,
            "analyses_used": drivers.analyses_used,
            "analyses_skipped": drivers.skipped,
            "analyses_rejected": drivers.rejected,
            "analyses_withheld": drivers.withheld,
            "events": len(events),
            "observations": len(observations),
            "currency_note": 1 if currency else 0,
            "fred_notice": 1 if fred_notice else 0,
        }
    )
    warnings.extend(drivers.warnings)

    message, quiet = _brief_message(
        config,
        request,
        now,
        period_start,
        moves,
        drivers.bullets,
        events,
        observations,
        rejected_analyses=drivers.rejected,
        withheld_analyses=drivers.withheld,
        currency_note=currency,
        fred_notice=fred_notice,
    )
    counts["quiet"] = 1 if quiet else 0
    message.sent_utc = now

    transport = mailer if mailer is not None else build_mailer(config, dry_run=request.dry_run)
    try:
        mail_result = transport.send(message)
    except Exception as exc:  # noqa: BLE001 - delivery failure is a result, not a crash
        message.status = "failed"
        message.error = _redact_error(f"{type(exc).__name__}: {exc}")
        try:
            email_id = policy.record(message, now_utc=now)
        except sqlite3.Error:
            email_id = None
        return _result(
            status="failed",
            kind=kind,
            period_start=period_start,
            period_end=period_end,
            subject=subject,
            recipients=recipients,
            email_id=email_id,
            reason=f"send failed: {message.error}",
            counts=counts,
            warnings=warnings,
        )

    message.sent_utc = mail_result.sent_utc or now
    if mail_result.ok:
        message.status = "sent" if mail_result.status == "sent" else "dry_run"
        message.error = None
    else:
        message.status = "failed"
        message.error = _redact_error(mail_result.error or "mailer reported failure")
    email_id = policy.record(message, now_utc=now)

    if not mail_result.ok:
        return _result(
            status="failed",
            kind=kind,
            period_start=period_start,
            period_end=period_end,
            subject=subject,
            recipients=recipients,
            email_id=email_id,
            reason=f"send failed: {message.error}",
            counts=counts,
            warnings=warnings,
        )

    if message.status == "sent":
        status: BriefStatus = "sent"
        reason = "brief sent"
    else:
        status = "dry_run"
        reason = (
            f"dry run: wrote {mail_result.path}"
            if mail_result.path is not None
            else "dry run: email not sent"
        )
    return _result(
        status=status,
        kind=kind,
        period_start=period_start,
        period_end=period_end,
        subject=subject,
        recipients=recipients,
        email_id=email_id,
        reason=reason,
        counts=counts,
        warnings=warnings,
    )


def run_brief(
    config: AppConfig,
    conn: sqlite3.Connection,
    request: BriefRequest,
    *,
    mailer: Mailer | None = None,
    now: str | datetime | None = None,
) -> BriefResult:
    """Build and send/fake-send one morning or evening brief.

    ``now`` overrides ``request.now`` (the CLI's ``--now`` style).  A supplied
    ``mailer`` is used as-is, which is how tests exercise the live-send path
    without a socket.  Operational failures are returned as
    ``BriefResult(status="failed")`` and recorded in ``run_log``; programmer
    errors such as an invalid request still raise.
    """

    instant = resolve_now(now if now is not None else request.now, field="brief --now")
    kind = request.kind
    component = f"brief:{kind}"
    recipients = tuple(config.recipients.to)
    subject = build_brief_subject(kind, instant)
    period_start = instant - timedelta(hours=FALLBACK_PERIOD_HOURS)

    with run_log(
        conn,
        component,
        now=instant,
        detail={
            "kind": kind,
            "dry_run": bool(request.dry_run),
            "status": "running",
        },
        logger_name="brief",
    ) as entry:
        try:
            result = _run_once(config, conn, request, instant, mailer)
        except Exception as exc:  # noqa: BLE001 - the job reports a failed result
            reason = _redact_error(f"{type(exc).__name__}: {exc}")
            result = _result(
                status="failed",
                kind=kind,
                period_start=period_start,
                period_end=instant,
                subject=subject,
                recipients=recipients,
                email_id=None,
                reason=reason,
                counts={},
            )
            entry.mark_failed(reason)

        entry.update(
            {
                "status": result.status,
                "period_start_utc": to_utc_iso(result.period_start),
                "period_end_utc": to_utc_iso(result.period_end),
                "subject": result.subject,
                "email_id": result.email_id,
                "reason": result.reason,
                "counts": result.counts,
                "warnings": list(result.warnings),
                "quiet": bool(result.counts.get("quiet", 0)),
            }
        )
        if result.status == "failed" and not entry.explicit_failure:
            entry.mark_failed(result.reason)
        # ``period_start`` is computed before the run-log row exists; the
        # result carries the real one.  Return it unchanged.
        return result


__all__ = [
    "BRIEF_INSTRUMENTS",
    "BRIEF_LOCK_MINUTES",
    "BriefError",
    "BriefRequest",
    "BriefResult",
    "FALLBACK_PERIOD_HOURS",
    "MAX_DRIVERS",
    "MOVE_BOUNDARY_TOLERANCE_MINUTES",
    "brief_period",
    "collect_drivers",
    "collect_events",
    "collect_observations",
    "compute_move",
    "previous_successful_brief",
    "run_brief",
]
