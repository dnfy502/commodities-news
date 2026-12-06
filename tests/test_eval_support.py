"""Shared synthetic fixtures for the evaluation-harness tests.

Everything here builds a temporary SQLite database from explicit rows.  No
test opens a socket, reads a credential or touches the repository's ``var/``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import _support as support

from commodities.config import FeedConfig
from commodities.db import (
    init_db,
    insert_analysis,
    insert_item,
    insert_price_ticks,
    insert_trigger,
    sync_feeds,
    update_feed_health,
)
from commodities.models import FeedItem, Tick, Trigger

UTC = timezone.utc
END = datetime(2026, 11, 18, 18, 0, tzinfo=UTC)
#: Ten weekdays inside a 14-day window ending at END.
MOVE_DAYS = (5, 6, 9, 10, 11, 12, 13, 16, 17, 18)


def at(day: int, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, second, tzinfo=UTC)


def make_db(tmp_path: Path) -> Any:
    return init_db(tmp_path / "eval.db")


def iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def insert_move(
    conn,
    instrument: str,
    start: datetime,
    return_pct: float,
    *,
    source: str = "synthetic:front",
    points: int = 7,
    now: datetime | None = None,
) -> None:
    """Insert a clean 30-minute ramp with a known return."""

    prices = [
        100.0 + (float(return_pct) * index / (points - 1))
        for index in range(points)
    ]
    ticks = [
        Tick(
            instrument=instrument,
            ts_utc=start + timedelta(minutes=5 * index),
            price=price,
            source=source,
        )
        for index, price in enumerate(prices)
    ]
    insert_price_ticks(conn, ticks, now=now or start)


def add_feed(
    conn,
    name: str,
    *,
    role: str = "wire",
    status: str = "alive",
    enabled: bool = True,
    newest: datetime | None = None,
) -> int:
    feed = FeedConfig(
        name=name,
        url=f"https://{name}.invalid/feed.xml",
        role=role,
        enabled=enabled,
    )
    ids = sync_feeds(conn, [feed], now=END)
    feed_id = ids[name]
    update_feed_health(
        conn,
        feed_id,
        status=status,
        checked_utc=END,
        newest_item_utc=newest or END,
    )
    return feed_id


def add_item(
    conn,
    feed_id: int,
    title: str,
    *,
    pub: datetime | None,
    first_seen: datetime | None = None,
    commodities: Sequence[str] = (),
    backlog: bool = False,
    n: int = 0,
) -> int:
    guid = f"eval:{feed_id}:{n}:{title[:40]}"
    item = FeedItem(
        feed_name=f"feed_{feed_id}",
        guid=guid,
        link=f"https://example.invalid/{feed_id}/{n}",
        title=title,
        description="Synthetic description used only by offline evaluation tests.",
        pub_utc=pub,
        first_seen_utc=first_seen or pub,
        commodities=tuple(commodities),
        is_backlog=backlog,
    )
    inserted = insert_item(conn, feed_id, item, now=first_seen or pub or END)
    assert inserted is not None
    return inserted


def default_context(
    instrument: str,
    start: datetime,
    end: datetime,
    *,
    item_pub: datetime | None = None,
    item_seen: datetime | None = None,
) -> dict[str, Any]:
    pub = item_pub if item_pub is not None else start - timedelta(minutes=10)
    seen = item_seen if item_seen is not None else start - timedelta(minutes=5)
    return {
        "trigger": {
            "instrument": instrument,
            "move_pct": 1.0,
            "window_utc": [iso(start), iso(end)],
        },
        "prices": [],
        "items": [
            {
                "id": "H1",
                "source": "Synthetic Wire",
                "pub_utc": iso(pub),
                "seen_utc": iso(seen),
                "title": "Synthetic headline used only for offline tests",
                "text": "Synthetic description.",
            }
        ],
        "data": [],
        "events": [
            {
                "id": "E1",
                "name": "Synthetic event",
                "time_utc": iso(start - timedelta(minutes=5)),
                "kind": "other",
            }
        ],
    }


def default_analyst(
    *,
    cites: Sequence[str] = ("H1",),
    timing: str = "before",
    claim: str = "Synthetic driver claim.",
    summary: str = "Synthetic analyst summary.",
) -> dict[str, Any]:
    return {
        "no_clear_driver": False,
        "summary": summary,
        "drivers": [
            {
                "rank": 1,
                "claim": claim,
                "cites": list(cites),
                "timing": timing,
                "confidence": "high",
            }
        ],
        "other_instruments": "",
        "unknowns": [],
    }


def add_trigger(
    conn,
    instrument: str,
    start: datetime,
    end: datetime,
    *,
    kind: str = "price",
    created_at: datetime | None = None,
    return_pct: float = 1.0,
) -> int:
    return insert_trigger(
        conn,
        Trigger(
            instrument=instrument,
            kind=kind,  # type: ignore[arg-type]
            window_start_utc=start,
            window_end_utc=end,
            return_pct=return_pct,
            threshold_used=0.6,
        ),
        now=created_at or end,
    )


def add_analysis(
    conn,
    instrument: str,
    start: datetime,
    end: datetime,
    *,
    verdict: str = "pass",
    fallback: bool | None = None,
    context: Mapping[str, Any] | str | None = None,
    analyst: Mapping[str, Any] | str | None = None,
    verifier: Mapping[str, Any] | str | None = None,
    with_trigger: bool = True,
    created_at: datetime | None = None,
) -> int:
    trigger_id = (
        add_trigger(conn, instrument, start, end, created_at=created_at or end)
        if with_trigger
        else None
    )
    pack = (
        context
        if context is not None
        else default_context(instrument, start, end)
    )
    analyst_value = (
        analyst if analyst is not None else default_analyst()
    )
    if verifier is None:
        verifier_value: Mapping[str, Any] | str = {
            "verdict": "pass" if verdict == "pass" else "fail",
            "issues": [],
            "bullets": [],
        }
    else:
        verifier_value = verifier
    created = created_at or (end + timedelta(minutes=5))
    context_json = json.dumps(pack) if isinstance(pack, Mapping) else str(pack)
    analyst_json = (
        json.dumps(analyst_value)
        if isinstance(analyst_value, Mapping)
        else str(analyst_value)
    )
    verifier_json = (
        json.dumps(verifier_value)
        if isinstance(verifier_value, Mapping)
        else str(verifier_value)
    )

    if fallback is None:
        return insert_analysis(
            conn,
            trigger_id=trigger_id,
            context_json=context_json,
            analyst_json=analyst_json,
            verifier_json=verifier_json,
            model_analyst="synthetic-analyst",
            model_verifier="synthetic-verifier",
            verdict=verdict,
            now=created,
        )

    columns = {
        str(row["name"]).casefold()
        for row in conn.execute("PRAGMA table_info(analyses)").fetchall()
    }
    if "fallback" not in columns:
        conn.execute(
            "ALTER TABLE analyses ADD COLUMN fallback INTEGER NOT NULL DEFAULT 0"
        )
    cursor = conn.execute(
        """
        INSERT INTO analyses (
            trigger_id, context_json, analyst_json, verifier_json,
            model_analyst, model_verifier, verdict, retries,
            tokens_in, tokens_out, created_at, fallback
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?)
        """,
        (
            trigger_id,
            context_json,
            analyst_json,
            verifier_json,
            "synthetic-analyst",
            "synthetic-verifier",
            verdict,
            iso(created),
            1 if fallback else 0,
        ),
    )
    conn.commit()
    return int(cursor.lastrowid)


def seed_ten_moves(
    conn,
    *,
    covered: int = 0,
    instrument: str = "gold",
    news_gap_seconds: float | None = None,
    lag_seconds: float = 0.0,
    feed_id: int | None = None,
    feed_name: str = "wire_feed",
) -> list[dict[str, Any]]:
    """Ten clean moves on ten weekdays; optionally cover the largest ones."""

    moves: list[dict[str, Any]] = []
    wire_id = feed_id
    if news_gap_seconds is not None and wire_id is None:
        wire_id = add_feed(conn, feed_name, role="wire", status="alive")

    for index, day in enumerate(MOVE_DAYS):
        start = at(day, 4, 0)
        end = start + timedelta(minutes=30)
        return_pct = float(10 - index)
        insert_move(conn, instrument, start, return_pct)
        analysis_id = None
        if index < covered:
            analysis_id = add_analysis(conn, instrument, start, end, verdict="pass")
        move = {
            "instrument": instrument,
            "start": start,
            "end": end,
            "return_pct": return_pct,
            "analysis_id": analysis_id,
        }
        moves.append(move)
        if news_gap_seconds is not None and wire_id is not None:
            pub = start + timedelta(seconds=news_gap_seconds)
            add_item(
                conn,
                wire_id,
                f"{instrument.title()} moves on synthetic headline {index}",
                pub=pub,
                first_seen=pub + timedelta(seconds=lag_seconds),
                commodities=(instrument,),
                n=index,
            )
    return moves


def seed_bakeoff_feeds(conn) -> tuple[int, int, int]:
    """Three feeds: fast wire, slow wire and untagged noise."""

    fast = add_feed(conn, "fast_wire", role="wire", status="alive")
    slow = add_feed(conn, "slow_wire", role="wire", status="alive")
    noise = add_feed(conn, "noise_feed", role="context", status="dead")
    for index, day in enumerate(MOVE_DAYS):
        start = at(day, 4, 0)
        insert_move(conn, "gold", start, float(10 - index))
        for variant in range(2):
            title = f"Gold jumps on synthetic catalyst item{index} variant{variant}"
            add_item(
                conn,
                fast,
                title,
                pub=start + timedelta(minutes=2 + variant),
                first_seen=start + timedelta(minutes=3 + variant),
                commodities=("gold",),
                n=index * 2 + variant,
            )
            add_item(
                conn,
                slow,
                title,
                pub=start + timedelta(minutes=3 + variant),
                first_seen=start + timedelta(minutes=63 + variant),
                commodities=("gold",),
                n=index * 2 + variant,
            )
            add_item(
                conn,
                noise,
                f"Synthetic unrelated story {index}-{variant}",
                pub=start + timedelta(minutes=5 + variant),
                first_seen=start + timedelta(minutes=6 + variant),
                commodities=(),
                n=index * 2 + variant,
            )
    return fast, slow, noise


def add_feedback_table(conn, ratings: Sequence[str] = ()) -> None:
    conn.execute(
        """
        CREATE TABLE email_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email_id INTEGER,
            rating TEXT NOT NULL
        )
        """
    )
    for index, rating in enumerate(ratings):
        conn.execute(
            "INSERT INTO email_feedback (email_id, rating) VALUES (?, ?)",
            (index + 1, rating),
        )
    conn.commit()


def run_eval_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "commodities.eval", *args],
        cwd=str(cwd or support.ROOT),
        env=support.clean_env(),
        capture_output=True,
        text=True,
        timeout=90,
    )


__all__ = [
    "END",
    "MOVE_DAYS",
    "add_analysis",
    "add_feedback_table",
    "add_feed",
    "add_item",
    "add_trigger",
    "at",
    "default_analyst",
    "default_context",
    "insert_move",
    "iso",
    "make_db",
    "run_eval_cli",
    "seed_bakeoff_feeds",
    "seed_ten_moves",
]
