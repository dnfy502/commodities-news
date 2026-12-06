"""Command-line tools for the news collector.

Commands::

    python -m commodities.news --check --feed NAME
    python -m commodities.news --replay fixtures/news --write /tmp/news.db
    python -m commodities.news --health [--db PATH]

``--check`` polls one configured feed live, prints JSON and never stores.
``--replay`` runs the full collector against local XML fixtures with a fake
fetcher; it is completely offline.  ``--health`` reads an initialized database
and prints per-feed status and newest-item age.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Sequence

from ..config import AppConfig, ConfigError, FeedConfig, config_root, load_config
from ..db import SchemaError, init_db, open_initialized
from ..providers.news import RssNewsProvider
from ..timeutil import parse_utc, to_utc_iso
from .collector import run_news_collector
from .health import feeds_stale_since
from .http import HttpResponse
from .robots import RobotsCache


def _print_json(payload: object) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))


def _fixture_name(path: Path) -> str:
    stem = path.stem.casefold()
    name = re.sub(r"[^a-z0-9_]+", "_", stem).strip("_")
    if not name or not name[0].isalpha():
        name = f"fixture_{name or 'feed'}"
    return name


def _fixture_feeds(directory: Path) -> tuple[tuple[FeedConfig, ...], dict[str, Path]]:
    files = sorted(path for path in directory.glob("*.xml") if path.is_file())
    if not files:
        raise FileNotFoundError(f"no .xml fixture feeds found in {directory}")
    used: set[str] = set()
    feeds: list[FeedConfig] = []
    mapping: dict[str, Path] = {}
    for index, path in enumerate(files, start=1):
        base = _fixture_name(path)
        name = base
        suffix = 2
        while name in used:
            name = f"{base}_{suffix}"
            suffix += 1
        used.add(name)
        # A distinct fixture host per file keeps the replay parallel and avoids
        # artificial one-second same-host spacing in a test-shaped command.
        url = f"https://fixtures{index}.invalid/{name}.xml"
        feeds.append(FeedConfig(name=name, url=url, role="wire", enabled=True, reason="fixture replay"))
        mapping[url] = path
    return tuple(feeds), mapping


def _fixture_fetcher(mapping: Mapping[str, Path]):
    def fetch(
        url: str,
        *,
        timeout: float = 25.0,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse:
        if url.endswith("/robots.txt"):
            return HttpResponse(url=url, status=404, headers={}, body=b"", final_url=url)
        path = mapping.get(url)
        if path is None:
            return HttpResponse(url=url, status=404, headers={}, body=b"", final_url=url)
        body = path.read_bytes()
        return HttpResponse(
            url=url,
            status=200,
            headers={"content-type": "application/xml; charset=utf-8", "content-length": str(len(body))},
            body=body,
            final_url=url,
        )

    return fetch


def _cmd_check(config: AppConfig, feed_name: str, now: datetime, timeout: float) -> int:
    feed = config.feed(feed_name)
    cache_dir = config_root(config.config_path) / "var" / "cache" / "robots"
    # --check never stores: keep the robots decision in memory only.
    robots = RobotsCache(cache_dir, persist=False)
    provider = RssNewsProvider(cache_dir=cache_dir, robots=robots)
    result = provider.fetch_feed(feed, now=now, timeout_seconds=timeout)
    _print_json(
        {
            "feed": result.feed_name,
            "status": result.status,
            "http_status": result.http_status,
            "fetched_at": to_utc_iso(result.fetched_at),
            "robots_allowed": result.robots_allowed,
            "error": result.error,
            "newest_item_utc": to_utc_iso(result.newest_item_utc) if result.newest_item_utc else None,
            "item_count": len(result.items),
            "items": [item.to_dict() for item in result.items[:10]],
            "notes": list(result.notes),
        }
    )
    return 0 if result.status in ("alive", "stale") else 1


def _cmd_replay(config: AppConfig, directory: Path, write_path: Path, now: datetime, as_json: bool) -> int:
    feeds, mapping = _fixture_feeds(directory)
    replay_config = replace(config, feeds=feeds)
    connection = init_db(write_path, now=now)
    try:
        result = run_news_collector(
            replay_config,
            connection,
            now=now,
            dry_run=False,
            fetcher=_fixture_fetcher(mapping),
            cache_dir=write_path.parent / "news-replay-cache",
            retry_sleep=lambda _seconds: None,
        )
    finally:
        connection.close()
    if as_json:
        _print_json({"fixtures": str(directory), "write": str(write_path), "result": result.to_dict()})
        return 0
    print(f"replay: {len(feeds)} fixture feed(s) from {directory} -> {write_path}")
    print(result.summary())
    for feed in result.feeds:
        suffix = f" - {feed.error}" if feed.error else ""
        print(
            f"  {feed.feed_name:<28} {feed.status:<12} http={feed.http_status or '-':<4} "
            f"parsed={feed.items_parsed:<3} new={feed.items_new:<3} "
            f"dup={feed.items_duplicate:<3} backlog={feed.items_backlog:<3}{suffix}"
        )
    return 0


def _age_hours(newest: str | None, now: datetime) -> float | None:
    if not newest:
        return None
    try:
        return (now - parse_utc(newest)).total_seconds() / 3600.0
    except ValueError:
        return None


def _cmd_health(config: AppConfig | None, db_path: Path, now: datetime, as_json: bool) -> int:
    connection = open_initialized(db_path)
    try:
        rows = connection.execute(
            """
            SELECT name, role, enabled, last_status, last_http_status,
                   last_checked_utc, newest_item_utc, last_error
            FROM feeds ORDER BY name
            """
        ).fetchall()
        stale_hours = float(config.limits.feed_stale_alert_hours) if config is not None else 24.0
        stale = feeds_stale_since(connection, stale_hours, now=now)
        stale_names = {item.name for item in stale}
        feeds = []
        for row in rows:
            feeds.append(
                {
                    "name": row["name"],
                    "role": row["role"],
                    "enabled": bool(row["enabled"]),
                    "last_status": row["last_status"],
                    "last_http_status": row["last_http_status"],
                    "last_checked_utc": row["last_checked_utc"],
                    "newest_item_utc": row["newest_item_utc"],
                    "newest_age_hours": _round(_age_hours(row["newest_item_utc"], now)),
                    "stale": row["name"] in stale_names,
                    "last_error": row["last_error"],
                }
            )
    finally:
        connection.close()

    if as_json:
        _print_json(
            {
                "db": str(db_path),
                "now": to_utc_iso(now),
                "stale_after_hours": stale_hours,
                "feeds": feeds,
                "stale_feeds": [item.to_dict() for item in stale],
            }
        )
        return 0

    print(f"news health: {db_path} (now {to_utc_iso(now)})")
    if not feeds:
        print("  no feeds in the database; run a collector cycle first")
        return 0
    print(f"  {'feed':<30} {'status':<12} {'http':<5} {'newest_age_h':>12}  checked")
    for feed in feeds:
        age = "-" if feed["newest_age_hours"] is None else f"{feed['newest_age_hours']:.1f}"
        flag = " STALE" if feed["stale"] else ""
        print(
            f"  {feed['name']:<30} {str(feed['last_status'] or 'unknown'):<12} "
            f"{str(feed['last_http_status'] or '-'):<5} {age:>12}  "
            f"{feed['last_checked_utc'] or '-'}{flag}"
        )
        if feed["last_error"]:
            print(f"    error: {feed['last_error']}")
    print(f"stale (> {stale_hours:.0f}h without a new item): {len(stale)}")
    return 0


def _round(value: float | None) -> float | None:
    return round(value, 1) if value is not None else None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m commodities.news",
        description="Robots-aware RSS/Atom collector: poll, replay fixtures, inspect health.",
    )
    parser.add_argument("--config", metavar="PATH", help="config YAML (default: repo config/config.yaml)")
    parser.add_argument("--db", metavar="PATH", help="database path for --health")
    parser.add_argument("--now", metavar="ISO8601", help="pin the clock, e.g. 2026-11-18T03:19:00Z")
    parser.add_argument("--json", action="store_true", help="machine-readable output for replay/health")
    parser.add_argument("--check", action="store_true", help="live-poll one feed and print JSON; never stores")
    parser.add_argument("--feed", metavar="NAME", help="configured feed name for --check")
    parser.add_argument("--replay", metavar="DIR", help="offline end-to-end run over local fixture .xml feeds")
    parser.add_argument("--write", metavar="PATH", help="database path for --replay")
    parser.add_argument("--health", action="store_true", help="print feed health from an initialized database")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    modes = sum(bool(value) for value in (args.check, args.replay, args.health))
    if modes != 1:
        parser.print_help()
        return 2
    if args.check and not args.feed:
        parser.error("--check requires --feed NAME")
    if args.replay and not args.write:
        parser.error("--replay requires --write PATH")
    try:
        now = parse_utc(args.now, field="--now") if args.now else datetime.now(tz=timezone.utc)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    config: AppConfig | None = None
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        if args.health and args.db:
            print(f"warning: config not loaded ({exc}); using --db and default 24h stale window", file=sys.stderr)
        else:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    try:
        if args.check:
            assert config is not None and args.feed is not None
            return _cmd_check(config, args.feed, now, 25.0)
        if args.replay:
            return _cmd_replay(config, Path(args.replay), Path(args.write), now, args.json)
        if args.health:
            db_path = Path(args.db).expanduser() if args.db else (config.paths.db if config else None)
            if db_path is None:
                print("error: --health needs --db when no config is available", file=sys.stderr)
                return 2
            return _cmd_health(config, db_path, now, args.json)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (SchemaError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    parser.print_help()
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
