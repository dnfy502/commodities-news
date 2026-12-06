"""Price monitor: fetch bars, persist ticks, detect and write price triggers.

This is the build-order step 2 component.  It owns the operational sequence,
not the maths (see :mod:`commodities.prices.series` and
:mod:`commodities.prices.triggers`):

1. resolve the provider (Kite in live mode, an injected provider in tests and
   replay);
2. for each open instrument, fetch 5-minute bars since the last stored tick
   minus a small overlap (and a longer backfill only on the very first run);
3. persist each bar's close as a tick in ``price_ticks`` using
   ``source="kite:<tradingsymbol>"`` (or the replay provider's source);
4. merge stored ticks with the new bars and detect at most one qualifying move
   per instrument;
5. insert qualifying triggers as ``status='pending'`` unless this is a dry run.

Failure policy: a provider or network failure never raises out of
``run_price_monitor``.  It returns ``status="failed"`` with a short detail and
``errors`` so the cycle and heartbeat can report an outage.  A dry run reads
and computes but writes nothing.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping

from ..config import AppConfig, InstrumentConfig
from ..db import insert_price_ticks, insert_trigger
from ..logging_setup import get_logger
from ..models import Bar, Tick
from ..timeutil import parse_utc, resolve_now, to_utc_iso
from .series import merge_bars, prepare_bars, synthetic_bar
from .sessions import is_market_open
from .triggers import DetectedTrigger, detect_triggers

DEFAULT_OVERLAP_MINUTES = 60
DEFAULT_INITIAL_LOOKBACK_DAYS = 30
DEFAULT_CANDIDATE_LOOKBACK_MINUTES = 90
DEFAULT_INTERVAL_MINUTES = 5


@dataclass(frozen=True, slots=True)
class PriceMonitorResult:
    """Outcome of one price-monitor run.

    ``ticks_written`` and ``triggers_created`` are actual database rows.  In a
    dry run both stay zero; ``would_write_ticks`` and
    ``would_create_triggers`` carry the counts the run would have written.
    ``triggers`` carries the detected moves themselves for logging/CLI output.
    """

    status: str
    detail: str
    ticks_written: int
    triggers_created: int
    instruments: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    would_write_ticks: int = 0
    would_create_triggers: int = 0
    triggers: tuple[dict[str, Any], ...] = ()
    dry_run: bool = False

    @property
    def ok(self) -> bool:
        return self.status != "failed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "detail": self.detail,
            "ticks_written": self.ticks_written,
            "triggers_created": self.triggers_created,
            "instruments": list(self.instruments),
            "errors": list(self.errors),
            "would_write_ticks": self.would_write_ticks,
            "would_create_triggers": self.would_create_triggers,
            "triggers": [dict(trigger) for trigger in self.triggers],
            "dry_run": self.dry_run,
        }


def _last_tick_utc(conn: sqlite3.Connection, instrument: str) -> datetime | None:
    row = conn.execute(
        "SELECT MAX(ts_utc) AS ts FROM price_ticks WHERE instrument = ?",
        (instrument,),
    ).fetchone()
    if row is None or row["ts"] is None:
        return None
    try:
        return parse_utc(str(row["ts"]), field="price_ticks.ts_utc")
    except (TypeError, ValueError):
        return None


def _stored_bars(
    conn: sqlite3.Connection,
    instrument: str,
    since: datetime,
) -> list[Bar]:
    rows = conn.execute(
        """
        SELECT ts_utc, price, source FROM price_ticks
        WHERE instrument = ? AND ts_utc >= ?
        ORDER BY ts_utc, source
        """,
        (instrument, to_utc_iso(since)),
    ).fetchall()
    bars: list[Bar] = []
    for row in rows:
        try:
            price = float(row["price"])
            if price <= 0:
                continue
            bars.append(
                synthetic_bar(
                    instrument,
                    parse_utc(str(row["ts_utc"]), field="price_ticks.ts_utc"),
                    price,
                    source=str(row["source"]),
                )
            )
        except (TypeError, ValueError):
            continue
    return bars


def _existing_tick_keys(
    conn: sqlite3.Connection,
    instrument: str,
    since: datetime,
) -> set[tuple[str, str]]:
    rows = conn.execute(
        "SELECT ts_utc, source FROM price_ticks WHERE instrument = ? AND ts_utc >= ?",
        (instrument, to_utc_iso(since)),
    ).fetchall()
    return {(str(row["ts_utc"]), str(row["source"])) for row in rows}


def _trigger_already_exists(conn: sqlite3.Connection, detected: DetectedTrigger) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM triggers
        WHERE instrument = ? AND kind = 'price'
          AND window_start_utc = ? AND window_end_utc = ?
        LIMIT 1
        """,
        (
            detected.instrument,
            to_utc_iso(detected.window_start_utc),
            to_utc_iso(detected.window_end_utc),
        ),
    ).fetchone()
    return row is not None


def _build_provider(
    config: AppConfig,
    *,
    now: datetime,
    env: Mapping[str, str] | None,
    logger: Any,
):
    from ..providers.prices import KiteProvider, PriceProviderError

    values = os.environ if env is None else env
    missing = [
        name
        for name in ("KITE_API_KEY", "KITE_ACCESS_TOKEN")
        if not (values.get(name) or "").strip()
    ]
    if missing:
        raise PriceProviderError(
            "Kite price provider needs "
            + " and ".join(missing)
            + " in the environment; run the daily Kite login job, or inject an offline "
            "provider for replay. Values are never printed."
        )
    return KiteProvider.from_config(config, env=values, logger=logger, clock=lambda: now)


def _provider_bars(
    provider: Any,
    instrument: str,
    start: datetime,
    end: datetime,
    interval_minutes: int,
) -> list[Bar]:
    """Use the richer per-contract API when available, else the protocol."""

    if hasattr(provider, "bars_by_contract"):
        grouped = provider.bars_by_contract(
            instrument,
            start_utc=start,
            end_utc=end,
            interval_minutes=interval_minutes,
        )
        fetched: list[Bar] = []
        for source_bars in grouped.values():
            fetched.extend(source_bars)
        return fetched
    return list(provider.bars(instrument, start, end, interval_minutes))


def run_price_monitor(
    config: AppConfig,
    conn: sqlite3.Connection,
    *,
    now: datetime | str | None = None,
    dry_run: bool = False,
    logger: Any | None = None,
    provider: Any | None = None,
    env: Mapping[str, str] | None = None,
    overlap_minutes: int | None = None,
    initial_lookback_days: int | None = None,
    initial_lookback_start: datetime | None = None,
    candidate_start_utc: datetime | None = None,
    candidate_lookback_minutes: int = DEFAULT_CANDIDATE_LOOKBACK_MINUTES,
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES,
    include_usdinr: bool = True,
    include_volume_for_roll: bool = True,
) -> PriceMonitorResult:
    """Run one price-monitor pass.

    ``initial_lookback_start`` and ``candidate_start_utc`` are for the offline
    replay: they fetch and evaluate the whole synthetic fixture instead of the
    operational "since the last tick" window.  They never widen a live run's
    trigger lookback beyond ``candidate_lookback_minutes``.
    """

    instant = resolve_now(now, field="price monitor --now")
    log = logger or get_logger("price_monitor")
    enabled: list[InstrumentConfig] = [
        instrument for instrument in config.instruments.values() if instrument.enabled
    ]
    if not enabled:
        return PriceMonitorResult(
            status="skipped",
            detail="no enabled instruments in config",
            ticks_written=0,
            triggers_created=0,
        )

    open_instruments = [instrument for instrument in enabled if is_market_open(instant, instrument)]
    if not open_instruments:
        return PriceMonitorResult(
            status="skipped",
            detail=f"market closed at {to_utc_iso(instant)} for every enabled instrument",
            ticks_written=0,
            triggers_created=0,
            instruments=tuple(instrument.name for instrument in enabled),
        )

    errors: list[str] = []
    if provider is None:
        try:
            provider = _build_provider(config, now=instant, env=env, logger=log)
        except Exception as exc:  # noqa: BLE001 - recoverable operational failure
            message = f"{type(exc).__name__}: {exc}"
            log.error("price monitor provider unavailable: %s", message)
            return PriceMonitorResult(
                status="failed",
                detail="price provider unavailable: " + message,
                ticks_written=0,
                triggers_created=0,
                instruments=tuple(instrument.name for instrument in open_instruments),
                errors=(message,),
                dry_run=dry_run,
            )

    if include_volume_for_roll and hasattr(provider, "refresh_contracts"):
        try:
            resolutions = provider.refresh_contracts(instant, include_volume=True)
            if isinstance(resolutions, Mapping):
                stale = sorted(
                    slug
                    for slug, resolution in resolutions.items()
                    if getattr(resolution, "dump_source", "") == "stale_cache"
                )
                if stale:
                    log.warning(
                        "instrument dump came from a stale cache for: %s",
                        ", ".join(stale),
                    )
        except Exception as exc:  # noqa: BLE001 - report, never raise
            message = f"contract refresh failed: {type(exc).__name__}: {exc}"
            log.error("%s", message)
            return PriceMonitorResult(
                status="failed",
                detail=message,
                ticks_written=0,
                triggers_created=0,
                instruments=tuple(instrument.name for instrument in open_instruments),
                errors=(message,),
                dry_run=dry_run,
            )

    limits = config.limits
    # Config owns the operational backfill/overlap; explicit arguments win for
    # replay and tests.
    overlap = (
        int(config.prices.overlap_minutes)
        if overlap_minutes is None
        else int(overlap_minutes)
    )
    lookback_days = (
        int(config.prices.initial_lookback_days)
        if initial_lookback_days is None
        else int(initial_lookback_days)
    )
    sigma_since = instant - timedelta(days=max(30, int(limits.sigma_lookback_days) * 2))
    bars_by_instrument: dict[str, list[Bar]] = {}
    candidate_starts: dict[str, datetime] = {}
    ticks_written = 0
    would_write_ticks = 0
    attempted: list[str] = []

    for instrument_cfg in open_instruments:
        slug = instrument_cfg.name
        attempted.append(slug)
        last_tick = _last_tick_utc(conn, slug)
        if last_tick is not None:
            fetch_start = max(last_tick - timedelta(minutes=max(0, overlap)), sigma_since)
            candidate_start = last_tick - timedelta(minutes=max(0, overlap))
        else:
            fetch_start = initial_lookback_start or (instant - timedelta(days=max(1, lookback_days)))
            fetch_start = max(fetch_start, sigma_since)
            candidate_start = instant - timedelta(minutes=max(1, candidate_lookback_minutes))
        if candidate_start_utc is not None:
            candidate_start = candidate_start_utc
        candidate_starts[slug] = candidate_start
        if fetch_start >= instant:
            fetch_start = instant - timedelta(minutes=interval_minutes)

        try:
            fetched = _provider_bars(provider, slug, fetch_start, instant, interval_minutes)
        except Exception as exc:  # noqa: BLE001 - one instrument must not kill the run
            message = f"{slug}: {type(exc).__name__}: {exc}"
            errors.append(message)
            log.error("price fetch failed %s", message)
            continue

        fetched = [
            bar
            for bar in prepare_bars(fetched, instrument_cfg)
            if bar.ts_utc + timedelta(minutes=interval_minutes) <= instant
        ]
        ticks: list[Tick] = []
        for bar in fetched:
            try:
                ticks.append(bar.to_tick())
            except (TypeError, ValueError) as exc:
                message = f"{slug}: invalid bar skipped: {exc}"
                errors.append(message)
                log.error("%s", message)

        if dry_run:
            existing = _existing_tick_keys(conn, slug, fetch_start)
            would_write_ticks += sum(
                1
                for tick in ticks
                if (to_utc_iso(tick.ts_utc), tick.source) not in existing
            )
        elif ticks:
            try:
                ticks_written += insert_price_ticks(conn, ticks, now=instant)
            except (sqlite3.Error, TypeError, ValueError) as exc:
                message = f"{slug}: tick insert failed: {exc}"
                errors.append(message)
                log.error("%s", message)

        stored = _stored_bars(conn, slug, sigma_since)
        bars_by_instrument[slug] = merge_bars([*stored, *fetched])

    if include_usdinr and hasattr(provider, "quote_usdinr"):
        try:
            usdinr = provider.quote_usdinr()
            if usdinr is not None:
                if dry_run:
                    existing = _existing_tick_keys(conn, "usdinr", usdinr.ts_utc)
                    if (to_utc_iso(usdinr.ts_utc), usdinr.source) not in existing:
                        would_write_ticks += 1
                else:
                    ticks_written += insert_price_ticks(conn, [usdinr], now=instant)
        except Exception as exc:  # noqa: BLE001 - USD/INR is context only
            log.debug("USD/INR quote skipped: %s", type(exc).__name__)

    try:
        detected = detect_triggers(
            config,
            conn,
            now=instant,
            bars_by_instrument=bars_by_instrument,
            candidate_start_by_instrument=candidate_starts,
        )
    except Exception as exc:  # noqa: BLE001 - detection failure is recoverable
        message = f"trigger detection failed: {type(exc).__name__}: {exc}"
        errors.append(message)
        log.error("%s", message)
        detected = []

    triggers_created = 0
    would_create_triggers = sum(
        1 for trigger in detected if not _trigger_already_exists(conn, trigger)
    )
    for trigger in detected:
        if dry_run:
            continue
        if _trigger_already_exists(conn, trigger):
            continue
        try:
            insert_trigger(conn, trigger.to_trigger(), now=instant)
            triggers_created += 1
        except (sqlite3.Error, TypeError, ValueError) as exc:
            message = f"{trigger.instrument}: trigger insert failed: {exc}"
            errors.append(message)
            log.error("%s", message)

    if dry_run:
        detail = (
            f"dry-run: would write {would_write_ticks} ticks and create "
            f"{would_create_triggers} trigger(s) across {len(attempted)} instrument(s)"
        )
    else:
        detail = (
            f"wrote {ticks_written} ticks and created {triggers_created} trigger(s) "
            f"across {len(attempted)} instrument(s)"
        )
    if errors:
        detail += f"; {len(errors)} error(s): {errors[0]}"

    status = "failed" if errors else "ok"
    result = PriceMonitorResult(
        status=status,
        detail=detail,
        ticks_written=ticks_written,
        triggers_created=triggers_created,
        instruments=tuple(attempted),
        errors=tuple(errors),
        would_write_ticks=would_write_ticks,
        would_create_triggers=would_create_triggers,
        triggers=tuple(trigger.to_dict() for trigger in detected),
        dry_run=dry_run,
    )
    (log.error if status == "failed" else log.info)("price monitor: %s", detail)
    return result


__all__ = [
    "DEFAULT_CANDIDATE_LOOKBACK_MINUTES",
    "DEFAULT_INITIAL_LOOKBACK_DAYS",
    "DEFAULT_INTERVAL_MINUTES",
    "DEFAULT_OVERLAP_MINUTES",
    "PriceMonitorResult",
    "run_price_monitor",
]
