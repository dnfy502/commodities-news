"""Price monitoring, MCX sessions, the continuous series and the trigger rule.

Public entry point::

    from commodities.prices import run_price_monitor, PriceMonitorResult

Everything here is standard library and offline-testable.  The live Kite
client lives in :mod:`commodities.prices.kite`; the adapter that satisfies the
provider protocol lives in :mod:`commodities.providers.prices`.
"""

from __future__ import annotations

from .kite import (
    KiteAPIError,
    KiteAuthError,
    KiteClient,
    KiteError,
    KiteParseError,
    KiteProtocolError,
    RateLimited,
    TokenException,
    TokenExpired,
    Unreachable,
)
from .monitor import PriceMonitorResult, run_price_monitor
from .series import (
    ReturnWindow,
    continuous_series,
    merge_bars,
    prepare_bars,
    rolling_return,
    session_breaks,
)
from .sessions import (
    DEFAULT_SESSION,
    expected_bar_gap,
    is_market_open,
    same_session,
    session_bounds_utc,
    session_for_instant,
    trading_date_ist,
)
from .triggers import (
    DetectedTrigger,
    ThresholdResult,
    compute_threshold,
    detect_triggers,
    in_cooldown,
    threshold_from_values,
    trailing_windows,
)

__all__ = [
    "DEFAULT_SESSION",
    "DetectedTrigger",
    "KiteAPIError",
    "KiteAuthError",
    "KiteClient",
    "KiteError",
    "KiteParseError",
    "KiteProtocolError",
    "PriceMonitorResult",
    "RateLimited",
    "ReturnWindow",
    "ThresholdResult",
    "TokenException",
    "TokenExpired",
    "Unreachable",
    "compute_threshold",
    "continuous_series",
    "detect_triggers",
    "expected_bar_gap",
    "in_cooldown",
    "is_market_open",
    "merge_bars",
    "prepare_bars",
    "rolling_return",
    "run_price_monitor",
    "same_session",
    "session_breaks",
    "session_bounds_utc",
    "session_for_instant",
    "threshold_from_values",
    "trading_date_ist",
    "trailing_windows",
]
