"""Command-line entry point for the read-only evaluation harness.

Usage (from the repository root)::

    python3 -m commodities.eval report --db var/commodities.db --days 14
    python3 -m commodities.eval report --db var/commodities.db --days 14 --json
    python3 -m commodities.eval report --db var/commodities.db --days 14 \
        --markdown --out var/eval/report.md
    python3 -m commodities.eval bakeoff --db var/commodities.db --days 14

Exit codes: ``0`` success, ``2`` bad arguments / missing / uninitialized
database.  The database is opened read-only (``mode=ro`` plus
``PRAGMA query_only = ON``) and the harness never writes a fact row.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import timedelta
from pathlib import Path
from typing import Sequence
from urllib.parse import quote

from ..timeutil import parse_utc, resolve_now
from ._util import EvalError, table_names
from .bakeoff import run_bakeoff
from .moves import TOP_MOVES, analyse_moves
from .report import build_report

_REQUIRED_TABLES = {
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
}


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}")
    return parsed


def open_readonly(db_path: str | Path) -> sqlite3.Connection:
    """Open an initialized database for reading, or raise :class:`EvalError`."""

    raw = str(db_path)
    if raw == ":memory:":
        raise EvalError("evaluation needs a file database, not :memory:")
    path = Path(db_path).expanduser()
    if not path.exists():
        raise EvalError(
            f"database not found: {path}. Run: commodities init-db --db {path}"
        )
    if not path.is_file():
        raise EvalError(f"database path is not a file: {path}")

    uri = f"file:{quote(str(path.resolve()))}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    except sqlite3.Error as exc:
        # A WAL database without a writable directory can refuse ``mode=ro``;
        # fall back to a normal connection with writes disabled by SQLite.
        try:
            conn = sqlite3.connect(str(path.resolve()), timeout=30.0)
        except sqlite3.Error:
            raise EvalError(f"cannot open database {path}: {exc}") from exc
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        names = table_names(conn)
    except sqlite3.Error as exc:
        conn.close()
        raise EvalError(f"cannot read database {path}: {exc}") from exc

    if "schema_meta" not in names:
        conn.close()
        raise EvalError(
            f"database is not initialized: {path} has no schema_meta table. "
            f"Run: commodities init-db --db {path}"
        )
    row = conn.execute(
        "SELECT value FROM schema_meta WHERE key = 'schema_version'"
    ).fetchone()
    if row is None:
        conn.close()
        raise EvalError(
            f"database is not initialized: {path} has no schema_version. "
            f"Run: commodities init-db --db {path}"
        )
    missing = sorted(_REQUIRED_TABLES - names)
    if missing:
        conn.close()
        raise EvalError(
            f"database is not initialized: {path} is missing table(s) "
            f"{', '.join(missing)}. Run: commodities init-db --db {path}"
        )
    return conn


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db", metavar="PATH", required=True, help="SQLite database path")
    parser.add_argument(
        "--days",
        metavar="N",
        type=_positive_int,
        default=14,
        help="look-back window in days (default: 14)",
    )
    parser.add_argument(
        "--now",
        metavar="ISO8601",
        default=None,
        help="pin the report clock, e.g. 2026-11-18T18:00:00Z",
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="emit JSON")
    output.add_argument("--markdown", action="store_true", help="emit Markdown (default)")
    parser.add_argument(
        "--out",
        metavar="FILE",
        default=None,
        help="write the rendered output to FILE instead of stdout",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m commodities.eval",
        description=(
            "Read-only evaluation harness: move coverage, timing, lateness, "
            "quality, feed bake-off and kill criteria."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    report = subparsers.add_parser(
        "report",
        help="full evaluation report and kill criteria",
        description="Build the 14-day evaluation report from stored rows only.",
    )
    _add_common(report)

    bakeoff = subparsers.add_parser(
        "bakeoff",
        help="per-feed bake-off table",
        description="Rank feeds on availability, lag, relevance, first-to-publish and move coverage.",
    )
    _add_common(bakeoff)
    return parser


def _render(conn: sqlite3.Connection, args: argparse.Namespace) -> str:
    if args.command == "report":
        report = build_report(conn, days=args.days, now=args.now)
        return report.to_json() if args.json else report.to_markdown()

    instant = resolve_now(args.now, field="eval --now")
    start = instant - timedelta(days=args.days)
    moves = analyse_moves(conn, start=start, end=instant, limit=TOP_MOVES)
    bakeoff = run_bakeoff(
        conn,
        start=start,
        end=instant,
        days=args.days,
        moves=moves,
    )
    return bakeoff.to_json() if args.json else bakeoff.to_markdown()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.now is not None:
        try:
            parse_utc(args.now, field="--now")
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    conn: sqlite3.Connection | None = None
    try:
        conn = open_readonly(args.db)
        output = _render(conn, args)
    except EvalError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (sqlite3.Error, ValueError, OSError) as exc:
        print(f"error: evaluation failed: {exc}", file=sys.stderr)
        return 2
    finally:
        if conn is not None:
            conn.close()

    if args.out:
        destination = Path(args.out).expanduser()
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(output, encoding="utf-8")
        except OSError as exc:
            print(f"error: cannot write {destination}: {exc}", file=sys.stderr)
            return 2
        print(f"wrote {destination}")
    else:
        sys.stdout.write(output)
        if not output.endswith("\n"):
            sys.stdout.write("\n")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through subprocess tests
    raise SystemExit(main())
