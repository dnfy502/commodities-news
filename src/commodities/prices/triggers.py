"""The price-trigger rule: floor versus trailing volatility, plus cooldowns.

A move qualifies when its absolute 30-minute return is at least

    max(per-instrument floor, sigma_multiplier * stdev(30-minute returns))

where the standard deviation is the **sample** standard deviation (``n-1``)
over the trailing ``sigma_lookback_days`` trading days.  The floor is the
starting value from the spec; the sigma term adapts to regimes.  With too
little history the code uses the floor explicitly and says so, rather than
inventing a volatility estimate from one day.

Suppression, in order:

* the market is closed at ``now``;
* the newest bar is older than ``stale_tick_minutes``;
* the window crosses a session break or a contract roll (the series builder
  already prevents both, and this is the second check);
* a price trigger for the instrument exists inside ``cooldown_minutes``.

Cooldown reads ``triggers.created_at``.  It deliberately does not inspect
``emails.subject``: delivery is a separate concern, and text matching would be
brittle.
"""

from __future__ import annotations

import sqlite3
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence

from ..config import AppConfig, InstrumentConfig
from ..models import Bar, Trigger
from ..timeutil import ensure_utc, parse_utc, to_ist, to_utc_iso, utc_now
from .series import ReturnWindow, prepare_bars, rolling_return
from .sessions import (
    is_market_open,
    minutes_since_session_start,
    same_session,
)

DEFAULT_SIGMA_MULTIPLIER = 3.0
DEFAULT_SIGMA_LOOKBACK_DAYS = 20
DEFAULT_MIN_SAMPLES = 30
DEFAULT_MIN_DAYS = 2
DEFAULT_COOLDOWN_MINUTES = 60
DEFAULT_CANDIDATE_LOOKBACK_MINUTES = 90
#: No opening-print skip by default.  SPEC only forbids closed/stale/gap
#: windows; suppressing the first five minutes silently lost a genuine
#: 09:00-09:30 move.  Callers may still pass an explicit skip.
DEFAULT_SKIP_SESSION_OPEN_MINUTES = 0


# ---------------------------------------------------------------------------
# Threshold
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ThresholdResult:
    """The chosen threshold and enough detail to explain the choice."""

    threshold_pct: float
    floor_pct: float
    sigma_pct: float | None
    sigma_threshold_pct: float | None
    sample_count: int
    trading_days: int
    lookback_days: int
    sigma_multiplier: float
    source: str  # "sigma" | "floor" | "floor_cold_start"
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "threshold_pct": self.threshold_pct,
            "floor_pct": self.floor_pct,
            "sigma_pct": self.sigma_pct,
            "sigma_threshold_pct": self.sigma_threshold_pct,
            "sample_count": self.sample_count,
            "trading_days": self.trading_days,
            "lookback_days": self.lookback_days,
            "sigma_multiplier": self.sigma_multiplier,
            "source": self.source,
            "detail": self.detail,
        }


def trailing_windows(
    windows: Sequence[ReturnWindow],
    *,
    as_of: datetime,
    lookback_days: int,
) -> list[ReturnWindow]:
    """Keep returns ending on the most recent ``lookback_days`` trading dates.

    Trading dates are distinct IST dates seen in ``windows``; weekends and
    holidays are naturally absent.  Windows ending after ``as_of`` are
    ignored so a clock override cannot leak future bars into the estimate.
    """

    instant = ensure_utc(as_of, field="as_of")
    usable = [window for window in windows if window.end_utc <= instant]
    if lookback_days <= 0:
        return []
    dates = sorted({to_ist(window.end_utc).date() for window in usable}, reverse=True)
    keep = set(dates[:lookback_days])
    return [window for window in usable if to_ist(window.end_utc).date() in keep]


def threshold_from_values(
    values: Sequence[float],
    *,
    floor_pct: float,
    sigma_multiplier: float = DEFAULT_SIGMA_MULTIPLIER,
    lookback_days: int = DEFAULT_SIGMA_LOOKBACK_DAYS,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    min_days: int = DEFAULT_MIN_DAYS,
    trading_days: int | None = None,
) -> ThresholdResult:
    """Choose the floor or ``sigma_multiplier * sample stdev``.

    ``values`` are percentage returns (``1.56`` is 1.56%, not 0.0156).
    ``trading_days`` must be supplied for the sigma path: without it the
    number of distinct trading days is unknown, so the code falls back to the
    floor rather than inventing a multi-day estimate.  ``compute_threshold``
    supplies it from the return timestamps.
    """

    floor = float(floor_pct)
    if floor <= 0:
        raise ValueError("floor_pct must be positive")
    sample_count = len(values)
    days = trading_days if trading_days is not None else min(sample_count, 1)
    required_days = max(2, min_days)
    enough = sample_count >= max(2, min_samples) and days >= required_days

    if not enough:
        sample_word = "sample" if sample_count == 1 else "samples"
        reason = (
            f"insufficient history ({sample_count} {sample_word} over {days} trading day"
            f"{'' if days == 1 else 's'}; need {max(2, min_samples)} samples over "
            f"{required_days}+ days); floor {floor:.2f}% used"
        )
        return ThresholdResult(
            threshold_pct=floor,
            floor_pct=floor,
            sigma_pct=None,
            sigma_threshold_pct=None,
            sample_count=sample_count,
            trading_days=days,
            lookback_days=lookback_days,
            sigma_multiplier=sigma_multiplier,
            source="floor_cold_start",
            detail=reason,
        )

    sigma = statistics.stdev(values)
    sigma_threshold = sigma_multiplier * sigma
    if sigma_threshold >= floor:
        return ThresholdResult(
            threshold_pct=sigma_threshold,
            floor_pct=floor,
            sigma_pct=sigma,
            sigma_threshold_pct=sigma_threshold,
            sample_count=sample_count,
            trading_days=days,
            lookback_days=lookback_days,
            sigma_multiplier=sigma_multiplier,
            source="sigma",
            detail=(
                f"{sigma_multiplier:.2f} x sigma {sigma:.3f}% = {sigma_threshold:.3f}% "
                f"over {sample_count} samples/{days} trading days; above floor {floor:.2f}%"
            ),
        )
    return ThresholdResult(
        threshold_pct=floor,
        floor_pct=floor,
        sigma_pct=sigma,
        sigma_threshold_pct=sigma_threshold,
        sample_count=sample_count,
        trading_days=days,
        lookback_days=lookback_days,
        sigma_multiplier=sigma_multiplier,
        source="floor",
        detail=(
            f"{sigma_multiplier:.2f} x sigma {sigma:.3f}% = {sigma_threshold:.3f}%, "
            f"below floor {floor:.2f}%; floor wins"
        ),
    )


def compute_threshold(
    windows: Sequence[ReturnWindow],
    *,
    floor_pct: float,
    sigma_multiplier: float = DEFAULT_SIGMA_MULTIPLIER,
    lookback_days: int = DEFAULT_SIGMA_LOOKBACK_DAYS,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    min_days: int = DEFAULT_MIN_DAYS,
    as_of: datetime | None = None,
) -> ThresholdResult:
    """Threshold from rolling returns, restricted to the trailing lookback."""

    if as_of is None:
        as_of = max((window.end_utc for window in windows), default=utc_now())
    selected = trailing_windows(windows, as_of=as_of, lookback_days=lookback_days)
    values = [window.return_pct for window in selected]
    days = len({to_ist(window.end_utc).date() for window in selected})
    return threshold_from_values(
        values,
        floor_pct=floor_pct,
        sigma_multiplier=sigma_multiplier,
        lookback_days=lookback_days,
        min_samples=min_samples,
        min_days=min_days,
        trading_days=days,
    )


# ---------------------------------------------------------------------------
# Cooldown
# ---------------------------------------------------------------------------


def last_price_trigger_utc(
    conn: sqlite3.Connection,
    instrument: str,
) -> datetime | None:
    """Newest ``triggers.created_at`` for a price trigger, or ``None``."""

    row = conn.execute(
        """
        SELECT created_at FROM triggers
        WHERE instrument = ? AND kind = 'price'
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        (instrument,),
    ).fetchone()
    if row is None:
        return None
    try:
        return parse_utc(str(row["created_at"]), field="triggers.created_at")
    except (KeyError, TypeError, ValueError):
        return None


def in_cooldown(
    conn: sqlite3.Connection,
    instrument: str,
    now: datetime,
    cooldown_minutes: int,
) -> datetime | None:
    """Return the blocking trigger time when inside the cooldown window."""

    if cooldown_minutes <= 0:
        return None
    instant = ensure_utc(now, field="now")
    previous = last_price_trigger_utc(conn, instrument)
    if previous is None:
        return None
    if instant - previous < timedelta(minutes=cooldown_minutes):
        return previous
    return None


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DetectedTrigger:
    """One qualifying move, ready to become a ``triggers`` row."""

    instrument: str
    window_start_utc: datetime
    window_end_utc: datetime
    return_pct: float
    threshold_used: float
    source: str
    threshold: ThresholdResult

    def to_trigger(self) -> Trigger:
        return Trigger(
            instrument=self.instrument,
            kind="price",
            window_start_utc=self.window_start_utc,
            window_end_utc=self.window_end_utc,
            return_pct=self.return_pct,
            threshold_used=self.threshold_used,
            status="pending",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument": self.instrument,
            "window_start_utc": to_utc_iso(self.window_start_utc),
            "window_end_utc": to_utc_iso(self.window_end_utc),
            "return_pct": self.return_pct,
            "threshold_used": self.threshold_used,
            "source": self.source,
            "threshold_source": self.threshold.source,
            "threshold_detail": self.threshold.detail,
        }


def _default_candidate_start(now: datetime) -> datetime:
    return now - timedelta(minutes=DEFAULT_CANDIDATE_LOOKBACK_MINUTES)


def detect_for_instrument(
    instrument_cfg: InstrumentConfig,
    bars: Sequence[Bar],
    *,
    now: datetime,
    candidate_start_utc: datetime | None = None,
    stale_tick_minutes: int = 15,
    sigma_multiplier: float = DEFAULT_SIGMA_MULTIPLIER,
    sigma_lookback_days: int = DEFAULT_SIGMA_LOOKBACK_DAYS,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    min_days: int = DEFAULT_MIN_DAYS,
    interval_minutes: int = 5,
    skip_session_open_minutes: int = DEFAULT_SKIP_SESSION_OPEN_MINUTES,
) -> DetectedTrigger | None:
    """Largest qualifying move for one instrument, or ``None``.

    This is the pure part: it does not read or write SQLite.  The caller adds
    the cooldown check.
    """

    instant = ensure_utc(now, field="now")
    if not is_market_open(instant, instrument_cfg):
        return None

    prepared = prepare_bars(bars, instrument_cfg)
    if not prepared:
        return None
    newest = max(bar.ts_utc for bar in prepared)
    if instant - newest > timedelta(minutes=stale_tick_minutes):
        return None

    windows = rolling_return(
        prepared,
        minutes=30,
        instrument_cfg=instrument_cfg,
        interval_minutes=interval_minutes,
    )
    if not windows:
        return None

    threshold = compute_threshold(
        windows,
        floor_pct=instrument_cfg.floor_pct,
        sigma_multiplier=sigma_multiplier,
        lookback_days=sigma_lookback_days,
        min_samples=min_samples,
        min_days=min_days,
        as_of=instant,
    )

    start_floor = (
        ensure_utc(candidate_start_utc, field="candidate_start_utc")
        if candidate_start_utc is not None
        else _default_candidate_start(instant)
    )
    candidates: list[ReturnWindow] = []
    for window in windows:
        if window.end_utc < start_floor or window.end_utc > instant:
            continue
        if not same_session(window.start_utc, window.end_utc, instrument_cfg):
            continue
        elapsed = minutes_since_session_start(window.start_utc, instrument_cfg)
        if elapsed is None or elapsed < skip_session_open_minutes:
            continue
        if abs(window.return_pct) >= threshold.threshold_pct:
            candidates.append(window)

    if not candidates:
        return None
    best = max(candidates, key=lambda window: (abs(window.return_pct), window.end_utc))
    return DetectedTrigger(
        instrument=instrument_cfg.name,
        window_start_utc=best.start_utc,
        window_end_utc=best.end_utc,
        return_pct=best.return_pct,
        threshold_used=threshold.threshold_pct,
        source=best.source,
        threshold=threshold,
    )


def detect_triggers(
    config: AppConfig,
    conn: sqlite3.Connection,
    *,
    now: datetime,
    bars_by_instrument: Mapping[str, Sequence[Bar]],
    candidate_start_utc: datetime | None = None,
    candidate_start_by_instrument: Mapping[str, datetime] | None = None,
    stale_tick_minutes: int | None = None,
    sigma_multiplier: float | None = None,
    sigma_lookback_days: int | None = None,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    min_days: int = DEFAULT_MIN_DAYS,
    interval_minutes: int = 5,
    skip_session_open_minutes: int = DEFAULT_SKIP_SESSION_OPEN_MINUTES,
) -> list[DetectedTrigger]:
    """Detect at most one trigger per instrument for this run.

    Limits come from ``config.limits`` unless overridden.  Instruments that
    are disabled, closed, stale, inside cooldown, or have no qualifying window
    are omitted.  The returned list is in config order.
    """

    instant = ensure_utc(now, field="now")
    limits = config.limits
    stale_minutes = int(
        limits.stale_tick_minutes if stale_tick_minutes is None else stale_tick_minutes
    )
    multiplier = float(
        limits.trigger_sigma_multiplier if sigma_multiplier is None else sigma_multiplier
    )
    lookback_days = int(limits.sigma_lookback_days if sigma_lookback_days is None else sigma_lookback_days)
    starts = {
        name: ensure_utc(value, field=f"candidate_start_by_instrument[{name}]")
        for name, value in (candidate_start_by_instrument or {}).items()
    }
    if candidate_start_utc is not None:
        candidate_start_utc = ensure_utc(candidate_start_utc, field="candidate_start_utc")

    detected: list[DetectedTrigger] = []
    for instrument_cfg in config.instruments.values():
        if not instrument_cfg.enabled:
            continue
        if not is_market_open(instant, instrument_cfg):
            continue
        bars = bars_by_instrument.get(instrument_cfg.name, ())
        candidate_start = starts.get(instrument_cfg.name, candidate_start_utc)
        trigger = detect_for_instrument(
            instrument_cfg,
            bars,
            now=instant,
            candidate_start_utc=candidate_start,
            stale_tick_minutes=stale_minutes,
            sigma_multiplier=multiplier,
            sigma_lookback_days=lookback_days,
            min_samples=min_samples,
            min_days=min_days,
            interval_minutes=interval_minutes,
            skip_session_open_minutes=skip_session_open_minutes,
        )
        if trigger is None:
            continue
        if in_cooldown(conn, instrument_cfg.name, instant, instrument_cfg.cooldown_minutes):
            continue
        detected.append(trigger)
    return detected


__all__ = [
    "DEFAULT_CANDIDATE_LOOKBACK_MINUTES",
    "DEFAULT_COOLDOWN_MINUTES",
    "DEFAULT_MIN_DAYS",
    "DEFAULT_MIN_SAMPLES",
    "DEFAULT_SIGMA_LOOKBACK_DAYS",
    "DEFAULT_SIGMA_MULTIPLIER",
    "DEFAULT_SKIP_SESSION_OPEN_MINUTES",
    "DetectedTrigger",
    "ThresholdResult",
    "compute_threshold",
    "detect_for_instrument",
    "detect_triggers",
    "in_cooldown",
    "last_price_trigger_utc",
    "threshold_from_values",
    "trailing_windows",
]
