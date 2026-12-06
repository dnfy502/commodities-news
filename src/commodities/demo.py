"""Offline, deterministic demo: the no-key morning test.

This module builds a disposable scenario with no network, no API keys and no
email delivery:

1. shift the synthetic 5-minute price fixtures to 10:00-15:00 IST on
   2026-11-17 and seed them as ticks;
2. seed a handful of tagged headlines from ``fixtures/context/seed.json``
   around the same morning;
3. insert one pending gold price trigger with a move above the configured floor;
4. run the full cycle with ``llm.provider: stub`` and ``mail.provider: null``;
5. render a morning brief and a heartbeat into ``demo-outbox``.

The result is at least one alert ``.eml``, one brief ``.eml`` and one health
``.eml``, readable with any mail client, plus a small SQLite audit trail.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from .config import AppConfig, load_config
from .db import init_db, insert_bar, insert_trigger, sync_feeds, update_feed_health
from .jobs.brief import BriefRequest, run_brief
from .jobs.cycle import run_cycle
from .jobs.heartbeat import run_heartbeat
from .logging_setup import get_logger
from .models import Bar, FeedItem, Trigger
from .prices.series import merge_bars
from .timeutil import parse_utc, resolve_now, to_utc_iso

DEFAULT_DEMO_NOW = "2026-11-17T10:30:00+05:30"
DEMO_DAY_UTC_START = "2026-11-17T04:30:00Z"  # 10:00 IST
DEMO_DAY_UTC_END = "2026-11-17T09:30:00Z"  # 15:00 IST
FIXTURE_WINDOW_START = "2026-11-10T00:00:00Z"
FIXTURE_WINDOW_END = "2026-11-10T05:00:00Z"
GOLD_STEP_INDEX = 3
GOLD_STEP_FACTOR = 1.009

#: The demo trigger is a **rise** of about 0.9%.  The shared context fixture
#: tells a synthetic fall story because the context tests need one; overriding
#: these two rows in the demo keeps its own headlines direction-consistent
#: without changing a fixture other tests depend on.
DEMO_HEADLINE_OVERRIDES: dict[str, tuple[str, str]] = {
    "ctx-fixture-gold-1": (
        "Gold rises as the dollar firms",
        "Synthetic wire copy: gold futures rose in morning trade as the dollar index weakened.",
    ),
    "ctx-fixture-silver-1": (
        "Silver rises alongside gold",
        "Synthetic wire copy: silver tracked the yellow metal higher in the same session.",
    ),
}


@dataclass(frozen=True, slots=True)
class DemoResult:
    db_path: Path
    outbox_dir: Path
    config_path: Path
    now: datetime
    email_paths: tuple[Path, ...]
    alert_count: int
    brief_count: int
    health_count: int
    cycles: int
    analyses: int
    summary: str


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _demo_config(
    *,
    db_path: Path,
    outbox_dir: Path,
    fixtures_dir: Path,
    log_dir: Path,
    root: Path,
) -> dict[str, Any]:
    instruments: dict[str, Any] = {}
    for slug, display, underlying, floor, aliases in (
        ("gold", "Gold", "GOLD", 0.6, ["xau"]),
        ("silver", "Silver", "SILVER", 1.2, ["xag"]),
        ("copper", "Copper", "COPPER", 1.0, []),
        ("crude", "Crude", "CRUDEOIL", 1.5, ["wti", "oil"]),
    ):
        instruments[slug] = {
            "display_name": display,
            "kite_symbol": f"{underlying}_FRONT",
            "kite_underlying": underlying,
            "floor_pct": floor,
            "cooldown_minutes": 60,
            "enabled": True,
            "aliases": aliases,
            "session": {"start": "09:00", "end": "23:30", "timezone": "Asia/Kolkata"},
        }
    return {
        "instruments": instruments,
        # Two named feeds make the seeded headlines attributable; both are
        # disabled so the collector never opens a socket during the demo.
        "feeds": [
            {
                "name": "synthetic_wire",
                "url": "https://example.invalid/demo-wire.xml",
                "role": "wire",
                "enabled": False,
                "reason": "demo only; paused so the run is offline",
            },
            {
                "name": "fed_monetary",
                "url": "https://example.invalid/demo-fed.xml",
                "role": "official",
                "enabled": False,
                "reason": "demo only; paused so the run is offline",
            },
        ],
        "pollers": [],
        "schedule": {
            "timezone": "Asia/Kolkata",
            "morning_brief": "08:30",
            "evening_brief": "22:00",
            "heartbeat": "09:00",
        },
        "limits": {
            "context_token_cap": 24000,
            "emails_per_day": 12,
            "daily_llm_budget_usd": 1.0,
            "news_lookback_hours": 3,
            "context_lookahead_minutes": 30,
            "max_headlines": 25,
            "backlog_max_age_hours": 3,
            "stale_tick_minutes": 15,
            "trigger_sigma_multiplier": 3,
            "sigma_lookback_days": 20,
            "feed_stale_alert_hours": 24,
        },
        "recipients": {
            "sender": "demo-sender@example.com",
            "to": ["demo-reader@example.com"],
            "cc": [],
        },
        "models": {"analyst": "stub-analyst", "verifier": "stub-verifier"},
        "llm": {
            "provider": "stub",
            "base_url": "http://localhost",
            "model_analyst": "stub-analyst",
            "model_verifier": "stub-verifier",
            "temperature": 0,
            "max_tokens": 2048,
            "timeout_seconds": 30,
            "transport_retries": 1,
            "api_key_env": "",
        },
        "mail": {"provider": "null", "smtp": {}, "imap": {}},
        "prices": {
            "provider": "csv",
            "fixtures_dir": str(fixtures_dir),
            "initial_lookback_days": 30,
            "overlap_minutes": 60,
        },
        "paths": {
            "db": str(db_path),
            "log_dir": str(log_dir),
            "outbox_dir": str(outbox_dir),
            "fixtures_dir": str(root / "fixtures"),
        },
    }


def _write_shifted_prices(source_dir: Path, target_dir: Path, *, now: datetime) -> dict[str, list[Bar]]:
    """Copy fixture bars into 10:00-15:00 IST and add one gold move."""

    from .providers.prices import CsvReplayProvider

    target_dir.mkdir(parents=True, exist_ok=True)
    source = CsvReplayProvider(source_dir)
    window_start = parse_utc(FIXTURE_WINDOW_START)
    window_end = parse_utc(FIXTURE_WINDOW_END)
    target_start = parse_utc(DEMO_DAY_UTC_START)
    delta = target_start - window_start
    shifted: dict[str, list[Bar]] = {}

    for instrument in ("gold", "silver", "copper", "crude"):
        bars = [
            bar
            for bar in source.bars(instrument)
            if window_start <= bar.ts_utc <= window_end
        ]
        if not bars:
            raise RuntimeError(f"demo fixture for {instrument} has no bars in the seed window")
        adjusted: list[Bar] = []
        for index, bar in enumerate(bars):
            factor = (
                GOLD_STEP_FACTOR
                if instrument == "gold" and index >= GOLD_STEP_INDEX
                else 1.0
            )
            adjusted.append(
                Bar(
                    instrument=instrument,
                    ts_utc=bar.ts_utc + delta,
                    open=bar.open * factor,
                    high=bar.high * factor,
                    low=bar.low * factor,
                    close=bar.close * factor,
                    volume=bar.volume,
                    source="csv_replay",
                )
            )
        shifted[instrument] = adjusted
        path = target_dir / f"{instrument}_5m.csv"
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["ts_utc", "open", "high", "low", "close", "volume"])
            for bar in adjusted:
                writer.writerow(
                    [
                        to_utc_iso(bar.ts_utc),
                        f"{bar.open:.4f}",
                        f"{bar.high:.4f}",
                        f"{bar.low:.4f}",
                        f"{bar.close:.4f}",
                        f"{bar.volume:g}",
                    ]
                )
    return shifted


def _seed_feeds(conn: sqlite3.Connection, *, config: AppConfig, now: datetime) -> dict[str, int]:
    """Create the demo feed rows, enabled and ready for seeded items.

    ``config.feeds`` stays disabled so the cycle's collector never opens a
    socket, but the demo store models an install that has already polled these
    feeds.  Without this split the [Health] email reports ``0 enabled`` even
    though the demo contains attributed headlines.
    """

    enabled_feeds = tuple(replace(feed, enabled=True) for feed in config.feeds)
    return sync_feeds(conn, enabled_feeds, now=now)


def _mark_seeded_feeds_alive(
    conn: sqlite3.Connection, feed_ids: dict[str, int], *, now: datetime
) -> None:
    """Mark the seeded feeds healthy so health counts match the demo corpus."""

    for feed_id in feed_ids.values():
        row = conn.execute(
            "SELECT MAX(pub_utc) AS newest FROM items WHERE feed_id = ?",
            (feed_id,),
        ).fetchone()
        newest = None
        if row is not None and row["newest"]:
            newest = parse_utc(str(row["newest"]), field="demo items.pub_utc")
        update_feed_health(
            conn,
            feed_id,
            status="alive",
            checked_utc=now,
            http_status=200,
            newest_item_utc=newest,
        )


def _seed_news(
    conn: sqlite3.Connection, *, feed_ids: dict[str, int], now: datetime
) -> int:
    seed_path = _repo_root() / "fixtures" / "context" / "seed.json"
    if not seed_path.is_file():
        return 0
    document = json.loads(seed_path.read_text(encoding="utf-8"))
    raw_items = document.get("items")
    if not isinstance(raw_items, list):
        return 0

    dated: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict) or not raw.get("pub_utc"):
            continue
        if raw.get("is_backlog"):
            continue
        # Three fixture rows are sentinels for the context tests, not headlines
        # a reader should see in the demo.  Keep the demo output realistic.
        title = str(raw.get("title") or "").casefold()
        if (
            "outside the lookback window" in title
            or "backlog item" in title
            or "reaction described after the window" in title
        ):
            continue
        if str(raw.get("feed")) not in feed_ids:
            continue
        dated.append(raw)
    if not dated:
        return 0

    first_pub = min(parse_utc(str(item["pub_utc"])) for item in dated)
    anchor = now - timedelta(minutes=70)
    inserted = 0
    for raw in dated:
        feed_id = feed_ids.get(str(raw["feed"]))
        if feed_id is None:
            continue
        override = DEMO_HEADLINE_OVERRIDES.get(str(raw.get("guid") or ""))
        if override is not None:
            headline, description = override
        else:
            headline = str(raw["title"])
            description = str(raw.get("description") or "")
        pub = anchor + (parse_utc(str(raw["pub_utc"])) - first_pub)
        seen_raw = raw.get("first_seen_utc")
        if seen_raw:
            seen = anchor + (parse_utc(str(seen_raw)) - first_pub)
        else:
            seen = pub
        if seen < pub:
            seen = pub
        item = FeedItem(
            feed_name=str(raw["feed"]),
            guid=str(raw.get("guid") or raw.get("link") or raw["title"]),
            link=str(raw.get("link") or ""),
            title=headline,
            description=description,
            pub_utc=pub,
            first_seen_utc=seen,
            commodities=tuple(str(value) for value in raw.get("commodities", [])),
            themes=tuple(str(value) for value in raw.get("themes", [])),
            is_backlog=False,
        )
        from .db import insert_item

        if insert_item(conn, feed_id, item, now=now) is not None:
            inserted += 1
    return inserted


def _seed_ticks(conn: sqlite3.Connection, bars_by_instrument: dict[str, list[Bar]], *, now: datetime) -> int:
    total = 0
    baseline_ts = parse_utc(DEMO_DAY_UTC_START) - timedelta(minutes=60)  # 09:00 IST
    for instrument, bars in bars_by_instrument.items():
        merged = merge_bars(bars)
        if not merged:
            continue
        # One deliberate 09:00 IST baseline lets the brief show a real
        # latest-session return; the alert trigger still measures 10:00-10:25.
        baseline = Bar(
            instrument=instrument,
            ts_utc=baseline_ts,
            open=merged[0].open,
            high=merged[0].open,
            low=merged[0].open,
            close=merged[0].open,
            volume=0.0,
            source=merged[0].source,
        )
        for bar in (baseline, *merged):
            if insert_bar(conn, bar, now=now) is not None:
                total += 1
    return total


def _seed_trigger(conn: sqlite3.Connection, *, config: AppConfig, now: datetime) -> int:
    cfg = config.instruments["gold"]
    start = now - timedelta(minutes=30)
    end = now - timedelta(minutes=5)
    rows = {
        str(row["ts_utc"]): float(row["price"])
        for row in conn.execute(
            """
            SELECT ts_utc, price FROM price_ticks
            WHERE instrument = 'gold' AND ts_utc IN (?, ?)
            """,
            (to_utc_iso(start), to_utc_iso(end)),
        )
    }
    start_price = rows.get(to_utc_iso(start))
    end_price = rows.get(to_utc_iso(end))
    if not start_price or not end_price:
        return 0
    move = (end_price / start_price - 1.0) * 100.0
    if abs(move) < cfg.floor_pct:
        return 0
    existing = conn.execute(
        """
        SELECT 1 FROM triggers
        WHERE instrument = 'gold' AND kind = 'price'
          AND window_start_utc = ? AND window_end_utc = ?
        LIMIT 1
        """,
        (to_utc_iso(start), to_utc_iso(end)),
    ).fetchone()
    if existing is not None:
        return 0
    insert_trigger(
        conn,
        Trigger(
            instrument="gold",
            kind="price",
            window_start_utc=start,
            window_end_utc=end,
            return_pct=round(move, 4),
            threshold_used=cfg.floor_pct,
            status="pending",
        ),
        now=now,
    )
    return 1


def _eml_counts(outbox: Path) -> tuple[int, int, int, tuple[Path, ...]]:
    paths = sorted(outbox.glob("*.eml")) if outbox.is_dir() else []
    alert = brief = health = 0
    for path in paths:
        try:
            head = path.read_text(encoding="utf-8", errors="replace")[:4000]
        except OSError:
            continue
        marker = "X-Commodities-Kind: "
        for line in head.splitlines():
            if line.startswith(marker):
                kind = line[len(marker) :].strip().lower()
                alert += kind == "alert"
                brief += kind == "brief"
                health += kind == "health"
                break
    return alert, brief, health, tuple(paths)


def run_demo(
    *,
    db_path: str | Path | None = None,
    outbox_dir: str | Path | None = None,
    now: str | datetime | None = DEFAULT_DEMO_NOW,
) -> DemoResult:
    """Build and run the offline demo.  Returns paths and a short summary."""

    root = _repo_root()
    instant = resolve_now(now, field="demo --now")
    db = Path(db_path).expanduser() if db_path else root / "var" / "demo.db"
    outbox = Path(outbox_dir).expanduser() if outbox_dir else db.parent / "demo-outbox"
    workdir = db.parent / "demo-work"
    workdir.mkdir(parents=True, exist_ok=True)
    outbox.mkdir(parents=True, exist_ok=True)
    fixtures_dir = workdir / "fixtures"
    log_dir = workdir / "log"
    config_dir = workdir / "config"
    config_dir.mkdir(parents=True, exist_ok=True)

    config_data = _demo_config(
        db_path=db.resolve(),
        outbox_dir=outbox.resolve(),
        fixtures_dir=fixtures_dir.resolve(),
        log_dir=log_dir.resolve(),
        root=root,
    )
    config_path = config_dir / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(config_data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )

    shifted = _write_shifted_prices(root / "fixtures" / "prices", fixtures_dir, now=instant)
    config = load_config(config_path, load_env=False)

    conn = init_db(db, now=instant)
    try:
        feed_ids = _seed_feeds(conn, config=config, now=instant)
        news_items = _seed_news(conn, feed_ids=feed_ids, now=instant)
        _mark_seeded_feeds_alive(conn, feed_ids, now=instant)
        ticks = _seed_ticks(conn, shifted, now=instant)
        triggers = _seed_trigger(conn, config=config, now=instant)

        logger = get_logger("demo")
        report = run_cycle(
            config,
            conn,
            dry_run=False,
            now=instant,
            logger=logger,
        )
        brief = run_brief(
            config,
            conn,
            BriefRequest(kind="morning", now=instant, dry_run=True),
            now=instant,
        )
        health = run_heartbeat(
            config,
            conn,
            now=instant,
            dry_run=True,
            always=True,
        )

        analyses = int(conn.execute("SELECT COUNT(*) FROM analyses").fetchone()[0])
        alert, brief_count, health_count, paths = _eml_counts(outbox)
        cycles = int(
            conn.execute("SELECT COUNT(*) FROM run_log WHERE component = 'cycle'").fetchone()[0]
        )
    finally:
        conn.close()

    summary = (
        f"demo now={instant.isoformat()} db={db} outbox={outbox}: "
        f"seeded {news_items} headline(s), {ticks} tick(s), {triggers} trigger(s); "
        f"cycle {report.ok and 'ok' or 'FAILED'} ({len(report.steps)} steps), "
        f"{analyses} analysis row(s); brief={brief.status}, heartbeat={health.status}; "
        f"{alert} alert, {brief_count} brief, {health_count} health .eml"
    )
    return DemoResult(
        db_path=db,
        outbox_dir=outbox,
        config_path=config_path,
        now=instant,
        email_paths=paths,
        alert_count=alert,
        brief_count=brief_count,
        health_count=health_count,
        cycles=cycles,
        analyses=analyses,
        summary=summary,
    )


__all__ = ["DEFAULT_DEMO_NOW", "DemoResult", "run_demo"]
