"""Cycle orchestrator: price -> news -> pollers -> events -> context -> LLM -> mail.

One ordered pass, one ``run_log`` row.  Every step is a plain function that
returns :class:`StepResult`; an exception in one step is recorded and the
remaining steps still run, so a broken feed cannot hide a mail failure.

The hooks are deliberately thin: they own ordering, status mapping and the
database writes that join the independently built modules.  No hook calls
another hook's internals, and only ``analyst_verifier`` calls an LLM.

Dry-run semantics: ``ctx.dry_run`` is threaded into the price monitor, news
collector, pollers and mailer.  A dry run may still *read* market data over the
network (so an operator can see what would happen); it never sends mail and the
price/news/poller components write no rows.  ``llm.provider: stub`` plus
``mail.provider: null`` is the fully offline pair.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Callable, Literal, Mapping, Sequence

from ..config import AppConfig
from ..context.prices import (
    CURRENCY_MATERIAL_PCT,
    USDINR_INSTRUMENT,
    canonical_instrument,
    currency_note,
)
from ..db import (
    get_trigger,
    insert_analysis,
    insert_email,
    insert_event,
    insert_trigger,
    trigger_ids_by_status,
    update_trigger_status,
)
from ..llm import new_session_id, run_analysis
from ..llm.direction import direction_conflict
from ..llm.traces import TraceContext
from ..logging_setup import get_logger
from ..mail import (
    AlertInput,
    DataPoint,
    DriverBullet,
    EmailPolicy,
    HealthInput,
    Mailer,
    MoveRow,
    SourceRef,
    qualitative_bullet_problem,
    render_alert,
    render_health,
)
from ..mail.limits import ist_day_bounds
from ..models import ContextPack, Event, Trigger
from ..prices.series import prepare_bars, rolling_return, synthetic_bar
from ..prices.sessions import is_market_open, same_session
from ..prices.triggers import compute_threshold
from ..providers import build_llm_clients, build_mailer, build_price_provider
from ..runlog import run_log
from ..timeutil import format_ist, parse_utc, resolve_now, to_utc_iso
from .spend import daily_llm_spend

StepStatus = Literal["ok", "skipped", "failed"]

EVENT_LOOKBACK_MINUTES = 20
EVENT_LOOKAHEAD_MINUTES = 1
#: How long after the event time an event is re-assessed.  The whole event
#: window is ``[scheduled, scheduled + 20m]``: the existing 20-minute lookback
#: is reused as the post-release reaction window.  A reaction before the
#: release cannot exist, so only the lookahead (1 minute) is used to see an
#: event slightly early; it is skipped until ``scheduled <= now``.
EVENT_WINDOW_MINUTES = EVENT_LOOKBACK_MINUTES
EVENT_MOVE_MINUTES = 30
FED_LOOKBACK_HOURS = 2
EIA_LOOKBACK_HOURS = 2
EVENT_BOUNDARY_TOLERANCE = timedelta(minutes=5)
EVENT_STALE_TICK = timedelta(minutes=15)

#: One health notice per IST day when the LLM spend cap is first hit.
SPEND_CAP_SUBJECT = "[Health] LLM spend cap reached"
SPEND_CAP_MARKER = "LLM daily spend cap reached"
_SPEND_CAP_PROBLEM_PREFIX = "LLM daily spend cap reached"

# Only the committee's own name matches.  A generic "Statement on ..." from
# the Fed is not an FOMC statement and must not schedule a gold/silver analysis.
_FOMC_RE = re.compile(r"\bFOMC\b|Federal Open Market Committee", re.IGNORECASE)
_CITE_BRACKET_RE = re.compile(r"\[([^\]]*)\]")
_CITE_ID_RE = re.compile(r"\b([HDEM]\d+)\b")


@dataclass(frozen=True, slots=True)
class StepResult:
    name: str
    status: StepStatus
    detail: str = ""
    counts: dict[str, int] = field(default_factory=dict)
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status != "failed"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"name": self.name, "status": self.status, "detail": self.detail}
        if self.counts:
            payload["counts"] = dict(self.counts)
        if self.error:
            payload["error"] = self.error
        return payload

    @classmethod
    def skipped(cls, name: str, detail: str) -> StepResult:
        return cls(name=name, status="skipped", detail=detail)

    @classmethod
    def completed(cls, name: str, detail: str, counts: dict[str, int] | None = None) -> StepResult:
        return cls(name=name, status="ok", detail=detail, counts=dict(counts or {}))

    @classmethod
    def failed(cls, name: str, error: str, detail: str = "", counts: dict[str, int] | None = None) -> StepResult:
        return cls(name=name, status="failed", detail=detail or error, counts=dict(counts or {}), error=error)


@dataclass
class CycleContext:
    """Everything a step is allowed to touch.

    ``state`` is scratch space shared across steps within one cycle.  Test and
    replay seams (a fake price provider, news fetcher, mailer or LLM pair) are
    injected here by :func:`run_cycle` and never read from config.
    """

    config: AppConfig
    conn: sqlite3.Connection
    now: datetime
    dry_run: bool
    logger: Any
    state: dict[str, Any] = field(default_factory=dict)


CycleHook = Callable[[CycleContext], StepResult]


@dataclass(frozen=True, slots=True)
class CycleStep:
    name: str
    phase: int
    hook: CycleHook


@dataclass(frozen=True, slots=True)
class CycleReport:
    started_utc: datetime
    finished_utc: datetime
    dry_run: bool
    steps: tuple[StepResult, ...]
    run_log_id: int
    ok: bool

    @property
    def executed(self) -> int:
        return sum(1 for step in self.steps if step.status == "ok")

    @property
    def skipped(self) -> int:
        return sum(1 for step in self.steps if step.status == "skipped")

    @property
    def failed(self) -> int:
        return sum(1 for step in self.steps if step.status == "failed")

    def summary(self) -> str:
        mode = "dry-run" if self.dry_run else "live"
        duration = _describe_duration((self.finished_utc - self.started_utc).total_seconds())
        outcome = "ok" if self.ok else "FAILED"
        return (
            f"cycle {outcome} ({mode}, run_log id={self.run_log_id}): "
            f"{len(self.steps)} steps, {self.executed} executed, "
            f"{self.skipped} skipped, {self.failed} failed in {duration}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "started_utc": self.started_utc.isoformat(),
            "finished_utc": self.finished_utc.isoformat(),
            "dry_run": self.dry_run,
            "ok": self.ok,
            "run_log_id": self.run_log_id,
            "steps": [step.to_dict() for step in self.steps],
        }


def _describe_duration(seconds: float) -> str:
    from ..timeutil import describe_duration

    return describe_duration(seconds)


# ---------------------------------------------------------------------------
# Price monitor
# ---------------------------------------------------------------------------


def hook_price_monitor(ctx: CycleContext) -> StepResult:
    """Pull bars/ticks, persist them and write qualifying price triggers."""

    from ..prices.monitor import run_price_monitor

    enabled = [instrument for instrument in ctx.config.instruments.values() if instrument.enabled]
    if not enabled:
        return StepResult.skipped("price_monitor", "no enabled instruments in config")
    open_instruments = [
        instrument for instrument in enabled if is_market_open(ctx.now, instrument)
    ]
    if not open_instruments:
        return StepResult.skipped(
            "price_monitor",
            f"market closed at {to_utc_iso(ctx.now)} for every enabled instrument",
        )

    provider = ctx.state.get("price_provider")
    if provider is None:
        try:
            provider = build_price_provider(ctx.config)
        except Exception as exc:  # noqa: BLE001 - a missing key is a failed step, not a crash
            detail = f"price provider unavailable: {type(exc).__name__}: {exc}"
            ctx.logger.error("%s", detail)
            return StepResult.failed("price_monitor", detail)

    try:
        result = run_price_monitor(
            ctx.config,
            ctx.conn,
            now=ctx.now,
            dry_run=ctx.dry_run,
            logger=ctx.logger,
            provider=provider,
            initial_lookback_days=ctx.config.prices.initial_lookback_days,
            overlap_minutes=ctx.config.prices.overlap_minutes,
        )
    except Exception as exc:  # noqa: BLE001 - map a provider crash to a failed step
        detail = f"{type(exc).__name__}: {exc}"
        ctx.logger.exception("price monitor crashed")
        return StepResult.failed("price_monitor", detail)

    counts = {
        "ticks_written": int(result.ticks_written),
        "triggers_created": int(result.triggers_created),
        "would_write_ticks": int(result.would_write_ticks),
        "would_create_triggers": int(result.would_create_triggers),
    }
    if result.status == "failed":
        return StepResult.failed("price_monitor", result.detail, counts=counts)
    if result.status == "skipped":
        return StepResult.skipped("price_monitor", result.detail)
    return StepResult.completed("price_monitor", result.detail, counts=counts)


# ---------------------------------------------------------------------------
# News collector
# ---------------------------------------------------------------------------


def hook_news_collector(ctx: CycleContext) -> StepResult:
    """Poll enabled feeds, dedupe/tag items and record feed health."""

    feeds = ctx.config.enabled_feeds()
    if not feeds:
        return StepResult.skipped("news_collector", "no enabled feeds in config")

    from ..news.collector import run_news_collector

    try:
        result = run_news_collector(
            ctx.config,
            ctx.conn,
            now=ctx.now,
            dry_run=ctx.dry_run,
            logger=ctx.logger,
            fetcher=ctx.state.get("news_fetcher"),
            cache_dir=ctx.state.get("news_cache_dir"),
        )
    except Exception as exc:  # noqa: BLE001 - one collector crash must not stop the cycle
        detail = f"{type(exc).__name__}: {exc}"
        ctx.logger.exception("news collector crashed")
        return StepResult.failed("news_collector", detail)

    counts = result.counts()
    counts["errors"] = len(result.errors)
    detail = result.summary()
    if result.errors:
        detail += f"; {len(result.errors)} feed error(s), first: {result.errors[0]}"
    return StepResult.completed("news_collector", detail, counts=counts)


# ---------------------------------------------------------------------------
# Memory updater
# ---------------------------------------------------------------------------


def hook_memory_updater(ctx: CycleContext) -> StepResult:
    """Maintain dated fundamentals in ``memory_facts`` before context building.

    The step is deliberately placed after the news collector so a fresh item
    can become background for a trigger in the same cycle.  It shares the one
    daily LLM budget with the analyst/verifier: the remaining dollars are
    measured here from the database, and the updater stops without advancing
    its cursor when the budget is exhausted.
    """

    memory = getattr(ctx.config, "memory", None)
    if memory is None or not bool(getattr(memory, "enabled", True)):
        return StepResult.skipped("memory_updater", "memory disabled in config")

    from ..memory.updater import run_memory_updater

    # Memory must never consume the analyst's scripted/injected client queue:
    # tests and replay inject the analyst/verifier pair, while memory always
    # uses the configured analyst model.  ``memory_transport`` is an explicit
    # seam for a test that wants to script memory ops.
    transport = ctx.state.get("memory_transport")
    if transport is None:
        try:
            transport = build_llm_clients(ctx.config)[0]
        except Exception as exc:  # noqa: BLE001 - config/provider failure is a failed step
            detail = f"LLM client unavailable: {type(exc).__name__}: {exc}"
            ctx.logger.error("%s", detail)
            return StepResult.failed("memory_updater", detail)
        ctx.state["memory_transport"] = transport

    cap = float(ctx.config.limits.llm_spend_cap_usd_per_day)
    spent = _spend_today(ctx.conn, ctx.now)
    remaining = cap - spent
    log_dir = getattr(getattr(ctx.config, "paths", None), "log_dir", None)

    try:
        result = run_memory_updater(
            ctx.conn,
            ctx.config,
            transport,
            ctx.now,
            cycle_run_id=ctx.state.get("run_log_id"),
            log_dir=log_dir,
            budget_remaining_usd=remaining,
            dry_run=ctx.dry_run,
        )
    except Exception as exc:  # noqa: BLE001 - memory must never crash the cycle
        detail = f"{type(exc).__name__}: {exc}"
        ctx.logger.exception("memory updater crashed")
        return StepResult.failed("memory_updater", detail)

    counts = result.counts()
    shown_budget = (
        result.budget_remaining_usd if result.budget_remaining_usd is not None else remaining
    )
    detail = (
        f"{result.items_processed}/{result.items_selected} relevant item(s) in "
        f"{result.batches} batch(es), {result.llm_calls} LLM call(s), "
        f"{result.ops_applied} op(s) applied ({result.ops_skipped} skipped), "
        f"swept {result.swept}; cursor={result.cursor}; "
        f"budget ${max(0.0, shown_budget):.4f} of ${cap:.4f}"
    )
    if result.markdown_written:
        detail += "; memory.md refreshed"
    if result.error:
        return StepResult.failed("memory_updater", result.error, detail=detail, counts=counts)
    if result.items_selected == 0 and not result.swept and not result.markdown_written:
        return StepResult.skipped("memory_updater", "no unprocessed relevant news items")
    return StepResult.completed("memory_updater", detail, counts=counts)


# ---------------------------------------------------------------------------
# Fed watch (event-only path)
# ---------------------------------------------------------------------------


def _is_federal_reserve_feed(feed: Any) -> bool:
    name = str(getattr(feed, "name", "") or "").casefold()
    url = str(getattr(feed, "url", "") or "").casefold()
    if name.startswith("fed_"):
        return True
    try:
        host = url.split("://", 1)[1].split("/", 1)[0].split(":", 1)[0]
    except IndexError:
        return False
    return host == "federalreserve.gov" or host.endswith(".federalreserve.gov")


def hook_fed_watch(ctx: CycleContext) -> StepResult:
    """Poll only the official Federal Reserve feeds and insert FOMC events.

    This is the event-only path's cheap replacement for the full news
    collector.  It never polls a wire feed, so a five-minute event cycle cannot
    turn into a second full news cycle.
    """

    feeds = tuple(
        feed
        for feed in ctx.config.feeds
        if getattr(feed, "enabled", False) and _is_federal_reserve_feed(feed)
    )
    if not feeds:
        return StepResult.skipped("fed_watch", "no enabled federalreserve.gov feeds in config")

    from ..news.collector import run_news_collector

    try:
        sub_config = replace(ctx.config, feeds=feeds)
        result = run_news_collector(
            sub_config,
            ctx.conn,
            now=ctx.now,
            dry_run=ctx.dry_run,
            logger=ctx.logger,
            fetcher=ctx.state.get("news_fetcher"),
            cache_dir=ctx.state.get("news_cache_dir"),
        )
    except Exception as exc:  # noqa: BLE001 - one bad feed must be a failed step only
        detail = f"{type(exc).__name__}: {exc}"
        ctx.logger.exception("Fed feed watch crashed")
        return StepResult.failed("fed_watch", detail)

    try:
        matching, created = _fomc_events(ctx.conn, ctx.now)
    except Exception as exc:  # noqa: BLE001
        detail = f"{type(exc).__name__}: {exc}"
        ctx.logger.exception("FOMC event scan failed")
        return StepResult.failed("fed_watch", detail)

    counts = {
        "feeds": len(feeds),
        "items_new": int(result.items_new),
        "fed_items": int(matching),
        "fed_events": int(created),
    }
    detail = (
        f"{len(feeds)} Fed feed(s), {result.items_new} new item(s), "
        f"{matching} FOMC item(s), {created} FOMC event(s)"
    )
    if result.errors:
        detail += f"; {len(result.errors)} feed error(s), first: {result.errors[0]}"
    return StepResult.completed("fed_watch", detail, counts=counts)


# ---------------------------------------------------------------------------
# Structured pollers
# ---------------------------------------------------------------------------


def hook_data_pollers(ctx: CycleContext) -> StepResult:
    """Run every enabled poller whose schedule window contains ``now``."""

    from ..pollers.runner import run_due_pollers

    try:
        results = run_due_pollers(
            ctx.config,
            ctx.conn,
            now=ctx.now,
            dry_run=ctx.dry_run,
            logger=ctx.logger,
            http=ctx.state.get("poller_http"),
        )
    except Exception as exc:  # noqa: BLE001
        detail = f"{type(exc).__name__}: {exc}"
        ctx.logger.exception("poller runner crashed")
        return StepResult.failed("data_pollers", detail)

    counts = {"pollers": len(results), "ok": 0, "skipped": 0, "blocked": 0, "failed": 0}
    blocked: list[str] = []
    failed: list[str] = []
    written = 0
    for result in results:
        counts[result.status] = counts.get(result.status, 0) + 1
        written += int(result.observations_written) + int(result.events_written)
        if result.status == "blocked":
            blocked.append(result.name)
        if result.status == "failed":
            failed.append(result.name)
    counts["written"] = written

    detail = (
        f"{counts['ok']} ok, {counts['skipped']} skipped, {counts['blocked']} blocked, "
        f"{counts['failed']} failed; {written} row(s) written"
    )
    if blocked:
        detail += "; blocked: " + ", ".join(blocked)
    if failed:
        first = next((result for result in results if result.status == "failed"), None)
        error = first.error if first is not None else "one or more pollers failed"
        return StepResult.failed("data_pollers", error, detail=detail, counts=counts)
    if counts["ok"] == 0:
        return StepResult.skipped("data_pollers", detail)
    return StepResult.completed("data_pollers", detail, counts=counts)


# ---------------------------------------------------------------------------
# Event triggers
# ---------------------------------------------------------------------------


def _event_exists(conn: sqlite3.Connection, name: str, scheduled_utc: datetime) -> bool:
    row = conn.execute(
        "SELECT 1 FROM events WHERE name = ? AND scheduled_utc = ? LIMIT 1",
        (name, to_utc_iso(scheduled_utc)),
    ).fetchone()
    return row is not None


def _insert_event_if_new(
    conn: sqlite3.Connection,
    *,
    name: str,
    scheduled_utc: datetime,
    kind: str,
    instruments: Sequence[str],
    now: datetime,
) -> bool:
    if _event_exists(conn, name, scheduled_utc):
        return False
    insert_event(
        conn,
        Event(
            name=name,
            scheduled_utc=scheduled_utc,
            kind=kind,
            status="scheduled",
            instruments=tuple(instruments),
        ),
        now=now,
    )
    return True


def _set_event_status(conn: sqlite3.Connection, event_id: int, status: str) -> None:
    """Update an event's operational status (events are not fact rows)."""

    conn.execute("UPDATE events SET status = ? WHERE id = ?", (status, int(event_id)))
    conn.commit()


def _fomc_events(conn: sqlite3.Connection, now: datetime) -> tuple[int, int]:
    """Scan official ``fed_*`` items; return (matching items, events created)."""

    rows = conn.execute(
        """
        SELECT i.title, i.pub_utc
        FROM items i
        JOIN feeds f ON f.id = i.feed_id
        WHERE f.role = 'official'
          AND f.name LIKE 'fed_%'
          AND i.pub_utc IS NOT NULL
          AND i.pub_utc >= ?
          AND i.pub_utc <= ?
        ORDER BY i.pub_utc ASC, i.id ASC
        """,
        (to_utc_iso(now - timedelta(hours=FED_LOOKBACK_HOURS)), to_utc_iso(now)),
    ).fetchall()
    matching = 0
    created = 0
    for row in rows:
        title = str(row["title"] or "")
        if not _FOMC_RE.search(title):
            continue
        matching += 1
        published = parse_utc(row["pub_utc"], field="items.pub_utc")
        if _insert_event_if_new(
            conn,
            name="FOMC statement",
            scheduled_utc=published + timedelta(minutes=15),
            kind="fomc",
            instruments=("gold", "silver"),
            now=now,
        ):
            created += 1
    return matching, created


def _eia_events(conn: sqlite3.Connection, now: datetime) -> tuple[int, int]:
    """One event per fresh EIA crude observation; returns (fresh rows, created)."""

    row = conn.execute(
        """
        SELECT published_utc, as_of_utc
        FROM observations
        WHERE series = 'weekly_us_crude_stocks'
          AND published_utc IS NOT NULL
          AND published_utc >= ?
          AND published_utc <= ?
        ORDER BY published_utc DESC, id DESC
        LIMIT 1
        """,
        (to_utc_iso(now - timedelta(hours=EIA_LOOKBACK_HOURS)), to_utc_iso(now)),
    ).fetchone()
    if row is None:
        return 0, 0
    published = parse_utc(row["published_utc"], field="observations.published_utc")
    created = 1 if _insert_event_if_new(
        conn,
        name="EIA weekly petroleum status",
        scheduled_utc=published,
        kind="eia",
        instruments=("crude",),
        now=now,
    ) else 0
    return 1, created


def _event_move(
    conn: sqlite3.Connection,
    cfg: Any,
    now: datetime,
) -> dict[str, Any] | None:
    """Best 30-minute move ending at ``now`` from one source/session."""

    start = now - timedelta(minutes=EVENT_MOVE_MINUTES)
    rows = conn.execute(
        """
        SELECT ts_utc, price, source
        FROM price_ticks
        WHERE instrument = ? AND ts_utc >= ? AND ts_utc <= ?
        ORDER BY ts_utc ASC, source ASC
        """,
        (cfg.name, to_utc_iso(start), to_utc_iso(now)),
    ).fetchall()
    grouped: dict[str, list[tuple[datetime, float]]] = {}
    for row in rows:
        try:
            stamp = parse_utc(row["ts_utc"], field="price_ticks.ts_utc")
            price = float(row["price"])
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        grouped.setdefault(str(row["source"]), []).append((stamp, price))

    candidates: list[dict[str, Any]] = []
    for source, ticks in grouped.items():
        ticks.sort(key=lambda item: item[0])
        end_ts, end_price = ticks[-1]
        if now - end_ts > EVENT_STALE_TICK:
            continue
        baseline = None
        for stamp, price in reversed(ticks):
            if stamp <= start + EVENT_BOUNDARY_TOLERANCE:
                baseline = (stamp, price)
                break
        if baseline is None or baseline[1] <= 0:
            continue
        if end_ts <= baseline[0]:
            continue
        if not same_session(baseline[0], end_ts, cfg):
            continue
        candidates.append(
            {
                "source": source,
                "window_start_utc": baseline[0],
                "window_end_utc": end_ts,
                "return_pct": round((end_price / baseline[1] - 1.0) * 100.0, 4),
            }
        )
    if not candidates:
        return None
    return max(candidates, key=lambda item: (abs(item["return_pct"]), item["window_end_utc"]))


def _normal_threshold(conn: sqlite3.Connection, cfg: Any, now: datetime, config: AppConfig) -> float:
    """The usual floor-vs-sigma threshold from stored 5-minute ticks."""

    limits = config.limits
    since = now - timedelta(days=max(30, int(limits.sigma_lookback_days) * 2))
    rows = conn.execute(
        """
        SELECT ts_utc, price, source
        FROM price_ticks
        WHERE instrument = ? AND ts_utc >= ? AND ts_utc <= ?
        ORDER BY ts_utc ASC, source ASC
        """,
        (cfg.name, to_utc_iso(since), to_utc_iso(now)),
    ).fetchall()
    bars = []
    for row in rows:
        try:
            bars.append(
                synthetic_bar(
                    cfg.name,
                    parse_utc(row["ts_utc"], field="price_ticks.ts_utc"),
                    float(row["price"]),
                    source=str(row["source"]),
                )
            )
        except (TypeError, ValueError):
            continue
    prepared = prepare_bars(bars, cfg)
    windows = rolling_return(prepared, minutes=30, instrument_cfg=cfg, interval_minutes=5)
    threshold = compute_threshold(
        windows,
        floor_pct=cfg.floor_pct,
        sigma_multiplier=float(limits.trigger_sigma_multiplier),
        lookback_days=int(limits.sigma_lookback_days),
        as_of=now,
    )
    return float(threshold.threshold_pct)


def _event_triggered_instruments(
    conn: sqlite3.Connection, event_id: int
) -> set[str]:
    """Instruments this event already produced a trigger for.

    The link is ``triggers.event_id``, not the tick window: the event timer runs
    every five minutes and the window moves with the clock, so a window match
    would treat the same event as new on the next tick.  Returning the set (not
    one boolean) keeps the instruments independent: a second FOMC instrument
    may cross several minutes after the first.
    """

    rows = conn.execute(
        """
        SELECT instrument FROM triggers
        WHERE event_id = ? AND kind = 'event'
        """,
        (int(event_id),),
    ).fetchall()
    return {str(row["instrument"]) for row in rows}


def hook_event_triggers(ctx: CycleContext) -> StepResult:
    """FOMC/EIA events plus the half-threshold event trigger rule.

    * A fresh ``fed_*`` FOMC item schedules a gold/silver event 15 minutes
      after publication.
    * A fresh ``weekly_us_crude_stocks`` observation schedules a crude event.
    * For every scheduled event whose time has arrived, compute the 30-minute
      move from stored ticks and re-assess each relevant instrument
      independently for ``EVENT_WINDOW_MINUTES`` (20 minutes) after the event.
      Only a move at least half the usual threshold creates a trigger, so an
      event analysis is emailed only when price reacted.

    The event stays ``scheduled`` during the whole window: a first assessment
    below half the threshold is not terminal.  That matters for EIA, whose
    event time is the poller's fetch time, and for a second FOMC instrument
    that crosses a few minutes after the first.  The event becomes
    ``triggered`` when every relevant instrument has its own trigger, or at
    window close when at least one trigger exists.  With no trigger by window
    close it becomes ``below_threshold`` for the next brief.
    """

    fed_matching, fed_created = _fomc_events(ctx.conn, ctx.now)
    eia_fresh, eia_created = _eia_events(ctx.conn, ctx.now)

    rows = ctx.conn.execute(
        """
        SELECT id, name, scheduled_utc, kind, instruments
        FROM events
        WHERE scheduled_utc <= ?
          AND LOWER(status) = 'scheduled'
        ORDER BY scheduled_utc ASC, id ASC
        """,
        (to_utc_iso(ctx.now + timedelta(minutes=EVENT_LOOKAHEAD_MINUTES)),),
    ).fetchall()

    triggers_created = 0
    due = 0
    below_threshold = 0
    events_triggered = 0
    events_below_threshold = 0
    errors: list[str] = []
    for row in rows:
        scheduled = parse_utc(row["scheduled_utc"], field="events.scheduled_utc")
        if scheduled > ctx.now:
            continue
        due += 1
        event_id = int(row["id"])
        window_end = scheduled + timedelta(minutes=EVENT_WINDOW_MINUTES)
        window_closed = ctx.now >= window_end
        try:
            raw_instruments = json.loads(str(row["instruments"] or "[]"))
        except (TypeError, ValueError):
            raw_instruments = []
        instruments = [str(value) for value in raw_instruments] if isinstance(raw_instruments, list) else []
        if not instruments:
            instruments = [name for name, cfg in ctx.config.instruments.items() if cfg.enabled]
        relevant = [
            (name, ctx.config.instruments[name])
            for name in instruments
            if name in ctx.config.instruments and ctx.config.instruments[name].enabled
        ]
        triggered = _event_triggered_instruments(ctx.conn, event_id)

        if window_closed:
            # The window is over: no new assessment.  Record what the window
            # actually produced.  One status write per event; the due query
            # only selects 'scheduled' events, so the close is idempotent.
            if triggered:
                _set_event_status(ctx.conn, event_id, "triggered")
                events_triggered += 1
            else:
                _set_event_status(ctx.conn, event_id, "below_threshold")
                events_below_threshold += 1
            continue

        for name, cfg in relevant:
            if name in triggered or not is_market_open(ctx.now, cfg):
                continue
            move = _event_move(ctx.conn, cfg, ctx.now)
            if move is None:
                continue
            try:
                half = _normal_threshold(ctx.conn, cfg, ctx.now, ctx.config) / 2.0
            except Exception as exc:  # noqa: BLE001 - event context must not crash the cycle
                errors.append(f"{name}: threshold failed: {type(exc).__name__}: {exc}")
                continue
            if abs(move["return_pct"]) < half:
                # In-window assessment only: keep the event scheduled and try
                # again on the next event tick.  This is *not* the brief note.
                below_threshold += 1
                continue
            try:
                insert_trigger(
                    ctx.conn,
                    Trigger(
                        instrument=name,
                        kind="event",
                        window_start_utc=move["window_start_utc"],
                        window_end_utc=move["window_end_utc"],
                        return_pct=float(move["return_pct"]),
                        threshold_used=round(float(half), 6),
                        status="pending",
                        event_id=event_id,
                    ),
                    now=ctx.now,
                )
            except sqlite3.IntegrityError:
                # A racing process inserted (event_id, instrument) first.  The
                # unique index already guarantees exactly one trigger.
                triggered.add(name)
                continue
            triggers_created += 1
            triggered.add(name)

        # SPEC: only when every relevant instrument reacted is the event done
        # early.  Otherwise it stays scheduled until the window closes, so a
        # late second-instrument crossing is still assessed.
        if relevant and all(name in triggered for name, _cfg in relevant):
            _set_event_status(ctx.conn, event_id, "triggered")
            events_triggered += 1

    counts = {
        "fed_items": fed_matching,
        "fed_events": fed_created,
        "eia_fresh": eia_fresh,
        "eia_events": eia_created,
        "events_due": due,
        "event_triggers": triggers_created,
        "below_threshold": below_threshold,
        "events_triggered": events_triggered,
        "events_below_threshold": events_below_threshold,
    }
    detail = (
        f"fed items {fed_matching} ({fed_created} event(s)), EIA fresh {eia_fresh} "
        f"({eia_created} event(s)), {due} event(s) due, {triggers_created} trigger(s), "
        f"{below_threshold} assessment(s) below half-threshold, "
        f"{events_triggered} event(s) triggered, "
        f"{events_below_threshold} event(s) below threshold at window close"
    )
    if errors:
        return StepResult.failed("event_triggers", errors[0], detail=detail, counts=counts)
    if not any(counts[key] for key in ("fed_items", "eia_fresh", "events_due")):
        return StepResult.skipped("event_triggers", "no FOMC/EIA items and no due events")
    return StepResult.completed("event_triggers", detail, counts=counts)


# ---------------------------------------------------------------------------
# Context assembler
# ---------------------------------------------------------------------------


def hook_context_assembler(ctx: CycleContext) -> StepResult:
    """Build and cache one bounded pack per pending trigger.  No LLM here."""

    from ..context.assembler import build_context_pack

    ids = trigger_ids_by_status(ctx.conn, "pending")
    if not ids:
        return StepResult.skipped("context_assembler", "no pending triggers")

    contexts: dict[int, dict[str, Any]] = {}
    blocked = 0
    errors: list[str] = []
    for trigger_id in ids:
        trigger = get_trigger(ctx.conn, trigger_id)
        if trigger is None:
            continue
        try:
            assembled = build_context_pack(
                ctx.conn,
                trigger,
                config=ctx.config,
                now=ctx.now,
                logger=ctx.logger,
            )
        except Exception as exc:  # noqa: BLE001 - one bad trigger must not stop the rest
            message = f"trigger {trigger_id}: {type(exc).__name__}: {exc}"
            errors.append(message)
            update_trigger_status(ctx.conn, trigger_id, "failed")
            ctx.logger.error("context pack failed: %s", message)
            continue

        pack = assembled.pack
        if not (pack.items or pack.data or pack.events or pack.prices):
            update_trigger_status(ctx.conn, trigger_id, "blocked_no_data")
            blocked += 1
            ctx.logger.warning("trigger %s has no evidence; blocked_no_data", trigger_id)
            continue
        update_trigger_status(ctx.conn, trigger_id, "context_built")
        contexts[trigger_id] = {"trigger": trigger, "assembled": assembled}

    ctx.state["contexts"] = contexts
    counts = {"pending": len(ids), "built": len(contexts), "blocked_no_data": blocked, "errors": len(errors)}
    detail = f"{len(contexts)} context pack(s) built from {len(ids)} pending trigger(s)"
    if blocked:
        detail += f"; {blocked} blocked with no data"
    if errors:
        return StepResult.failed("context_assembler", errors[0], detail=detail, counts=counts)
    return StepResult.completed("context_assembler", detail, counts=counts)


# ---------------------------------------------------------------------------
# Analyst and verifier
# ---------------------------------------------------------------------------


def _spend_today(conn: sqlite3.Connection, now: datetime) -> float:
    """IST-day LLM spend: analyses plus Stage-3 memory-updater traces.

    The accounting lives in :func:`commodities.jobs.spend.daily_llm_spend` so
    the heartbeat reports exactly the number the budget check enforces.
    """

    return daily_llm_spend(conn, now)


def _spend_cap_notice_exists(conn: sqlite3.Connection, now: datetime) -> bool:
    """True when the one-per-IST-day spend-cap health notice is on record."""

    start, end = ist_day_bounds(now)
    row = conn.execute(
        """
        SELECT 1 FROM emails
        WHERE kind = 'health'
          AND subject = ?
          AND status IN ('sent', 'dry_run')
          AND COALESCE(sent_utc, created_at) >= ?
          AND COALESCE(sent_utc, created_at) < ?
        LIMIT 1
        """,
        (SPEND_CAP_SUBJECT, to_utc_iso(start), to_utc_iso(end)),
    ).fetchone()
    return row is not None


def _send_spend_cap_notice(ctx: CycleContext, spent: float, cap: float) -> bool:
    """Send the one ``[Health]`` notice for reaching the daily LLM cap.

    The notice bypasses the ordinary email cap exactly like the daily-email-cap
    notice does: it is the operator-visible safety signal, not an alert.  A
    failed send is recorded so the next cycle can try again (the marker query
    only counts sent/dry-run rows).
    """

    if _spend_cap_notice_exists(ctx.conn, ctx.now):
        return False
    message = render_health(
        HealthInput(
            now_utc=ctx.now,
            recipients=tuple(ctx.config.recipients.to),
            sender=ctx.config.recipients.sender,
            notes=(
                f"{SPEND_CAP_MARKER}: ${spent:.2f} spent of ${cap:.2f} on "
                f"{format_ist(ctx.now, with_date=True)}. Analysis is blocked until "
                "the next IST day; no further LLM calls will be made for pending triggers.",
            ),
        )
    )
    message.subject = SPEND_CAP_SUBJECT
    message.sent_utc = ctx.now
    mailer: Mailer | None = ctx.state.get("mailer")
    if mailer is None:
        try:
            from ..providers import build_mailer

            mailer = build_mailer(ctx.config, dry_run=ctx.dry_run)
        except Exception as exc:  # noqa: BLE001 - the notice failure is a health fact
            message.status = "failed"
            message.error = f"{type(exc).__name__}: {exc}"
            insert_email(ctx.conn, message, now=ctx.now)
            ctx.state.setdefault("health_problems", []).append(
                f"LLM spend-cap notice could not be sent: {message.error}"
            )
            return False
    try:
        result = mailer.send(message)
    except Exception as exc:  # noqa: BLE001
        message.status = "failed"
        message.error = f"{type(exc).__name__}: {exc}"
    else:
        message.sent_utc = result.sent_utc or ctx.now
        if result.ok:
            message.status = "sent" if result.status == "sent" else "dry_run"
            message.error = None
        else:
            message.status = "failed"
            message.error = result.error or "mailer reported failure"
    insert_email(ctx.conn, message, now=ctx.now)
    if message.status == "failed":
        ctx.state.setdefault("health_problems", []).append(
            f"LLM spend-cap notice could not be sent: {message.error}"
        )
        return False
    return True


def _note_spend_cap(ctx: CycleContext, spent: float, cap: float) -> None:
    """Record one run-log health problem and send the one-time notice."""

    problems: list[str] = ctx.state.setdefault("health_problems", [])
    sent = _send_spend_cap_notice(ctx, spent, cap)
    message = (
        f"{_SPEND_CAP_PROBLEM_PREFIX}: ${spent:.4f} spent of ${cap:.4f}; "
        "analysis is blocked until the next IST day"
    )
    if sent:
        message += "; one-time [Health] notice sent"
    if not any(str(item).startswith(_SPEND_CAP_PROBLEM_PREFIX) for item in problems):
        problems.append(message)


def _last_response_text(outcome: Any, role: str) -> str | None:
    for attempt in reversed(getattr(outcome, "attempts", ())):
        if getattr(attempt, "role", "") == role and getattr(attempt, "response_text", ""):
            return str(attempt.response_text)
    return None


def _analysis_status(outcome: Any) -> str:
    """Map an LLM outcome to the trigger's operational status.

    Only a genuine verifier rejection may become the spec's no-clear fallback
    alert.  A provider/auth/transport/parse failure is an outage: no email for
    that trigger, and the cycle reports the failure.
    """

    if getattr(outcome, "ok", False):
        return "analyzed"
    kind = str(getattr(outcome, "failure_kind", "") or "")
    if kind == "verifier_rejected":
        return "fallback"
    if kind == "budget_blocked":
        return "blocked_budget"
    return "failed"


def _requests_audit(attempts: Sequence[Any]) -> dict[str, Any]:
    """A replayable per-attempt request audit for ``analyses.requests_json``.

    The exact system/user prompt is stored, so a retry's ISSUES block is
    recoverable too.  Response text and payload are hashed rather than copied;
    the full model output is already in ``analyst_json``/``verifier_json``.
    """

    records: list[dict[str, Any]] = []
    for attempt in attempts:
        request = getattr(attempt, "request", {}) or {}
        if hasattr(request, "items"):
            request = dict(request)
        messages = request.get("messages") if isinstance(request, dict) else None
        system = ""
        user = ""
        if isinstance(messages, list):
            for message in messages:
                if not isinstance(message, dict):
                    continue
                if message.get("role") == "system":
                    system = str(message.get("content", ""))
                elif message.get("role") == "user":
                    user = str(message.get("content", ""))
        retry_issues: Any = None
        marker = "ISSUES:\n"
        if marker in user:
            tail = user.split(marker, 1)[1]
            try:
                retry_issues = json.loads(tail)
            except (TypeError, ValueError):
                retry_issues = tail
        response_text = str(getattr(attempt, "response_text", "") or "")
        payload = getattr(attempt, "response_payload", None)
        payload_text = (
            json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
            if payload is not None
            else ""
        )
        records.append(
            {
                "role": str(getattr(attempt, "role", "") or ""),
                "attempt": int(getattr(attempt, "attempt", 0) or 0),
                "model": str(getattr(attempt, "model", "") or ""),
                "transport": str(getattr(attempt, "transport", "") or ""),
                "request_id": getattr(attempt, "request_id", None),
                "system": system,
                "user": user,
                "retry_issues": retry_issues,
                "error": getattr(attempt, "error", None),
                "latency_ms": int(getattr(attempt, "latency_ms", 0) or 0),
                "finish_reason": getattr(attempt, "finish_reason", None),
                "transport_attempts": int(getattr(attempt, "transport_attempts", 1) or 1),
                "response_sha256": hashlib.sha256(response_text.encode("utf-8")).hexdigest(),
                "response_payload_sha256": hashlib.sha256(payload_text.encode("utf-8")).hexdigest()
                if payload_text
                else None,
            }
        )
    return {"version": 1, "attempts": records}


def _persist_analysis(
    conn: sqlite3.Connection,
    *,
    trigger_id: int,
    pack: ContextPack,
    outcome: Any,
    now: datetime,
) -> int:
    analyst_json = _last_response_text(outcome, "analyst")
    if analyst_json is None:
        draft = getattr(outcome, "last_draft", None) or getattr(outcome, "draft", None)
        analyst_json = draft.to_json() if draft is not None else None
    verifier_json = _last_response_text(outcome, "verifier")
    if verifier_json is None and getattr(outcome, "verifier", None) is not None:
        verifier_json = outcome.verifier.to_json()
    attempts = tuple(getattr(outcome, "attempts", ()))
    request_id = next(
        (
            getattr(attempt, "request_id", None)
            for attempt in reversed(attempts)
            if getattr(attempt, "request_id", None)
        ),
        None,
    )
    latency_ms = sum(max(0, int(getattr(attempt, "latency_ms", 0) or 0)) for attempt in attempts)
    return insert_analysis(
        conn,
        trigger_id=trigger_id,
        context_json=pack.to_json(),
        analyst_json=analyst_json,
        verifier_json=verifier_json,
        model_analyst=str(getattr(outcome, "model_analyst", "")),
        model_verifier=str(getattr(outcome, "model_verifier", "")),
        verdict=str(getattr(outcome, "verdict", "") or "") or None,
        retries=int(getattr(outcome, "retries", 0) or 0),
        tokens_in=int(getattr(outcome, "tokens_in", 0) or 0),
        tokens_out=int(getattr(outcome, "tokens_out", 0) or 0),
        session_id=str(getattr(outcome, "session_id", "") or ""),
        cost_usd=float(getattr(outcome, "cost_usd", 0.0) or 0.0),
        allowance_usd=float(getattr(outcome, "allowance_usd", 0.0) or 0.0),
        billing_source=str(getattr(outcome, "billing_source", "") or ""),
        transport=str(getattr(outcome, "transport", "") or ""),
        request_id=str(request_id) if request_id else None,
        latency_ms=latency_ms,
        # A provider failure is not the verifier-rejected fallback; only the
        # latter may appear as a fallback row (it is a real move alert).
        fallback=1 if getattr(outcome, "failure_kind", "") == "verifier_rejected" else 0,
        requests_json=_requests_audit(attempts),
        now=now,
    )


def hook_analyst_verifier(ctx: CycleContext) -> StepResult:
    """Run analyst -> verifier for every cached pack, under the daily cap."""

    contexts: Mapping[int, dict[str, Any]] = ctx.state.get("contexts", {})
    if not contexts:
        return StepResult.skipped("analyst_verifier", "no context packs to analyse")

    cap = float(ctx.config.limits.llm_spend_cap_usd_per_day)
    spent = _spend_today(ctx.conn, ctx.now)
    outcomes: dict[int, dict[str, Any]] = {}
    analyzed = fallback = failed = blocked = suppressed_mail = cap_notices = 0
    errors: list[str] = []
    policy_warnings: list[str] = []
    alert_policy = EmailPolicy.from_config(
        ctx.config, ctx.conn, now_utc=ctx.now, warn=policy_warnings.append
    )

    def block_for_budget() -> None:
        nonlocal blocked, spent
        spent = _spend_today(ctx.conn, ctx.now)
        for trigger_id in contexts:
            update_trigger_status(ctx.conn, trigger_id, "blocked_budget")
            blocked += 1
        _note_spend_cap(ctx, spent, cap)
        ctx.logger.warning("daily LLM cap reached; %s trigger(s) blocked_budget", len(contexts))

    if spent >= cap:
        block_for_budget()
        counts = {
            "contexts": len(contexts),
            "analyzed": 0,
            "fallback": 0,
            "failed": 0,
            "blocked_budget": blocked,
            "suppressed_mail": 0,
            "analyses_written": 0,
            "cap_notices": 0,
        }
        return StepResult.completed(
            "analyst_verifier",
            f"0 analyzed, 0 fallback, 0 failed, {blocked} blocked by budget; "
            f"spent today ${spent:.4f} of ${cap:.4f}",
            counts=counts,
        )

    clients = ctx.state.get("llm_clients")
    if clients is None:
        try:
            clients = build_llm_clients(ctx.config)
        except Exception as exc:  # noqa: BLE001 - config/provider failure is a failed step
            detail = f"LLM client unavailable: {type(exc).__name__}: {exc}"
            ctx.logger.error("%s", detail)
            for trigger_id in contexts:
                update_trigger_status(ctx.conn, trigger_id, "failed")
            ctx.state.setdefault("health_problems", []).append(detail)
            return StepResult.failed("analyst_verifier", detail)
    analyst_client, verifier_client = clients

    log_dir = getattr(getattr(ctx.config, "paths", None), "log_dir", None)
    cycle_run_id = ctx.state.get("run_log_id")

    for trigger_id, entry in contexts.items():
        trigger = entry["trigger"]

        # An alert that the mail policy would suppress must not spend an LLM
        # call.  This check is deliberately before the budget check and before
        # ``run_analysis``: a cooldown/cap hit marks the trigger suppressed and
        # moves on, and a fresh daily-cap hit still emits its one-time notice.
        decision = alert_policy.check("alert", trigger.instrument, now_utc=ctx.now)
        if not decision.allowed:
            update_trigger_status(ctx.conn, trigger_id, "suppressed")
            suppressed_mail += 1
            ctx.logger.info(
                "alert suppressed before analysis for %s: %s",
                trigger.instrument,
                decision.reason,
            )
            if decision.cap_notice_due:
                sent, error = _send_alert_cap_notice(ctx, alert_policy)
                if sent:
                    cap_notices += 1
                else:
                    errors.append(error)
                    ctx.state.setdefault("health_problems", []).append(error)
                    ctx.logger.error("%s", error)
            continue

        if spent >= cap:
            update_trigger_status(ctx.conn, trigger_id, "blocked_budget")
            blocked += 1
            _note_spend_cap(ctx, spent, cap)
            ctx.logger.warning("daily LLM cap reached; trigger %s blocked_budget", trigger_id)
            continue

        pack = entry["assembled"].pack
        session_id = new_session_id()
        trace = TraceContext(
            conn=ctx.conn,
            log_dir=log_dir,
            cycle_run_id=cycle_run_id,
            trigger_id=trigger_id,
            instrument=trigger.instrument,
            now=ctx.now,
        )
        try:
            outcome = run_analysis(
                pack,
                config=ctx.config,
                analyst_client=analyst_client,
                verifier_client=verifier_client,
                session_id=session_id,
                # The cap was checked above from the database; passing an empty
                # history keeps run_analysis from double-counting the same rows.
                prior_usage=None,
                trace=trace,
            )
        except Exception as exc:  # noqa: BLE001 - record and keep going
            message = f"trigger {trigger_id}: analysis crashed: {type(exc).__name__}: {exc}"
            errors.append(message)
            update_trigger_status(ctx.conn, trigger_id, "failed")
            failed += 1
            ctx.state.setdefault("health_problems", []).append(message)
            ctx.logger.exception("analysis crashed for trigger %s", trigger_id)
            continue

        try:
            analysis_id = _persist_analysis(
                ctx.conn, trigger_id=trigger_id, pack=pack, outcome=outcome, now=ctx.now
            )
        except Exception as exc:  # noqa: BLE001
            message = f"trigger {trigger_id}: analysis persist failed: {type(exc).__name__}: {exc}"
            errors.append(message)
            update_trigger_status(ctx.conn, trigger_id, "failed")
            failed += 1
            ctx.state.setdefault("health_problems", []).append(message)
            ctx.logger.exception("analysis persist failed for trigger %s", trigger_id)
            continue

        status = _analysis_status(outcome)
        update_trigger_status(ctx.conn, trigger_id, status)
        if status == "analyzed":
            analyzed += 1
        elif status == "fallback":
            fallback += 1
        else:
            failed += 1
            reason = str(getattr(outcome, "failure_reason", "") or "analysis failed")
            kind = str(getattr(outcome, "failure_kind", "") or "unknown_error")
            errors.append(f"trigger {trigger_id}: {reason}")
            problem = (
                f"LLM analysis failed for trigger {trigger_id} ({kind}): {reason}"
            )
            ctx.state.setdefault("health_problems", []).append(problem)
        outcomes[trigger_id] = {
            "trigger": trigger,
            "analysis_id": analysis_id,
            "outcome": outcome,
            "status": status,
            "pack": pack,
        }
        spent = _spend_today(ctx.conn, ctx.now)

    ctx.state["analyses"] = outcomes
    counts = {
        "contexts": len(contexts),
        "analyzed": analyzed,
        "fallback": fallback,
        "failed": failed,
        "blocked_budget": blocked,
        "suppressed_mail": suppressed_mail,
        "analyses_written": len(outcomes),
        "cap_notices": cap_notices,
    }
    detail = (
        f"{analyzed} analyzed, {fallback} fallback, {failed} failed, "
        f"{blocked} blocked by budget, {suppressed_mail} alert(s) held by mail policy; "
        f"spent today ${spent:.4f} of ${cap:.4f}"
    )
    if errors:
        return StepResult.failed("analyst_verifier", errors[0], detail=detail, counts=counts)
    return StepResult.completed("analyst_verifier", detail, counts=counts)


# ---------------------------------------------------------------------------
# Mailer
# ---------------------------------------------------------------------------


def _pack_refs(pack: ContextPack) -> dict[str, SourceRef]:
    refs: dict[str, SourceRef] = {}
    for item in pack.items:
        try:
            refs[item.id] = SourceRef(
                id=item.id,
                label=item.source,
                published_utc=item.pub_utc,
                seen_utc=item.seen_utc,
                headline_only=item.headline_only,
                kind="item",
            )
        except Exception:  # noqa: BLE001 - one bad ref is omitted, never crashes a send
            continue
    for point in pack.data:
        try:
            label = point.series + (f", {point.source}" if point.source else "")
            refs[point.id] = SourceRef(
                id=point.id,
                label=label,
                time_utc=point.as_of_utc,
                kind="data",
            )
        except Exception:  # noqa: BLE001
            continue
    for event in pack.events:
        try:
            refs[event.id] = SourceRef(
                id=event.id,
                label=event.name,
                time_utc=event.time_utc,
                kind="event",
            )
        except Exception:  # noqa: BLE001
            continue
    for memory in pack.background:
        try:
            refs[memory.ref] = SourceRef(
                id=memory.ref,
                label=f"Memory: {memory.scope} ({memory.horizon})",
                time_utc=memory.last_confirmed_utc,
                kind="data",
            )
        except Exception:  # noqa: BLE001
            continue
    return refs


def _citation_refs(text: str, refs: Mapping[str, SourceRef]) -> tuple[SourceRef, ...]:
    ids: list[str] = []
    for bracket in _CITE_BRACKET_RE.findall(text):
        ids.extend(_CITE_ID_RE.findall(bracket))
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


def _driver_timing(draft: Any | None, citations: Sequence[SourceRef]) -> str | None:
    """Return the analyst timing for a bullet when a cited driver matches.

    The verifier rewrites bullets, so the match is deliberately conservative:
    only a shared citation id attaches the analyst's before/after label.  An
    unknown or ``unclear`` timing stays absent rather than guessing.
    """

    if draft is None:
        return None
    cite_ids = {ref.id for ref in citations}
    for driver in getattr(draft, "drivers", ()) or ():
        timing = getattr(driver, "timing", None)
        if timing in ("before", "after", "unclear") and cite_ids & set(getattr(driver, "cites", ())):
            return timing
    return None


def _move_rows(config: AppConfig, trigger: Trigger, pack: ContextPack) -> tuple[MoveRow, ...]:
    rows: list[MoveRow] = []
    cfg = config.instruments.get(trigger.instrument)
    display = cfg.display_name if cfg is not None else trigger.instrument.replace("_", " ").title()
    window_minutes = max(
        1, int(round((trigger.window_end_utc - trigger.window_start_utc).total_seconds() / 60.0))
    )
    rows.append(
        MoveRow(
            instrument=trigger.instrument,
            display_name=display,
            move_pct=trigger.return_pct,
            window_minutes=window_minutes,
        )
    )
    for price in pack.prices:
        if canonical_instrument(price.instrument) == canonical_instrument(trigger.instrument):
            continue
        if canonical_instrument(price.instrument) == USDINR_INSTRUMENT:
            # USD/INR is currency context, not a fifth move-table row.
            continue
        other = config.instruments.get(price.instrument)
        rows.append(
            MoveRow(
                instrument=price.instrument,
                display_name=(
                    other.display_name if other is not None else price.instrument.replace("_", " ").title()
                ),
                move_pct=price.move_pct,
                window_minutes=None,
            )
        )
    return tuple(rows)


def _pack_currency_note(pack: ContextPack, config: AppConfig) -> str:
    material = float(
        getattr(config.limits, "currency_material_pct", CURRENCY_MATERIAL_PCT)
    )
    for price in pack.prices:
        if canonical_instrument(price.instrument) == USDINR_INSTRUMENT:
            return currency_note(price.move_pct, material_pct=material)
    return ""


def _pack_has_fred(pack: ContextPack) -> bool:
    for event in pack.events:
        if "fred" in f"{event.kind} {event.name}".casefold():
            return True
    for point in pack.data:
        if "fred" in f"{point.series} {point.source}".casefold():
            return True
    return False


def build_alert_message(
    config: AppConfig,
    *,
    trigger: Trigger,
    pack: ContextPack,
    outcome: Any | None,
    analysis_id: int | None,
) -> Any:
    """Render the alert from code-computed moves plus verified bullets.

    A failed/absent outcome produces the spec's no-clear-driver variant: the
    move block, one honest line and headline titles only.  The model never
    supplies a heading, number or timestamp here.
    """

    refs = _pack_refs(pack)
    bullets: list[DriverBullet] = []
    cfg = config.instruments.get(trigger.instrument)
    display_name = str(getattr(cfg, "display_name", "") or trigger.instrument.replace("_", " ").title())
    aliases = tuple(str(alias) for alias in (getattr(cfg, "aliases", ()) or ()))
    direction_skipped = False
    failure_kind = str(getattr(outcome, "failure_kind", "") or "")
    if (
        outcome is not None
        and not bool(getattr(outcome, "ok", False))
        and failure_kind not in ("", "verifier_rejected")
    ):
        # Defence in depth: a provider/auth/parse outage is never a verified
        # "no driver" result and must not produce an email.
        raise ValueError(
            f"LLM failure ({failure_kind}) must not be rendered as an alert: "
            f"{getattr(outcome, 'failure_reason', '')}"
        )
    # The analyst's explicit ``no_clear_driver`` is authoritative.  A verifier
    # pass can carry bullets, but it must never turn an honest "no clear
    # driver" draft into a fabricated labelled driver.
    analyst_no_clear = (
        bool(getattr(outcome, "no_clear_driver", False)) if outcome is not None else False
    )
    no_clear = (
        outcome is None
        or not bool(getattr(outcome, "ok", False))
        or analyst_no_clear
    )
    withheld = False
    draft = getattr(outcome, "draft", None) if outcome is not None else None
    if not no_clear:
        for text in getattr(outcome, "bullets", ()):
            conflict = direction_conflict(
                str(text),
                instrument=trigger.instrument,
                move_pct=trigger.return_pct,
                display_name=display_name,
                aliases=aliases,
            )
            if conflict is not None:
                # Defence in depth: even if an external caller builds a
                # "passing" outcome, a contradictory bullet never enters the
                # email.  The orchestrator should already have failed it.
                direction_skipped = True
                continue
            citations = _citation_refs(str(text), refs)
            if not citations:
                continue
            try:
                # DriverBullet rejects digits, percentages, prices and clock
                # times: all numbers in an email are code-computed.
                bullets.append(
                    DriverBullet(
                        str(text),
                        citations,
                        timing=_driver_timing(draft, citations),
                    )
                )
            except Exception:  # noqa: BLE001 - a malformed bullet is dropped
                if qualitative_bullet_problem(str(text)):
                    withheld = True
                continue
        if not bullets:
            if withheld and not direction_skipped:
                # A verified pass whose every bullet was numeric.  Reporting
                # "no supported driver" would be false; render the withheld
                # state instead.
                no_clear = False
            else:
                no_clear = True

    background = tuple(
        DataPoint(
            series=point.series,
            value=point.value,
            as_of_utc=point.as_of_utc,
            unit=point.unit,
            source=point.source,
            change=point.change,
        )
        for point in pack.data
    ) if not no_clear else ()

    unknowns = tuple(getattr(draft, "unknowns", ())) if draft is not None and not no_clear else ()
    withheld_state = withheld and not bullets and not direction_skipped
    headlines = tuple(item.title for item in pack.items) if (no_clear or withheld_state) else ()
    driver_label = bullets[0].text if bullets else ""

    payload = AlertInput(
        trigger=trigger,
        recipients=tuple(config.recipients.to),
        sender=config.recipients.sender,
        moves=_move_rows(config, trigger, pack),
        bullets=tuple(bullets),
        background=background,
        unknowns=unknowns,
        headlines=headlines,
        no_clear_driver=no_clear,
        driver_withheld=withheld_state,
        driver_label=driver_label,
        analysis_id=analysis_id,
        currency_note=_pack_currency_note(pack, config),
        fred_notice=_pack_has_fred(pack),
    )
    return render_alert(payload)


def _record_email(
    ctx: CycleContext,
    message: Any,
    *,
    mail_result: Any | None,
    error: str = "",
) -> tuple[int, str]:
    if mail_result is not None:
        message.sent_utc = mail_result.sent_utc or ctx.now
        if mail_result.ok:
            message.status = "sent" if mail_result.status == "sent" else "dry_run"
            message.error = None
        else:
            message.status = "failed"
            message.error = mail_result.error or "mailer reported failure"
    else:
        message.status = "failed"
        message.error = error or "send failed"
    email_id = insert_email(ctx.conn, message, now=ctx.now)
    return email_id, str(message.status)


def _send_alert_cap_notice(ctx: CycleContext, policy: EmailPolicy) -> tuple[bool, str]:
    """Send the one-per-IST-day alert-cap health notice.

    The notice deliberately bypasses :meth:`EmailPolicy.check`: it is the
    operator-visible safety signal, not another alert.  Returns
    ``(sent, error)``; a failure is recorded as a failed email row and reported
    to the caller so the step can surface a health problem.
    """

    notice = policy.build_cap_notice(
        recipients=tuple(ctx.config.recipients.to),
        sender=ctx.config.recipients.sender,
        now_utc=ctx.now,
    )
    notice.sent_utc = ctx.now
    mailer: Mailer | None = ctx.state.get("mailer")
    if mailer is None:
        try:
            mailer = build_mailer(ctx.config, dry_run=ctx.dry_run)
        except Exception as exc:  # noqa: BLE001 - the notice failure is a health fact
            error = f"cap notice mailer unavailable: {type(exc).__name__}: {exc}"
            _record_email(ctx, notice, mail_result=None, error=error)
            return False, error
    try:
        result = mailer.send(notice)
    except Exception as exc:  # noqa: BLE001
        error = f"cap notice send failed: {type(exc).__name__}: {exc}"
        _record_email(ctx, notice, mail_result=None, error=error)
        return False, error
    _record_email(ctx, notice, mail_result=result)
    if not result.ok:
        return False, f"cap notice send failed: {result.error or 'mailer reported failure'}"
    return True, ""



def hook_mailer(ctx: CycleContext) -> StepResult:
    """Render, rate-limit and send/fake-send one alert per analysis outcome."""

    analyses: Mapping[int, dict[str, Any]] = ctx.state.get("analyses", {})
    if not analyses:
        return StepResult.skipped("mailer", "no analyses to email")

    mailer: Mailer | None = ctx.state.get("mailer")
    if mailer is None:
        try:
            mailer = build_mailer(ctx.config, dry_run=ctx.dry_run)
        except Exception as exc:  # noqa: BLE001
            detail = f"mailer unavailable: {type(exc).__name__}: {exc}"
            ctx.logger.error("%s", detail)
            return StepResult.failed("mailer", detail)

    warnings: list[str] = []
    policy = EmailPolicy.from_config(
        ctx.config, ctx.conn, now_utc=ctx.now, warn=warnings.append
    )
    sent = dry_run = suppressed = failed = cap_notices = 0
    errors: list[str] = []

    for trigger_id, entry in analyses.items():
        status = str(entry.get("status", ""))
        # A provider/auth/parse failure is an outage, not a verified "no
        # driver" result: no email for that trigger.
        if status in ("blocked_budget", "blocked_no_data", "failed"):
            continue
        trigger: Trigger = entry["trigger"]
        pack: ContextPack = entry["pack"]
        outcome = entry.get("outcome")
        analysis_id = entry.get("analysis_id")

        decision = policy.check("alert", trigger.instrument, now_utc=ctx.now)
        if not decision.allowed:
            update_trigger_status(ctx.conn, trigger_id, "suppressed")
            suppressed += 1
            ctx.logger.info("alert suppressed for %s: %s", trigger.instrument, decision.reason)
            if decision.cap_notice_due:
                sent, error = _send_alert_cap_notice(ctx, policy)
                if sent:
                    cap_notices += 1
                else:
                    errors.append(f"cap notice: {error}")
                    failed += 1
                    ctx.logger.error("cap notice send failed: %s", error)
            continue

        try:
            message = build_alert_message(
                ctx.config,
                trigger=trigger,
                pack=pack,
                outcome=outcome,
                analysis_id=analysis_id,
            )
        except Exception as exc:  # noqa: BLE001 - a render bug must not kill the cycle
            error = f"trigger {trigger_id}: render failed: {type(exc).__name__}: {exc}"
            errors.append(error)
            failed += 1
            ctx.logger.exception("alert render failed for trigger %s", trigger_id)
            continue

        message.sent_utc = ctx.now
        try:
            result = mailer.send(message)
        except Exception as exc:  # noqa: BLE001 - delivery failure is data, not a crash
            error = f"{type(exc).__name__}: {exc}"
            _record_email(ctx, message, mail_result=None, error=error)
            errors.append(f"trigger {trigger_id}: {error}")
            failed += 1
            ctx.logger.error("alert send failed for trigger %s: %s", trigger_id, error)
            continue

        _record_email(ctx, message, mail_result=result)
        if result.ok:
            if result.status == "sent":
                sent += 1
            else:
                dry_run += 1
        else:
            failed += 1
            errors.append(f"trigger {trigger_id}: {result.error}")

    counts = {
        "outcomes": len(analyses),
        "sent": sent,
        "dry_run": dry_run,
        "suppressed": suppressed,
        "failed": failed,
        "cap_notices": cap_notices,
    }
    detail = (
        f"{sent} sent, {dry_run} dry-run, {suppressed} suppressed, "
        f"{failed} failed, {cap_notices} cap notice(s)"
    )
    ctx.state["mail_counts"] = counts
    if errors:
        return StepResult.failed("mailer", errors[0], detail=detail, counts=counts)
    return StepResult.completed("mailer", detail, counts=counts)


CYCLE_STEPS: tuple[CycleStep, ...] = (
    CycleStep("price_monitor", 2, hook_price_monitor),
    CycleStep("news_collector", 3, hook_news_collector),
    CycleStep("memory_updater", 3, hook_memory_updater),
    CycleStep("data_pollers", 7, hook_data_pollers),
    CycleStep("event_triggers", 7, hook_event_triggers),
    CycleStep("context_assembler", 4, hook_context_assembler),
    CycleStep("analyst_verifier", 5, hook_analyst_verifier),
    CycleStep("mailer", 6, hook_mailer),
)

#: The five-minute event path.  It polls only the official Federal Reserve
#: feeds (not every wire) and skips the structured pollers, so a quiet run is
#: cheap and an FOMC item is handled within minutes.
EVENT_ONLY_STEPS: tuple[CycleStep, ...] = (
    CycleStep("price_monitor", 2, hook_price_monitor),
    CycleStep("fed_watch", 3, hook_fed_watch),
    CycleStep("event_triggers", 7, hook_event_triggers),
    CycleStep("context_assembler", 4, hook_context_assembler),
    CycleStep("analyst_verifier", 5, hook_analyst_verifier),
    CycleStep("mailer", 6, hook_mailer),
)


def run_cycle(
    config: AppConfig,
    conn: sqlite3.Connection,
    *,
    dry_run: bool = False,
    now: str | datetime | None = None,
    logger: Any | None = None,
    price_provider: Any | None = None,
    news_fetcher: Any | None = None,
    news_cache_dir: Any | None = None,
    poller_http: Any | None = None,
    mailer: Mailer | None = None,
    llm_clients: tuple[Any, Any] | None = None,
    memory_transport: Any | None = None,
    event_only: bool = False,
) -> CycleReport:
    """Run every ordered hook once and write exactly one ``run_log`` row.

    Injection arguments are test/replay seams.  Production passes only
    ``config``, ``conn``, ``dry_run`` and ``now``; everything else is built by
    the providers factory.  A step failure is recorded, remaining steps still
    run, and the cycle is marked failed.

    ``event_only=True`` is the five-minute release path: price monitor, the
    three Federal Reserve feeds, event triggers, context, analyst and mailer.
    It skips the full news collector and the structured pollers.
    """

    if not isinstance(event_only, bool):
        raise ValueError("event_only must be a boolean")
    instant = resolve_now(now, field="cycle --now")
    log = logger or get_logger("cycle")
    ctx = CycleContext(config=config, conn=conn, now=instant, dry_run=dry_run, logger=log)
    for key, value in (
        ("price_provider", price_provider),
        ("news_fetcher", news_fetcher),
        ("news_cache_dir", news_cache_dir),
        ("poller_http", poller_http),
        ("mailer", mailer),
        ("llm_clients", llm_clients),
        ("memory_transport", memory_transport),
    ):
        if value is not None:
            ctx.state[key] = value

    with run_log(
        conn,
        "cycle",
        now=instant,
        detail={
            "dry_run": dry_run,
            "steps": [],
            "mode": "event_only" if event_only else "integrated",
        },
        logger_name="cycle",
    ) as entry:
        ctx.state["run_log_id"] = entry.id
        log.info(
            "cycle start dry_run=%s event_only=%s now=%s",
            dry_run,
            event_only,
            instant.isoformat(),
        )
        results: list[StepResult] = []
        for step in EVENT_ONLY_STEPS if event_only else CYCLE_STEPS:
            log.debug("step start %s (phase %s)", step.name, step.phase)
            try:
                result = step.hook(ctx)
                if not isinstance(result, StepResult):
                    raise TypeError(
                        f"hook {step.name} returned {type(result).__name__}, expected StepResult"
                    )
                if result.name != step.name:
                    result = StepResult(
                        name=step.name,
                        status=result.status,
                        detail=result.detail,
                        counts=result.counts,
                        error=result.error,
                    )
            except Exception as exc:  # noqa: BLE001 - one bad step must not hide others
                log.exception("step failed %s", step.name)
                result = StepResult.failed(step.name, f"{type(exc).__name__}: {exc}")
            results.append(result)
            entry.add("steps", [item.to_dict() for item in results])
            log.debug("step done %s status=%s", result.name, result.status)

        report_ok = all(result.ok for result in results)
        if not report_ok:
            entry.mark_failed("one or more cycle steps failed")
        entry.update(
            {
                "dry_run": dry_run,
                "executed": sum(1 for item in results if item.status == "ok"),
                "skipped": sum(1 for item in results if item.status == "skipped"),
                "failed": sum(1 for item in results if item.status == "failed"),
                "step_count": len(results),
                "health_problems": list(ctx.state.get("health_problems", [])),
            }
        )
    report = CycleReport(
        started_utc=entry.started_utc,
        finished_utc=entry.finished_utc or instant,
        dry_run=dry_run,
        steps=tuple(results),
        run_log_id=entry.id,
        ok=report_ok,
    )
    log.info(report.summary())
    return report


__all__ = [
    "CYCLE_STEPS",
    "EVENT_ONLY_STEPS",
    "SPEND_CAP_MARKER",
    "SPEND_CAP_SUBJECT",
    "CycleContext",
    "CycleHook",
    "CycleReport",
    "CycleStep",
    "StepResult",
    "build_alert_message",
    "hook_analyst_verifier",
    "hook_context_assembler",
    "hook_data_pollers",
    "hook_event_triggers",
    "hook_fed_watch",
    "hook_mailer",
    "hook_news_collector",
    "hook_price_monitor",
    "run_cycle",
]
