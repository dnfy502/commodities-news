"""Command line for the price monitor.

Three offline/mostly-offline modes::

    python -m commodities.prices --replay fixtures/prices --write /tmp/price.db
    python -m commodities.prices --check-kite
    python -m commodities.prices --calibrate --days 20 --db var/commodities.db

``--replay`` is the end-to-end acceptance path: it reads the synthetic CSV
fixtures, treats their UTC timestamps as a full-day synthetic session (they do
not correspond to real MCX hours), writes ticks and triggers to ``--write``
(or an in-memory database) and prints a JSON summary.

``--check-kite`` downloads/parses the public MCX instrument dump and prints the
resolved front and next months.  It needs no API key.  If this host's network
blocks Kite it fails clearly with the classified error.

``--calibrate`` reads stored ticks and prints, per instrument, the 30-minute
return distribution, the floor, the sigma threshold and how many stored
windows would have triggered.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Sequence

from ..config import AppConfig, ConfigError, SessionConfig, config_root, load_config
from ..db import SchemaError, init_db, open_initialized
from ..providers.prices import CsvReplayProvider
from ..timeutil import parse_utc, resolve_now, to_ist, to_utc_iso, utc_now
from .kite import (
    MCX,
    KiteClient,
    KiteError,
    decide_front_month,
    filter_contracts,
    underlying_for,
)
from .monitor import run_price_monitor
from .series import rolling_return, synthetic_bar
from .triggers import threshold_from_values, trailing_windows

_REPLAY_SESSION = SessionConfig(start="00:00", end="00:00", timezone="UTC")
_FOUR_SLUGS = ("gold", "silver", "copper", "crude")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="commodities.prices",
        description="Price monitor: MCX sessions, Kite bars, rolling returns and triggers.",
    )
    parser.add_argument("--config", metavar="PATH", help="config YAML (default: auto-discover)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--replay",
        nargs="?",
        const="fixtures/prices",
        metavar="DIR",
        help="offline end-to-end run on CSV fixtures (default: fixtures/prices)",
    )
    mode.add_argument(
        "--check-kite",
        action="store_true",
        help="download/parse the MCX instrument dump and print the four front months",
    )
    mode.add_argument(
        "--calibrate",
        action="store_true",
        help="print 30-minute return distributions from stored ticks",
    )
    parser.add_argument("--write", metavar="PATH", help="SQLite path for --replay (default: in-memory)")
    parser.add_argument("--db", metavar="PATH", help="SQLite path for --calibrate (default: paths.db)")
    parser.add_argument("--now", metavar="ISO8601", help="pin the clock, e.g. 2026-11-10T02:00:00Z")
    parser.add_argument("--days", type=int, default=20, help="trading days for --calibrate (default: 20)")
    parser.add_argument("--cache", metavar="DIR", help="instrument dump cache directory (default: var/cache)")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="use the cached instrument dump without a network refresh (fails if absent)",
    )
    return parser


def _load(config_path: str | None) -> AppConfig:
    return load_config(config_path)


def _json_print(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))


def _error(message: str) -> None:
    print(json.dumps({"status": "failed", "error": message}, ensure_ascii=False), file=sys.stderr)


# ---------------------------------------------------------------------------
# replay
# ---------------------------------------------------------------------------


def _replay_config(config: AppConfig, available: set[str]) -> AppConfig:
    """Give fixture instruments a synthetic full-day UTC session.

    The foundation fixtures span 00:00-18:00 UTC, which is mostly outside MCX
    hours.  They are labelled synthetic and exist to exercise the trigger
    maths, so replay must not silently drop their known move.  The real config
    file is untouched; only the in-memory object changes.
    """

    instruments = {}
    for slug, instrument in config.instruments.items():
        if slug in available:
            instruments[slug] = replace(instrument, session=_REPLAY_SESSION)
        else:
            instruments[slug] = instrument
    return replace(config, instruments=instruments)


def _cmd_replay(args: argparse.Namespace, config: AppConfig) -> int:
    directory = Path(args.replay).expanduser()
    if not directory.is_absolute():
        directory = (config_root(config.config_path) / directory).resolve()
    provider = CsvReplayProvider(directory)
    available = set(provider.available_instruments())
    if not available:
        _error(f"no CSV fixtures found in {directory}")
        return 2
    for slug in config.instruments:
        if slug not in available:
            print(f"warning: no fixture for configured instrument {slug!r}", file=sys.stderr)

    replay_config = _replay_config(config, available)
    fixture_bars = []
    for slug in replay_config.instruments:
        if slug not in available:
            continue
        fixture_bars.extend(provider.bars(slug))
    if not fixture_bars:
        _error(f"fixtures in {directory} produced no bars for configured instruments")
        return 2
    first_ts = min(bar.ts_utc for bar in fixture_bars)
    last_ts = max(bar.ts_utc for bar in fixture_bars)

    if args.now:
        try:
            now = parse_utc(args.now, field="--now")
        except ValueError as exc:
            _error(str(exc))
            return 2
    else:
        # One bar after the last fixture bar so the newest tick is not stale.
        now = last_ts + timedelta(minutes=5)

    db_path: str | Path = ":memory:"
    if args.write:
        db_path = Path(args.write).expanduser().resolve()
    try:
        connection = init_db(db_path)
    except (OSError, sqlite3.Error, SchemaError) as exc:
        _error(f"database {db_path}: {exc}")
        return 2
    try:
        result = run_price_monitor(
            replay_config,
            connection,
            now=now,
            provider=provider,
            initial_lookback_start=first_ts,
            candidate_start_utc=first_ts,
            include_usdinr=False,
            include_volume_for_roll=False,
        )
    finally:
        connection.close()

    payload = {
        "mode": "replay",
        "fixtures": str(directory),
        "db": str(db_path),
        "now": to_utc_iso(now),
        "first_bar_utc": to_utc_iso(first_ts),
        "last_bar_utc": to_utc_iso(last_ts),
    }
    payload.update(result.to_dict())
    _json_print(payload)
    return 0 if result.status != "failed" else 1


# ---------------------------------------------------------------------------
# check-kite
# ---------------------------------------------------------------------------


def _cmd_check_kite(args: argparse.Namespace, config: AppConfig) -> int:
    cache_dir = Path(args.cache) if args.cache else config_root(config.config_path) / "var/cache"
    now = resolve_now(args.now) if args.now else utc_now()
    client = KiteClient(
        clock=lambda: now,
        cache_dir=cache_dir,
        rate_limit=False,
    )
    try:
        if args.offline:
            dump = client.fetch_instruments(MCX, cache_only=True, now=now)
        else:
            dump = client.fetch_instruments(
                MCX,
                force=True,
                allow_stale_cache=False,
                now=now,
            )
    except (KiteError, OSError) as exc:
        _error(f"{type(exc).__name__}: {exc}")
        return 1

    today = to_ist(now).date()
    rows: dict[str, Any] = {}
    all_resolved = True
    for slug, instrument_cfg in config.instruments.items():
        try:
            underlying = underlying_for(instrument_cfg)
        except KiteError as exc:
            rows[slug] = {"error": str(exc)}
            all_resolved = False
            continue
        chain = filter_contracts(dump.instruments, underlying, today=today)
        if not chain:
            rows[slug] = {
                "underlying": underlying,
                "error": f"no live {underlying} FUT contract in dump",
            }
            all_resolved = False
            continue
        front = chain[0]
        decision = decide_front_month(chain, today)
        following = decision.next
        rows[slug] = {
            "underlying": underlying,
            "nearest": front.tradingsymbol,
            "nearest_expiry": front.expiry.isoformat() if front.expiry else None,
            "front": decision.front.tradingsymbol,
            "front_token": decision.front.instrument_token,
            "front_expiry": decision.front.expiry.isoformat() if decision.front.expiry else None,
            "front_reason": decision.reason,
            "next": following.tradingsymbol if following else None,
            "next_expiry": following.expiry.isoformat() if following and following.expiry else None,
            "roll_date": (
                (decision.front.expiry - timedelta(days=3)).isoformat()
                if decision.front.expiry
                else None
            ),
            "nearest_roll_date": (
                (front.expiry - timedelta(days=3)).isoformat() if front.expiry else None
            ),
        }

    payload = {
        "status": "ok" if all_resolved else "failed",
        "source": dump.source,
        "cache": str(dump.path) if dump.path else None,
        "fetched_utc": to_utc_iso(dump.fetched_utc) if dump.fetched_utc else None,
        "warning": dump.warning,
        "today_ist": today.isoformat(),
        "instruments": rows,
    }
    _json_print(payload)
    return 0 if all_resolved else 1


# ---------------------------------------------------------------------------
# calibrate
# ---------------------------------------------------------------------------


def _percentile(values: Sequence[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def _cmd_calibrate(args: argparse.Namespace, config: AppConfig) -> int:
    if args.days < 1:
        _error("--days must be at least 1")
        return 2
    db_path = Path(args.db).expanduser() if args.db else config.paths.db
    if not db_path.exists():
        _error(f"database not found: {db_path}. Run the price monitor first.")
        return 2
    as_of = resolve_now(args.now) if args.now else utc_now()
    since = as_of - timedelta(days=max(args.days * 3, 30))
    try:
        connection = open_initialized(db_path)
    except (OSError, sqlite3.Error, SchemaError) as exc:
        _error(f"database {db_path}: {exc}")
        return 2
    try:
        rows = connection.execute(
            """
            SELECT instrument, ts_utc, price, source FROM price_ticks
            WHERE ts_utc >= ? AND instrument IN ({})
            ORDER BY instrument, source, ts_utc
            """.format(",".join("?" for _ in config.instruments)),
            (to_utc_iso(since), *config.instruments),
        ).fetchall()
    except sqlite3.Error as exc:
        _error(f"database {db_path}: {exc}")
        return 2
    finally:
        connection.close()

    grouped: dict[str, list[Any]] = {slug: [] for slug in config.instruments}
    for row in rows:
        slug = str(row["instrument"])
        if slug not in grouped:
            continue
        try:
            grouped[slug].append(
                synthetic_bar(
                    slug,
                    parse_utc(str(row["ts_utc"])),
                    float(row["price"]),
                    source=str(row["source"]),
                )
            )
        except (TypeError, ValueError):
            continue

    limits = config.limits
    report: dict[str, Any] = {}
    for slug, instrument_cfg in config.instruments.items():
        bars = grouped.get(slug, [])
        windows = rolling_return(bars, minutes=30, instrument_cfg=instrument_cfg)
        selected = trailing_windows(windows, as_of=as_of, lookback_days=args.days)
        values = [window.return_pct for window in selected]
        days = len({to_ist(window.end_utc).date() for window in selected})
        threshold = threshold_from_values(
            values,
            floor_pct=instrument_cfg.floor_pct,
            sigma_multiplier=limits.trigger_sigma_multiplier,
            lookback_days=args.days,
            min_samples=30,
            min_days=2,
            trading_days=days,
        )
        mean = sum(values) / len(values) if values else None
        stdev = None
        if len(values) > 1:
            variance = sum((value - mean) ** 2 for value in values) / (len(values) - 1)
            stdev = variance**0.5
        trigger_count = sum(1 for value in values if abs(value) >= threshold.threshold_pct)
        report[slug] = {
            "symbol": instrument_cfg.kite_symbol,
            "session": {
                "start": instrument_cfg.session.start,
                "end": instrument_cfg.session.end,
                "timezone": instrument_cfg.session.timezone,
            },
            "bars": len(bars),
            "samples": len(values),
            "trading_days": days,
            "mean_pct": mean,
            "stdev_pct": stdev,
            "min_pct": min(values) if values else None,
            "max_pct": max(values) if values else None,
            "p50_pct": _percentile(values, 0.50),
            "p90_pct": _percentile(values, 0.90),
            "p95_abs_pct": _percentile([abs(value) for value in values], 0.95),
            "floor_pct": instrument_cfg.floor_pct,
            "sigma_threshold_pct": threshold.sigma_threshold_pct,
            "threshold_pct": threshold.threshold_pct,
            "threshold_source": threshold.source,
            "threshold_detail": threshold.detail,
            "trigger_count": trigger_count,
        }

    _json_print(
        {
            "mode": "calibrate",
            "db": str(db_path),
            "as_of_utc": to_utc_iso(as_of),
            "since_utc": to_utc_iso(since),
            "days": args.days,
            "instruments": report,
        }
    )
    return 0


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not (args.replay or args.check_kite or args.calibrate):
        parser.print_help()
        return 2
    if args.now:
        try:
            parse_utc(args.now, field="--now")
        except ValueError as exc:
            _error(str(exc))
            return 2
    try:
        config = _load(args.config)
    except ConfigError as exc:
        _error(f"config: {exc}")
        return 2

    if args.replay:
        return _cmd_replay(args, config)
    if args.check_kite:
        return _cmd_check_kite(args, config)
    return _cmd_calibrate(args, config)


if __name__ == "__main__":
    raise SystemExit(main())
