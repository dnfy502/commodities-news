"""Schema v1 -> v2 -> v3 -> v4 -> v5 migration, idempotency and round-trips."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import _support  # noqa: F401  (adds src/ to sys.path)

from commodities.db import (
    SCHEMA_VERSION,
    get_trigger,
    init_db,
    insert_analysis,
    insert_event,
    insert_trigger,
    migrate,
    schema_version,
    update_trigger_status,
)
from commodities.models import Event, Trigger
from commodities.timeutil import parse_utc

V2_COLUMNS = {
    "session_id",
    "cost_usd",
    "allowance_usd",
    "billing_source",
    "transport",
    "request_id",
    "latency_ms",
    "fallback",
}

V3_ANALYSES_COLUMNS = {"requests_json"}
V3_TRIGGER_COLUMNS = {"event_id"}
V4_EMAIL_COLUMNS = {"html_body"}

V1_SCHEMA = """
CREATE TABLE schema_meta (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    value TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
INSERT INTO schema_meta (key, value) VALUES ('schema_version', '1');
CREATE TABLE analyses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger_id INTEGER,
    context_json TEXT NOT NULL,
    analyst_json TEXT,
    verifier_json TEXT,
    model_analyst TEXT NOT NULL,
    model_verifier TEXT NOT NULL,
    verdict TEXT,
    retries INTEGER NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
INSERT INTO analyses (context_json, model_analyst, model_verifier, verdict)
VALUES ('{"trigger": "v1"}', 'old-analyst', 'old-verifier', 'pass');
CREATE TABLE triggers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instrument TEXT NOT NULL,
    kind TEXT NOT NULL,
    window_start_utc TEXT NOT NULL,
    window_end_utc TEXT NOT NULL,
    return_pct REAL NOT NULL,
    threshold_used REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    scheduled_utc TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'other',
    status TEXT NOT NULL DEFAULT 'scheduled',
    instruments TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
"""

V2_SCHEMA = """
CREATE TABLE schema_meta (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    value TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
INSERT INTO schema_meta (key, value) VALUES ('schema_version', '2');
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    scheduled_utc TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'other',
    status TEXT NOT NULL DEFAULT 'scheduled',
    instruments TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
CREATE TABLE analyses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger_id INTEGER,
    context_json TEXT NOT NULL,
    analyst_json TEXT,
    verifier_json TEXT,
    model_analyst TEXT NOT NULL,
    model_verifier TEXT NOT NULL,
    verdict TEXT,
    retries INTEGER NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    session_id TEXT NOT NULL DEFAULT '',
    cost_usd REAL NOT NULL DEFAULT 0,
    allowance_usd REAL NOT NULL DEFAULT 0,
    billing_source TEXT NOT NULL DEFAULT '',
    transport TEXT NOT NULL DEFAULT '',
    request_id TEXT,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    fallback INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
INSERT INTO analyses (context_json, model_analyst, model_verifier, verdict, session_id)
VALUES ('{"trigger": "v2"}', 'v2-analyst', 'v2-verifier', 'pass', 'ses_v2');
CREATE TABLE triggers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instrument TEXT NOT NULL,
    kind TEXT NOT NULL,
    window_start_utc TEXT NOT NULL,
    window_end_utc TEXT NOT NULL,
    return_pct REAL NOT NULL,
    threshold_used REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
INSERT INTO triggers (instrument, kind, window_start_utc, window_end_utc, return_pct, threshold_used)
VALUES ('gold', 'price', '2026-11-17T04:30:00Z', '2026-11-17T05:00:00Z', 1.2, 0.6);
"""

V3_SCHEMA = """
CREATE TABLE schema_meta (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    value TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
INSERT INTO schema_meta (key, value) VALUES ('schema_version', '3');
CREATE TABLE emails (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    analysis_id INTEGER,
    kind TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    recipients TEXT NOT NULL,
    sent_utc TEXT,
    status TEXT NOT NULL DEFAULT 'draft',
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
INSERT INTO emails (kind, subject, body, recipients, status)
VALUES ('alert', '[Commodities] Gold -1.4% in 30 min | driver: Fed', 'MOVE\n- Gold -1.4%', '["reader@example.com"]', 'sent');
"""


V4_SCHEMA = """
CREATE TABLE schema_meta (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    value TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
INSERT INTO schema_meta (key, value) VALUES ('schema_version', '4');
INSERT INTO schema_meta (key, value) VALUES ('application', 'commodities-news');
CREATE TABLE items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    feed_id INTEGER NOT NULL,
    guid TEXT NOT NULL,
    link TEXT NOT NULL,
    link_hash TEXT NOT NULL,
    title TEXT NOT NULL,
    title_norm TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    pub_utc TEXT,
    first_seen_utc TEXT NOT NULL,
    commodities TEXT NOT NULL DEFAULT '[]',
    themes TEXT NOT NULL DEFAULT '[]',
    is_backlog INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (guid),
    UNIQUE (link_hash)
);
INSERT INTO items (feed_id, guid, link, link_hash, title, title_norm, first_seen_utc)
VALUES (1, 'v4-item', 'https://example.com/v4', 'v4-hash', 'V4 gold headline', 'v4 gold headline', '2026-11-17T10:00:00Z');
CREATE TABLE analyses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger_id INTEGER,
    context_json TEXT NOT NULL,
    analyst_json TEXT,
    verifier_json TEXT,
    model_analyst TEXT NOT NULL,
    model_verifier TEXT NOT NULL,
    verdict TEXT,
    retries INTEGER NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    session_id TEXT NOT NULL DEFAULT '',
    cost_usd REAL NOT NULL DEFAULT 0,
    allowance_usd REAL NOT NULL DEFAULT 0,
    billing_source TEXT NOT NULL DEFAULT '',
    transport TEXT NOT NULL DEFAULT '',
    request_id TEXT,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    fallback INTEGER NOT NULL DEFAULT 0,
    requests_json TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
INSERT INTO analyses (context_json, model_analyst, model_verifier, verdict)
VALUES ('{"trigger": "v4"}', 'v4-analyst', 'v4-verifier', 'pass');
CREATE TRIGGER trg_items_append_only
BEFORE UPDATE ON items
BEGIN
    SELECT RAISE(ABORT, 'items is append-only; insert a correction row instead');
END;
CREATE TRIGGER trg_analyses_append_only
BEFORE UPDATE ON analyses
BEGIN
    SELECT RAISE(ABORT, 'analyses is append-only; insert a correction row instead');
END;
"""


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})")}


class MigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_fresh_database_is_v5_with_all_columns(self) -> None:
        conn = init_db(self.tmp / "fresh.db")
        try:
            self.assertEqual(schema_version(conn), 5)
            self.assertEqual(SCHEMA_VERSION, 5)
            self.assertTrue(V2_COLUMNS.issubset(columns(conn, "analyses")))
            self.assertTrue(V3_ANALYSES_COLUMNS.issubset(columns(conn, "analyses")))
            self.assertTrue(V3_TRIGGER_COLUMNS.issubset(columns(conn, "triggers")))
            self.assertTrue(V4_EMAIL_COLUMNS.issubset(columns(conn, "emails")))
            indices = {
                str(row["name"])
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
            }
            self.assertIn("idx_triggers_instrument_created", indices)
            self.assertIn("uq_triggers_event_instrument", indices)
        finally:
            conn.close()

    def test_v1_file_upgrades_in_place_and_preserves_rows(self) -> None:
        path = self.tmp / "v1.db"
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.executescript(V1_SCHEMA)
        conn.commit()
        self.assertEqual(schema_version(conn), 1)
        conn.close()

        conn = init_db(path)
        try:
            self.assertEqual(schema_version(conn), 5)
            self.assertTrue(V2_COLUMNS.issubset(columns(conn, "analyses")))
            self.assertTrue(V3_ANALYSES_COLUMNS.issubset(columns(conn, "analyses")))
            self.assertTrue(V3_TRIGGER_COLUMNS.issubset(columns(conn, "triggers")))
            row = conn.execute("SELECT * FROM analyses").fetchone()
            self.assertEqual(row["verdict"], "pass")
            self.assertEqual(row["model_analyst"], "old-analyst")
            self.assertEqual(row["session_id"], "")
            self.assertEqual(row["fallback"], 0)
            self.assertEqual(row["cost_usd"], 0)
            self.assertIsNone(row["requests_json"])
            email = conn.execute("SELECT * FROM emails").fetchone()
            if email is not None:
                self.assertIsNone(email["html_body"])
        finally:
            conn.close()

    def test_v2_file_upgrades_in_place_and_preserves_rows(self) -> None:
        path = self.tmp / "v2.db"
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.executescript(V2_SCHEMA)
        conn.commit()
        self.assertEqual(schema_version(conn), 2)
        conn.close()

        conn = init_db(path)
        try:
            self.assertEqual(schema_version(conn), 5)
            self.assertTrue(V3_ANALYSES_COLUMNS.issubset(columns(conn, "analyses")))
            self.assertTrue(V3_TRIGGER_COLUMNS.issubset(columns(conn, "triggers")))
            analysis = conn.execute("SELECT * FROM analyses").fetchone()
            self.assertEqual(analysis["session_id"], "ses_v2")
            self.assertEqual(analysis["model_analyst"], "v2-analyst")
            self.assertIsNone(analysis["requests_json"])
            trigger = conn.execute("SELECT * FROM triggers").fetchone()
            self.assertEqual(trigger["instrument"], "gold")
            self.assertIsNone(trigger["event_id"])
            email = conn.execute("SELECT * FROM emails").fetchone()
            if email is not None:
                self.assertIsNone(email["html_body"])
        finally:
            conn.close()

    def test_v3_emails_gain_a_nullable_html_body_and_keep_rows(self) -> None:
        path = self.tmp / "v3.db"
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.executescript(V3_SCHEMA)
        conn.commit()
        self.assertEqual(schema_version(conn), 3)
        conn.close()

        conn = init_db(path)
        try:
            self.assertEqual(schema_version(conn), 5)
            self.assertIn("html_body", columns(conn, "emails"))
            email = conn.execute("SELECT * FROM emails").fetchone()
            self.assertEqual(email["subject"], "[Commodities] Gold -1.4% in 30 min | driver: Fed")
            self.assertEqual(email["body"], "MOVE\n- Gold -1.4%")
            self.assertEqual(email["status"], "sent")
            self.assertIsNone(email["html_body"])
            # A second migration is a no-op and does not lose the row.
            self.assertEqual(migrate(conn), 5)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0], 1)
        finally:
            conn.close()

    def test_v4_facts_and_append_only_triggers_survive_v5(self) -> None:
        path = self.tmp / "v4.db"
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.executescript(V4_SCHEMA)
        conn.commit()
        self.assertEqual(schema_version(conn), 4)
        conn.close()

        conn = init_db(path)
        try:
            self.assertEqual(schema_version(conn), 5)
            tables = {
                str(row["name"])
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            self.assertTrue({"memory_facts", "memory_meta", "agent_traces"}.issubset(tables))
            self.assertEqual(
                conn.execute("SELECT title FROM items").fetchone()["title"], "V4 gold headline"
            )
            self.assertEqual(
                conn.execute("SELECT context_json FROM analyses").fetchone()["context_json"],
                '{"trigger": "v4"}',
            )
            triggers = {
                str(row["name"])
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
            }
            self.assertIn("trg_items_append_only", triggers)
            self.assertIn("trg_analyses_append_only", triggers)
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE items SET title = 'changed'")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE analyses SET verdict = 'fail'")
            # New v5 tables accept rows after the in-place upgrade.
            conn.execute(
                """
                INSERT INTO memory_facts (
                    scope, horizon, summary, sentiment, first_seen_utc,
                    last_confirmed_utc, status, updated_utc
                ) VALUES ('gold', 'structural', 'central-bank demand', 'bullish',
                          '2026-11-17T10:00:00Z', '2026-11-17T10:00:00Z', 'active',
                          '2026-11-17T10:00:00Z')
                """
            )
            conn.execute(
                """
                INSERT INTO agent_traces (
                    ts_utc, agent_role, model, prompt_json, ok
                ) VALUES ('2026-11-17T10:00:00Z', 'analyst', 'deepseek-v4.1-flash',
                          '{"messages": []}', 1)
                """
            )
            conn.commit()
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM agent_traces").fetchone()[0], 1)
            self.assertEqual(migrate(conn), 5)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 1)
        finally:
            conn.close()

    def test_event_trigger_uniqueness_is_event_scoped(self) -> None:
        conn = init_db(self.tmp / "event-unique.db")
        try:
            event_id = insert_event(
                conn,
                Event(
                    name="FOMC statement",
                    scheduled_utc=parse_utc("2026-11-17T05:00:00Z"),
                    kind="fomc",
                ),
            )
            trigger = Trigger(
                instrument="gold",
                kind="event",
                window_start_utc=parse_utc("2026-11-17T04:30:00Z"),
                window_end_utc=parse_utc("2026-11-17T05:00:00Z"),
                return_pct=1.0,
                threshold_used=0.3,
                event_id=event_id,
            )
            insert_trigger(conn, trigger)
            with self.assertRaises(sqlite3.IntegrityError):
                insert_trigger(conn, trigger)
            # A different event may use the same instrument and window.
            other_id = insert_event(
                conn,
                Event(
                    name="CPI release",
                    scheduled_utc=parse_utc("2026-11-17T05:00:00Z"),
                    kind="fred_release",
                ),
            )
            insert_trigger(
                conn,
                Trigger(
                    instrument="gold",
                    kind="event",
                    window_start_utc=trigger.window_start_utc,
                    window_end_utc=trigger.window_end_utc,
                    return_pct=1.0,
                    threshold_used=0.3,
                    event_id=other_id,
                ),
            )
            # Price triggers (event_id NULL) are not constrained.
            insert_trigger(
                conn,
                Trigger(
                    instrument="gold",
                    kind="price",
                    window_start_utc=trigger.window_start_utc,
                    window_end_utc=trigger.window_end_utc,
                    return_pct=1.0,
                    threshold_used=0.6,
                ),
            )
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM triggers").fetchone()[0], 3)
        finally:
            conn.close()

    def test_second_migrate_is_a_no_op(self) -> None:
        path = self.tmp / "v1-second.db"
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.executescript(V1_SCHEMA)
        conn.commit()

        self.assertEqual(migrate(conn), 5)
        after_first = columns(conn, "analyses")
        self.assertEqual(migrate(conn), 5)
        self.assertEqual(columns(conn, "analyses"), after_first)
        self.assertEqual(schema_version(conn), 5)
        conn.close()

    def test_analysis_and_trigger_round_trip(self) -> None:
        conn = init_db(self.tmp / "roundtrip.db")
        try:
            trigger_id = insert_trigger(
                conn,
                Trigger(
                    instrument="gold",
                    kind="price",
                    window_start_utc=parse_utc("2026-11-17T04:30:00Z"),
                    window_end_utc=parse_utc("2026-11-17T05:00:00Z"),
                    return_pct=1.2,
                    threshold_used=0.6,
                ),
            )
            trigger = get_trigger(conn, trigger_id)
            self.assertIsNotNone(trigger)
            assert trigger is not None
            self.assertEqual(trigger.instrument, "gold")
            self.assertEqual(trigger.status, "pending")

            update_trigger_status(conn, trigger_id, "analyzed")
            self.assertEqual(get_trigger(conn, trigger_id).status, "analyzed")  # type: ignore[union-attr]

            analysis_id = insert_analysis(
                conn,
                trigger_id=trigger_id,
                context_json={"trigger": {"instrument": "gold"}},
                analyst_json={"no_clear_driver": False},
                verifier_json={"verdict": "pass", "issues": [], "bullets": ["x [H1]"]},
                model_analyst="deepseek-v4.1-flash",
                model_verifier="deepseek-v4.1-flash",
                verdict="pass",
                retries=1,
                tokens_in=120,
                tokens_out=40,
                session_id="ses_test123",
                cost_usd=0.0,
                allowance_usd=0.004,
                billing_source="opencode_go",
                transport="opencode_go",
                request_id="req-1",
                latency_ms=321,
                fallback=0,
                requests_json={"version": 1, "attempts": [{"role": "analyst"}]},
                now=parse_utc("2026-11-17T05:00:00Z"),
            )
            row = conn.execute("SELECT * FROM analyses WHERE id = ?", (analysis_id,)).fetchone()
            self.assertEqual(row["trigger_id"], trigger_id)
            self.assertEqual(row["session_id"], "ses_test123")
            self.assertAlmostEqual(float(row["allowance_usd"]), 0.004)
            self.assertEqual(row["billing_source"], "opencode_go")
            self.assertEqual(row["transport"], "opencode_go")
            self.assertEqual(row["request_id"], "req-1")
            self.assertEqual(row["latency_ms"], 321)
            self.assertEqual(row["fallback"], 0)
            self.assertEqual(json.loads(row["requests_json"])["attempts"][0]["role"], "analyst")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
