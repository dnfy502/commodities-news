"""``python -m commodities.pollers`` — list, fixture, live and due modes.

Examples::

    python3 -m commodities.pollers --list
    python3 -m commodities.pollers --poll eia --fixture
    python3 -m commodities.pollers --poll eia --live
    python3 -m commodities.pollers --due --now 2026-11-18T15:30:00Z --dry-run

Fixture mode uses a throw-away SQLite database unless ``--db`` (or
``$COMMODITIES_DB``) names one.  Live/due mode uses the configured database and
creates the schema if it is missing.  Nothing here reads a secret value into
output; keys are only checked for presence.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Sequence

from ..config import AppConfig, ConfigError, load_config
from ..db import init_db
from ..logging_setup import setup_logging
from ..timeutil import TimeParseError, parse_utc, resolve_now, to_utc_iso
from .base import PollerResult
from .runner import (
    PollerDefinition,
    PollerInfo,
    execute_poller,
    find_poller,
    poller_infos,
    run_due_pollers,
)

_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m commodities.pollers",
        description="Structured-data pollers: EIA, CFTC COT, FRED calendar, LME, CME.",
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--list", action="store_true", help="show all five sources with enabled/schedule/block status")
    action.add_argument("--poll", metavar="NAME", help="run one poller by config name or source (eia, cftc, fred, lme, cme)")
    action.add_argument("--due", action="store_true", help="run every enabled poller whose window contains --now")

    parser.add_argument(
        "--only",
        metavar="NAME",
        help="with --due, run only this poller (config name or source: eia, cftc, fred, lme, cme)",
    )

    parser.add_argument("--fixture", nargs="?", const="", metavar="PATH", help="offline fixture (default: the source's canonical fixture)")
    parser.add_argument("--live", action="store_true", help="fetch over the network (requires keys where applicable)")
    parser.add_argument("--config", metavar="PATH", help="config YAML (default: $COMMODITIES_CONFIG or config/config.yaml)")
    parser.add_argument("--db", metavar="PATH", help="SQLite database path")
    parser.add_argument("--now", metavar="ISO8601", help="pin the clock, e.g. 2026-11-18T15:30:00Z")
    parser.add_argument("--dry-run", action="store_true", help="fetch and parse but write nothing")
    parser.add_argument("--log-level", choices=_LOG_LEVELS, default="WARNING", help="stderr log level (default: WARNING)")
    return parser


def _load(config_path: str | None) -> AppConfig:
    return load_config(config_path)


def _fmt_schedule(info: PollerInfo) -> str:
    try:
        return info.schedule.describe()
    except Exception:  # noqa: BLE001 - display must not crash
        return f"{info.schedule.kind} {info.schedule.clock} {info.schedule.timezone}"


def _cmd_list(config: AppConfig) -> int:
    infos = poller_infos(config)
    print("Structured-data pollers (all five; enabled is config, status is source reality)")
    name_width = max(4, max(len(info.name) for info in infos))
    print(f"{'name':<{name_width}}  {'src':<5}  {'enabled':<7}  {'schedule':<58}  status")
    for info in infos:
        enabled = "yes" if info.enabled else "no"
        print(f"{info.name:<{name_width}}  {info.source:<5}  {enabled:<7}  {_fmt_schedule(info):<58}  {info.status}")

    notes: list[str] = []
    for info in infos:
        if info.schedule_note:
            notes.append(f"{info.name}: {info.schedule_note}")
        if info.block_reason:
            notes.append(f"{info.name}: BLOCKED - {info.block_reason}")
    if notes:
        print("\nnotes:")
        for note in notes:
            print(f"  - {note}")
    return 0


def _resolve_db(config: AppConfig, db_override: str | None, *, fixture_mode: bool) -> Path:
    if db_override:
        return Path(":memory:") if db_override == ":memory:" else Path(db_override).expanduser().resolve()
    if fixture_mode and not os.environ.get("COMMODITIES_DB"):
        directory = Path(tempfile.mkdtemp(prefix="commodities-pollers-"))
        return directory / "pollers.db"
    return config.paths.db


def _open_db(path: Path) -> sqlite3.Connection:
    if str(path) == ":memory:":
        raise ValueError("poller runs need a file database; :memory: would vanish")
    return init_db(path)


def _print_result(result: PollerResult) -> None:
    counts = f"observations={result.observations_written} events={result.events_written}"
    bits = [result.status, counts]
    if result.detail:
        bits.append(result.detail)
    print(f"{result.name}: " + " | ".join(bits))
    if result.error:
        print(f"  error: {result.error}")


def _format_value(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.4f}".rstrip("0").rstrip(".")


def _print_stored(connection: sqlite3.Connection, definition: PollerDefinition, *, limit: int = 12) -> None:
    series = list(definition.series)
    if series:
        placeholders = ",".join("?" for _ in series)
        rows = connection.execute(
            f"""
            SELECT series, as_of_utc, value, unit, source, published_utc, first_seen_utc
            FROM observations WHERE series IN ({placeholders})
            ORDER BY as_of_utc DESC, id DESC LIMIT ?
            """,
            (*series, limit),
        ).fetchall()
        if rows:
            print("observations:")
            for row in rows:
                print(
                    f"  {row['series']}  {row['as_of_utc']}  {_format_value(float(row['value']))} {row['unit']}  "
                    f"source={row['source']}  published={row['published_utc'] or '-'}"
                )

    if definition.source == "fred":
        events = connection.execute(
            """
            SELECT name, scheduled_utc, kind, instruments
            FROM events WHERE kind = 'fred_release'
            ORDER BY scheduled_utc ASC LIMIT ?
            """,
            (limit,),
        ).fetchall()
        if events:
            print("events:")
            for row in events:
                print(f"  {row['scheduled_utc']}  {row['name']}  kind={row['kind']}  instruments={row['instruments']}")


def _exit_code(result: PollerResult) -> int:
    if result.status in ("ok", "blocked"):
        return 0
    if result.status == "skipped":
        return 2 if "is not set" in result.detail or "is not set" in result.error else 1
    return 1


def _cmd_poll(
    config: AppConfig,
    args: argparse.Namespace,
) -> int:
    if args.fixture is None and not args.live:
        print("error: --poll needs --fixture (offline) or --live (network)", file=sys.stderr)
        return 2
    if args.fixture is not None and args.live:
        print("error: --fixture and --live are mutually exclusive", file=sys.stderr)
        return 2

    try:
        poller, definition = find_poller(config, args.poll)
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 2

    fixture: bytes | str | None = None
    if args.fixture is not None:
        fixture = args.fixture or str(config.paths.fixtures_dir / "pollers" / definition.fixture)

    try:
        db_path = _resolve_db(config, args.db, fixture_mode=args.fixture is not None)
        connection = _open_db(db_path)
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"error: cannot open database: {exc}", file=sys.stderr)
        return 2

    try:
        print(f"database: {db_path}")
        result = execute_poller(
            config,
            poller,
            connection,
            now=args.now,
            dry_run=args.dry_run,
            fixture=fixture,
        )
        _print_result(result)
        if not args.dry_run:
            _print_stored(connection, definition)
        return _exit_code(result)
    finally:
        connection.close()


def _cmd_due(config: AppConfig, args: argparse.Namespace) -> int:
    try:
        instant = resolve_now(args.now, field="--now")
    except TimeParseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.only:
        try:
            find_poller(config, args.only)
        except Exception as exc:  # noqa: BLE001 - a typo is a CLI error
            print(f"error: {exc}", file=sys.stderr)
            return 2

    try:
        db_path = _resolve_db(config, args.db, fixture_mode=False)
        connection = _open_db(db_path)
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"error: cannot open database: {exc}", file=sys.stderr)
        return 2

    try:
        print(f"database: {db_path}")
        print(f"now: {to_utc_iso(instant)}" + (" (dry-run)" if args.dry_run else ""))
        results = run_due_pollers(
            config, connection, now=instant, dry_run=args.dry_run, only=args.only
        )
        for result in results:
            _print_result(result)
        failed = sum(1 for result in results if result.status == "failed")
        written = sum(result.observations_written for result in results)
        events = sum(result.events_written for result in results)
        print(f"summary: {len(results)} configured, {failed} failed, {written} observations, {events} events")
        return 1 if failed else 0
    finally:
        connection.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.now is not None:
        try:
            parse_utc(args.now, field="--now")
        except TimeParseError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    setup_logging(level=args.log_level, log_dir=None, console=True)

    try:
        config = _load(args.config)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.list:
        return _cmd_list(config)
    if args.poll:
        if args.only:
            parser.error("--only is used with --due, not --poll")
        return _cmd_poll(config, args)
    if args.due:
        return _cmd_due(config, args)
    parser.error("no action selected")


if __name__ == "__main__":  # pragma: no cover - exercised by subprocess tests
    raise SystemExit(main())


__all__ = ["build_parser", "main"]
