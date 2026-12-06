"""Shared helpers for the brief and heartbeat tests.

This module deliberately contains no ``TestCase`` classes; ``unittest`` imports
it as a support module.  Every helper uses a temporary database and never
touches the network, the real outbox or ``var/``.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from unittest import mock

import _support as support

from commodities.config import AppConfig, load_config
from commodities.db import (
    init_db,
    insert_analysis,
    insert_email,
    insert_event,
    insert_observation,
    insert_price_ticks,
    insert_trigger,
)
from commodities.mail.mailer import MailResult
from commodities.models import (
    EmailMessage,
    Event,
    Observation,
    Tick,
    Trigger,
)
from commodities.runlog import run_log
from commodities.timeutil import parse_utc

UTC = timezone.utc
FIXTURE_DIR = support.ROOT / "fixtures" / "brief"
READERS = ("recipient@example.com", "second-reader@example.com")
SENDER = "sender@example.com"
SESSION = {"start": "09:00", "end": "23:30", "timezone": "Asia/Kolkata"}
FLOORS = {"gold": 0.6, "silver": 1.2, "copper": 1.0, "crude": 1.5}


def instruments_config() -> dict[str, Any]:
    return {
        name: {
            "display_name": name.title(),
            "kite_symbol": f"{name.upper()}_FRONT",
            "floor_pct": floor,
            "cooldown_minutes": 60,
            "enabled": True,
            "aliases": [],
            "session": dict(SESSION),
        }
        for name, floor in FLOORS.items()
    }


def full_config(**overrides: Any) -> dict[str, Any]:
    """A four-instrument config with no feeds (heartbeat tests opt in)."""

    data = support.base_config()
    data["instruments"] = instruments_config()
    data["feeds"] = []
    data["recipients"] = {"sender": SENDER, "to": list(READERS), "cc": []}
    data.update(overrides)
    return data


def limits(**overrides: Any) -> dict[str, Any]:
    base = dict(support.base_config()["limits"])
    base.update(overrides)
    return base


def load_test_config(tmp_path: Path, **overrides: Any) -> AppConfig:
    """Write and load a config under ``tmp_path`` with no ambient DB override."""

    path = support.write_config(tmp_path, full_config(**overrides))
    with mock.patch.dict(os.environ, {"COMMODITIES_DB": ""}):
        return load_config(path, load_env=False)


def make_db(tmp_path: Path):
    return init_db(tmp_path / "var" / "test.db")


def at(day: int, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, second, tzinfo=UTC)


def add_ticks(
    conn,
    instrument: str,
    points: Sequence[tuple[datetime, float]],
    *,
    source: str = "csv_replay",
    now: datetime | None = None,
) -> None:
    ticks = [Tick(instrument=instrument, ts_utc=when, price=price, source=source) for when, price in points]
    insert_price_ticks(conn, ticks, now=now or points[0][0])


def add_event(
    conn,
    name: str,
    when: datetime,
    *,
    kind: str = "other",
    status: str = "scheduled",
    instruments: Sequence[str] = (),
    now: datetime | None = None,
) -> int:
    return insert_event(
        conn,
        Event(
            name=name,
            scheduled_utc=when,
            kind=kind,
            status=status,
            instruments=tuple(instruments),
        ),
        now=now or when,
    )


def add_observation(
    conn,
    series: str,
    as_of: datetime,
    value: float,
    *,
    first_seen: datetime | None = None,
    unit: str = "",
    source: str = "Synthetic",
    published: datetime | None = None,
    now: datetime | None = None,
) -> int:
    return insert_observation(
        conn,
        Observation(
            series=series,
            as_of_utc=as_of,
            value=value,
            unit=unit,
            source=source,
            published_utc=published,
        ),
        now=now or first_seen or as_of,
    )


def add_run(
    conn,
    component: str,
    when: datetime,
    *,
    ok: bool = True,
    status: str = "sent",
    detail: Mapping[str, Any] | None = None,
    failure: str = "synthetic failure",
) -> int:
    payload = dict(detail or {})
    payload.setdefault("status", status)
    with run_log(conn, component, now=when, detail=payload) as entry:
        if not ok:
            entry.mark_failed(failure)
        else:
            entry.update({"status": status})
        return entry.id


def add_email(
    conn,
    when: datetime,
    *,
    kind: str = "brief",
    subject: str | None = None,
    status: str = "sent",
    error: str | None = None,
    body: str = "synthetic body",
) -> int:
    message = EmailMessage(
        kind=kind,  # type: ignore[arg-type]
        subject=subject or f"[{kind.title()}] sample",
        body=body,
        recipients=(READERS[0],),
        sender=SENDER,
        status=status,  # type: ignore[arg-type]
        sent_utc=when,
        error=error,
    )
    return insert_email(conn, message, now=when)


def context_pack(
    instrument: str,
    when: datetime,
    *,
    item_id: str = "H1",
    event_id: str = "E1",
    data_id: str = "D1",
) -> dict[str, Any]:
    return {
        "trigger": {
            "instrument": instrument,
            "move_pct": -1.2,
            "window_utc": [
                (when - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                when.strftime("%Y-%m-%dT%H:%M:%SZ"),
            ],
        },
        "prices": [],
        "items": [
            {
                "id": item_id,
                "source": "Synthetic Wire",
                "pub_utc": (when - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "seen_utc": (when - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "title": "Synthetic headline used only for offline tests",
                "text": "Synthetic description.",
            }
        ],
        "data": [
            {
                "id": data_id,
                "series": "COMEX gold registered stocks",
                "value": 1234.5,
                "change": -12.0,
                "as_of_utc": (when - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "unit": "oz",
                "source": "CME",
            }
        ],
        "events": [
            {
                "id": event_id,
                "name": "FOMC statement",
                "time_utc": (when - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "kind": "central_bank",
            }
        ],
    }


def add_analysis(
    conn,
    instrument: str,
    when: datetime,
    *,
    bullets: Sequence[str] | None = None,
    verdict: str = "pass",
    analyst_claim: str | None = None,
    analyst_cites: Sequence[str] = ("E1",),
    context: Mapping[str, Any] | None = None,
    fallback: bool | None = None,
) -> int:
    """Insert one trigger + analysis with a real citable context pack."""

    trigger_id = insert_trigger(
        conn,
        Trigger(
            instrument=instrument,
            kind="price",
            window_start_utc=when - timedelta(minutes=30),
            window_end_utc=when,
            return_pct=-1.2,
            threshold_used=0.6,
        ),
        now=when,
    )
    pack = dict(context or context_pack(instrument, when))
    if bullets is None:
        bullets = (
            f"{instrument.title()} moved after the Fed statement [{pack['events'][0]['id']}].",
            f"The dollar moved in the same window [{pack['items'][0]['id']}].",
        )
    verifier = {
        "verdict": "pass" if verdict == "pass" else "fail",
        "issues": [],
        "bullets": list(bullets),
    }
    analyst = {
        "no_clear_driver": False,
        "summary": "Synthetic analyst summary.",
        "drivers": [
            {
                "rank": 1,
                "claim": analyst_claim or f"{instrument.title()} moved on the Fed statement.",
                "cites": list(analyst_cites),
                "timing": "before",
                "confidence": "high",
            }
        ],
        "other_instruments": "",
        "unknowns": [],
    }

    if fallback is None:
        return insert_analysis(
            conn,
            trigger_id=trigger_id,
            context_json=json.dumps(pack),
            model_analyst="synthetic-analyst",
            model_verifier="synthetic-verifier",
            analyst_json=json.dumps(analyst),
            verifier_json=json.dumps(verifier),
            verdict=verdict,
            now=when,
        )

    # Optional future column.  append-only triggers do not block INSERT/ALTER,
    # so a test can prove the query adapts without a schema migration.
    columns = {
        str(row["name"]).casefold()
        for row in conn.execute("PRAGMA table_info(analyses)").fetchall()
    }
    if "fallback" not in columns:
        conn.execute("ALTER TABLE analyses ADD COLUMN fallback INTEGER NOT NULL DEFAULT 0")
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
            json.dumps(pack),
            json.dumps(analyst),
            json.dumps(verifier),
            "synthetic-analyst",
            "synthetic-verifier",
            verdict,
            when.strftime("%Y-%m-%dT%H:%M:%SZ"),
            1 if fallback else 0,
        ),
    )
    conn.commit()
    return int(cursor.lastrowid)


def read_seed(name: str) -> dict[str, Any]:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def load_brief_seed(conn, seed: Mapping[str, Any]) -> None:
    """Materialise ``fixtures/brief/brief_seed.json`` into a temp database."""

    for previous in seed.get("previous_briefs", []):
        add_run(
            conn,
            f"brief:{previous['kind']}",
            parse_utc(previous["started_utc"]),
            status=previous.get("status", "sent"),
        )
    for raw in seed.get("price_ticks", []):
        insert_price_ticks(
            conn,
            [
                Tick(
                    instrument=raw["instrument"],
                    ts_utc=parse_utc(raw["ts_utc"]),
                    price=float(raw["price"]),
                    source=raw.get("source", "csv_replay"),
                )
            ],
            now=parse_utc(seed["now"]),
        )
    for raw in seed.get("events", []):
        insert_event(
            conn,
            Event(
                name=raw["name"],
                scheduled_utc=parse_utc(raw["scheduled_utc"]),
                kind=raw.get("kind", "other"),
                status=raw.get("status", "scheduled"),
            ),
            now=parse_utc(seed["now"]),
        )
    for raw in seed.get("observations", []):
        insert_observation(
            conn,
            Observation(
                series=raw["series"],
                as_of_utc=parse_utc(raw["as_of_utc"]),
                value=float(raw["value"]),
                unit=raw.get("unit", ""),
                source=raw.get("source", ""),
                published_utc=parse_utc(raw["as_of_utc"]),
            ),
            now=parse_utc(raw.get("first_seen_utc", raw["as_of_utc"])),
        )
    for raw in seed.get("analyses", []):
        created = parse_utc(raw["created_at"])
        trigger_id = insert_trigger(
            conn,
            Trigger(
                instrument=raw["instrument"],
                kind="price",
                window_start_utc=created - timedelta(minutes=30),
                window_end_utc=created,
                return_pct=float(raw.get("return_pct", -1.0)),
                threshold_used=0.5,
            ),
            now=created,
        )
        insert_analysis(
            conn,
            trigger_id=trigger_id,
            context_json=json.dumps(raw["context"]),
            model_analyst="fixture-analyst",
            model_verifier="fixture-verifier",
            analyst_json=json.dumps(raw.get("analyst")),
            verifier_json=json.dumps(raw.get("verifier")),
            verdict=raw.get("verdict", "pass"),
            now=created,
        )


def load_heartbeat_seed(conn, seed: Mapping[str, Any]) -> None:
    """Materialise ``fixtures/brief/heartbeat_seed.json`` into a temp database."""

    now = parse_utc(seed["now"])
    for raw in seed.get("price_ticks", []):
        insert_price_ticks(
            conn,
            [
                Tick(
                    instrument=raw["instrument"],
                    ts_utc=parse_utc(raw["ts_utc"]),
                    price=float(raw["price"]),
                    source=raw.get("source", "csv_replay"),
                )
            ],
            now=now,
        )
    for raw in seed.get("feeds", []):
        conn.execute(
            """
            INSERT INTO feeds (
                name, url, role, enabled, last_status, last_checked_utc,
                newest_item_utc, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                raw["name"],
                raw["url"],
                raw.get("role", "wire"),
                1 if raw.get("enabled", True) else 0,
                raw.get("last_status"),
                raw.get("last_checked_utc"),
                raw.get("newest_item_utc"),
                seed["now"],
            ),
        )
    conn.commit()
    for raw in seed.get("emails", []):
        add_email(
            conn,
            parse_utc(raw["sent_utc"]),
            kind=raw.get("kind", "alert"),
            subject=raw.get("subject"),
            status=raw.get("status", "sent"),
            error=raw.get("error"),
            body=raw.get("body", "synthetic body"),
        )
    for raw in seed.get("run_errors", []):
        add_run(
            conn,
            raw["component"],
            parse_utc(raw["started_utc"]),
            ok=False,
            failure=raw.get("failure_reason", "synthetic failure"),
        )
    spend = seed.get("spend")
    if spend:
        columns = {
            str(row["name"]).casefold()
            for row in conn.execute("PRAGMA table_info(analyses)").fetchall()
        }
        if "cost_usd" not in columns:
            conn.execute("ALTER TABLE analyses ADD COLUMN cost_usd REAL NOT NULL DEFAULT 0")
        if "allowance_usd" not in columns:
            conn.execute("ALTER TABLE analyses ADD COLUMN allowance_usd REAL NOT NULL DEFAULT 0")
        conn.execute(
            """
            INSERT INTO analyses (
                trigger_id, context_json, model_analyst, model_verifier, verdict,
                cost_usd, allowance_usd, created_at
            ) VALUES (NULL, '{}', 'fixture-analyst', 'fixture-verifier', 'pass', ?, ?, ?)
            """,
            (
                float(spend.get("cost_usd", 0.0)),
                float(spend.get("allowance_usd", 0.0)),
                spend.get("created_at", seed["now"]),
            ),
        )
        conn.commit()


class RecordingMailer:
    """A mailer that records messages and never opens a socket."""
    name = "recording"

    def __init__(self, status: str = "sent", error: str = "synthetic send failure") -> None:
        self.status = status
        self.error = error
        self.messages: list[EmailMessage] = []

    def send(self, message: EmailMessage) -> MailResult:
        self.messages.append(message)
        if self.status == "sent":
            message.status = "sent"
            message.error = None
            return MailResult(
                status="sent",
                sent_utc=message.sent_utc or datetime.now(tz=UTC),
                attempts=1,
            )
        if self.status == "failed":
            message.status = "failed"
            message.error = self.error
            return MailResult(
                status="failed",
                sent_utc=message.sent_utc or datetime.now(tz=UTC),
                error=self.error,
                attempts=1,
            )
        # A dry-run-like fake; the real NullMailer is used for file tests.
        message.status = "dry_run"
        return MailResult(
            status="dry_run",
            sent_utc=message.sent_utc or datetime.now(tz=UTC),
            attempts=1,
        )


__all__ = [
    "FLOORS",
    "READERS",
    "RecordingMailer",
    "SENDER",
    "SESSION",
    "UTC",
    "add_analysis",
    "add_email",
    "add_event",
    "add_observation",
    "add_run",
    "add_ticks",
    "at",
    "context_pack",
    "full_config",
    "instruments_config",
    "limits",
    "load_test_config",
    "make_db",
]
