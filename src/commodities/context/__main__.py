"""Offline command line for the context assembler.

Examples
--------
Build a pack from an existing database::

    python -m commodities.context --db var/commodities.db \\
        --instrument gold --move-pct -1.4 \\
        --start 2026-11-10T05:00:00Z --end 2026-11-10T05:30:00Z

Verify the whole path offline from synthetic fixtures::

    python -m commodities.context --fixture

The pack JSON goes to stdout; the one-line statistics summary goes to stderr so
stdout remains machine-parseable.  No network, LLM or secret is used.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..config import ConfigError, FeedConfig, find_config_path, load_config
from ..db import init_db
from ..models import Event, FeedItem, Observation, Tick
from ..timeutil import parse_utc
from ._util import limit
from .assembler import AssembledContext, build_context_pack

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m commodities.context",
        description="Build one bounded context pack for a commodity move.",
    )
    parser.add_argument("--config", metavar="PATH", help="config YAML (default: config/config.yaml)")
    parser.add_argument("--db", metavar="PATH", help="existing SQLite database")
    parser.add_argument("--instrument", help="trigger instrument slug, e.g. gold")
    parser.add_argument("--move-pct", type=float, help="trigger move in percent, e.g. -1.4")
    parser.add_argument("--start", metavar="ISO8601", help="move window start (UTC)")
    parser.add_argument("--end", metavar="ISO8601", help="move window end (UTC)")
    parser.add_argument("--kind", default="price", help="trigger kind (default: price)")
    parser.add_argument(
        "--now",
        metavar="ISO8601",
        help="pin event classification/data cut-off (default: the window end)",
    )
    parser.add_argument(
        "--fixture",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help="seed a temporary DB from fixtures/context/seed.json and print a pack",
    )
    return parser


def _readonly_connection(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(f"database not found: {path}")
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _fixture_path(explicit: str | None, config: Any) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    candidates = [
        Path(getattr(getattr(config, "paths", None), "fixtures_dir", "")) / "context" / "seed.json",
        _REPO_ROOT / "fixtures" / "context" / "seed.json",
    ]
    for candidate in candidates:
        if str(candidate) and candidate.is_file():
            return candidate
    return candidates[-1]


def _seed_fixture(connection: sqlite3.Connection, path: Path, *, now: datetime) -> dict[str, Any]:
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, Mapping):
        raise ValueError(f"{path}: fixture must be a JSON object")

    feeds = [
        FeedConfig(
            name=str(row["name"]),
            url=str(row["url"]),
            role=str(row["role"]),
            enabled=bool(row.get("enabled", True)),
            reason=str(row.get("reason", "")),
        )
        for row in document.get("feeds", [])
    ]
    from ..db import sync_feeds

    feed_ids = sync_feeds(connection, feeds, now=now)

    for row in document.get("items", []):
        item = FeedItem(
            feed_name=str(row["feed"]),
            guid=str(row["guid"]),
            link=str(row["link"]),
            title=str(row["title"]),
            description=str(row.get("description", "")),
            pub_utc=parse_utc(row["pub_utc"], field="fixture item pub_utc") if row.get("pub_utc") else None,
            first_seen_utc=(
                parse_utc(row["first_seen_utc"], field="fixture item first_seen_utc")
                if row.get("first_seen_utc")
                else now
            ),
            commodities=tuple(row.get("commodities", ())),
            themes=tuple(row.get("themes", ())),
            is_backlog=bool(row.get("is_backlog", False)),
        )
        feed_id = feed_ids.get(item.feed_name)
        if feed_id is None:
            raise ValueError(f"{path}: item references unknown feed {item.feed_name!r}")
        from ..db import insert_item

        insert_item(connection, feed_id, item, now=now)

    for row in document.get("observations", []):
        from ..db import insert_observation

        insert_observation(
            connection,
            Observation(
                series=str(row["series"]),
                as_of_utc=parse_utc(row["as_of_utc"], field="fixture observation as_of_utc"),
                published_utc=(
                    parse_utc(row["published_utc"], field="fixture observation published_utc")
                    if row.get("published_utc")
                    else None
                ),
                value=float(row["value"]),
                unit=str(row.get("unit", "")),
                source=str(row.get("source", "")),
            ),
            now=now,
        )

    for row in document.get("events", []):
        from ..db import insert_event

        insert_event(
            connection,
            Event(
                name=str(row["name"]),
                scheduled_utc=parse_utc(row["scheduled_utc"], field="fixture event scheduled_utc"),
                kind=str(row.get("kind", "other")),
                status=str(row.get("status", "scheduled")),
                instruments=tuple(row.get("instruments", ())),
            ),
            now=now,
        )

    ticks = [
        Tick(
            instrument=str(row["instrument"]),
            ts_utc=parse_utc(row["ts_utc"], field="fixture tick ts_utc"),
            price=float(row["price"]),
            source=str(row.get("source", "fixture")),
        )
        for row in document.get("price_ticks", [])
    ]
    if ticks:
        from ..db import insert_price_ticks

        insert_price_ticks(connection, ticks, now=now)

    trigger = document.get("trigger")
    if not isinstance(trigger, Mapping):
        raise ValueError(f"{path}: fixture must contain a trigger object")
    return dict(trigger)


def _print_pack(assembled: AssembledContext, *, config: Any) -> None:
    print(json.dumps(assembled.pack.to_dict(), indent=2, sort_keys=True, ensure_ascii=False))
    cap = int(limit(config, "context_token_cap", 24000))
    print(
        "context pack: "
        f"{len(assembled.pack.items)} headlines "
        f"({assembled.headlines_considered} considered), "
        f"{len(assembled.pack.data)} data, "
        f"{len(assembled.pack.events)} events, "
        f"{len(assembled.pack.prices)} price moves, "
        f"tokens_estimated={assembled.tokens_estimated} (cap {cap}), "
        f"items_dropped={assembled.items_dropped}, "
        f"warnings={len(assembled.warnings)}",
        file=sys.stderr,
    )


def _load_config(path: str | None):
    # Read no dotenv: the assembler needs no secret and must never read one.
    return load_config(path, load_env=False)


def _run_fixture(args: argparse.Namespace, config: Any) -> int:
    path = _fixture_path(args.fixture, config)
    if not path.is_file():
        print(f"error: fixture not found: {path}", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="commodities-context-") as directory:
        db_path = Path(directory) / "fixture.db"
        connection = init_db(db_path)
        try:
            document_now = None
            fixture_body = json.loads(path.read_text(encoding="utf-8"))
            trigger = fixture_body.get("trigger", {}) if isinstance(fixture_body, Mapping) else {}
            if isinstance(trigger, Mapping):
                document_now = trigger.get("now") or trigger.get("window_end_utc") or trigger.get("end")
            now = parse_utc(args.now or document_now, field="--now")
            seeded_trigger = _seed_fixture(connection, path, now=now)
            if args.now:
                seeded_trigger["now"] = args.now
            assembled = build_context_pack(
                connection,
                seeded_trigger,
                config=config,
                now=seeded_trigger.get("now") or now,
            )
        finally:
            connection.close()
    _print_pack(assembled, config=config)
    return 0


def _run_db(args: argparse.Namespace, config: Any) -> int:
    missing = [
        name
        for name, value in (
            ("--db", args.db),
            ("--instrument", args.instrument),
            ("--move-pct", args.move_pct),
            ("--start", args.start),
            ("--end", args.end),
        )
        if value is None
    ]
    if missing:
        print(f"error: missing required argument(s): {', '.join(missing)}", file=sys.stderr)
        return 2
    path = Path(args.db).expanduser()
    connection = _readonly_connection(path)
    try:
        trigger = {
            "instrument": args.instrument,
            "kind": args.kind,
            "return_pct": args.move_pct,
            "window_start_utc": args.start,
            "window_end_utc": args.end,
        }
        assembled = build_context_pack(
            connection,
            trigger,
            config=config,
            now=args.now or args.end,
        )
    finally:
        connection.close()
    _print_pack(assembled, config=config)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        config = _load_config(args.config)
    except ConfigError as exc:
        fallback = _REPO_ROOT / "config" / "config.yaml"
        default_missing = args.config is None and not find_config_path(None).is_file()
        if default_missing and fallback.is_file():
            try:
                config = _load_config(str(fallback))
            except ConfigError:
                print(f"error: {exc}", file=sys.stderr)
                return 2
        else:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    except OSError as exc:
        print(f"error: cannot read config: {exc}", file=sys.stderr)
        return 2

    try:
        if args.fixture is not None:
            return _run_fixture(args, config)
        return _run_db(args, config)
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess
    raise SystemExit(main())
