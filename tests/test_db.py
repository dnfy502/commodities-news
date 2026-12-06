from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import _support  # noqa: F401

from commodities.config import FeedConfig
from commodities.db import (
    SCHEMA_VERSION,
    SchemaError,
    connect,
    count_rows,
    get_meta,
    init_db,
    insert_analysis,
    insert_email,
    insert_item,
    insert_observation,
    insert_price_tick,
    open_initialized,
    schema_version,
    set_meta,
    sync_feeds,
)
from commodities.models import EmailMessage, FeedItem, Observation, Tick
from commodities.timeutil import parse_utc

EXPECTED_TABLES = {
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
#: v5 tables.  ``memory_meta`` is keyed by ``key`` and ``agent_traces`` is an
#: append-only audit log, so neither follows the ``id`` + ``created_at`` shape.
V5_TABLES = {"memory_facts", "memory_meta", "agent_traces"}


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "test.db"
        self.conn = init_db(self.db_path)
        self.feed_id = sync_feeds(
            self.conn,
            [FeedConfig(name="wire", url="https://example.com/rss", role="wire", enabled=True)],
        )["wire"]

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_schema_version_and_meta(self) -> None:
        self.assertEqual(schema_version(self.conn), SCHEMA_VERSION)
        self.assertEqual(SCHEMA_VERSION, 5)
        meta = {
            row["key"]: row["value"]
            for row in self.conn.execute("SELECT key, value FROM schema_meta")
        }
        self.assertEqual(meta["time_format"], "utc-z")
        self.assertEqual(meta["application"], "commodities-news")

    def test_wal_and_foreign_keys(self) -> None:
        journal = self.conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(journal.lower(), "wal")
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_operational_meta_round_trips_without_a_schema_bump(self) -> None:
        self.assertIsNone(get_meta(self.conn, "poller_last:cftc_cot"))
        set_meta(
            self.conn,
            "poller_last:cftc_cot",
            "2026-11-20T20:30:00Z",
            now=parse_utc("2026-11-20T20:30:00Z"),
        )
        self.assertEqual(get_meta(self.conn, "poller_last:cftc_cot"), "2026-11-20T20:30:00Z")
        set_meta(
            self.conn,
            "poller_last:cftc_cot",
            "2026-11-20T20:40:00Z",
            now=parse_utc("2026-11-20T20:40:00Z"),
        )
        self.assertEqual(get_meta(self.conn, "poller_last:cftc_cot"), "2026-11-20T20:40:00Z")
        self.assertEqual(schema_version(self.conn), SCHEMA_VERSION)

    def test_all_spec_tables_exist(self) -> None:
        tables = {
            row["name"]
            for row in self.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        self.assertTrue(EXPECTED_TABLES.issubset(tables), EXPECTED_TABLES - tables)
        self.assertTrue(V5_TABLES.issubset(tables), V5_TABLES - tables)

    def test_v5_tables_have_the_documented_columns(self) -> None:
        fact_columns = {
            row["name"]: row for row in self.conn.execute("PRAGMA table_info(memory_facts)")
        }
        self.assertEqual(
            set(fact_columns),
            {
                "id",
                "scope",
                "horizon",
                "summary",
                "sentiment",
                "source_item_id",
                "first_seen_utc",
                "last_confirmed_utc",
                "expires_at_utc",
                "status",
                "superseded_by",
                "updated_utc",
            },
        )
        trace_columns = {
            row["name"]: row for row in self.conn.execute("PRAGMA table_info(agent_traces)")
        }
        self.assertEqual(
            set(trace_columns),
            {
                "id",
                "ts_utc",
                "cycle_run_id",
                "agent_role",
                "trigger_id",
                "instrument",
                "model",
                "attempt",
                "prompt_json",
                "response_text",
                "parsed_json",
                "verdict_or_ops",
                "input_tokens",
                "output_tokens",
                "reasoning_tokens",
                "cost_usd",
                "latency_ms",
                "ok",
                "error",
            },
        )
        meta_columns = {
            row["name"]: row for row in self.conn.execute("PRAGMA table_info(memory_meta)")
        }
        self.assertEqual(set(meta_columns), {"key", "value", "updated_utc"})

    def test_every_table_has_integer_pk_and_created_at(self) -> None:
        for table in EXPECTED_TABLES:
            columns = {
                row["name"]: row
                for row in self.conn.execute(f"PRAGMA table_info({table})")
            }
            self.assertIn("id", columns, table)
            self.assertEqual(columns["id"]["pk"], 1, table)
            self.assertIn("INT", columns["id"]["type"].upper(), table)
            self.assertIn("created_at", columns, table)

    def test_item_dedupe_on_guid_and_link_hash(self) -> None:
        item = FeedItem(
            feed_name="wire",
            guid="guid-1",
            link="https://example.com/story-one",
            title="Gold rises",
            description="Synthetic item",
            pub_utc=parse_utc("2026-11-18T03:00:00Z"),
            first_seen_utc=parse_utc("2026-11-18T03:01:00Z"),
            commodities=("gold",),
            themes=("fed",),
        )
        first = insert_item(self.conn, self.feed_id, item, now="2026-11-18T03:02:00Z")
        self.assertIsNotNone(first)
        duplicate_guid = FeedItem(
            feed_name="wire", guid="guid-1", link="https://example.com/other", title="Same guid"
        )
        self.assertIsNone(insert_item(self.conn, self.feed_id, duplicate_guid))
        duplicate_link = FeedItem(
            feed_name="wire", guid="guid-2", link="https://example.com/story-one/", title="Same link"
        )
        self.assertIsNone(insert_item(self.conn, self.feed_id, duplicate_link))
        self.assertEqual(count_rows(self.conn, "items"), 1)
        row = self.conn.execute("SELECT * FROM items").fetchone()
        self.assertEqual(row["commodities"], '["gold"]')
        self.assertTrue(row["created_at"].endswith("Z"))
        self.assertEqual(row["first_seen_utc"], "2026-11-18T03:01:00Z")

    def test_email_round_trip_keeps_plain_and_html_bodies(self) -> None:
        message = EmailMessage(
            kind="alert",
            subject="[Commodities] Gold -1.4% in 30 min | driver: Fed",
            body="MOVE\n- Gold -1.4% (30 min to 21:35 IST).\n",
            html_body="<!DOCTYPE html><html><body><p>Gold -1.4%</p></body></html>",
            recipients=("reader@example.com",),
            sender="sender@example.com",
            status="dry_run",
        )
        email_id = insert_email(self.conn, message, now=parse_utc("2026-11-17T16:05:00Z"))
        row = self.conn.execute("SELECT * FROM emails WHERE id = ?", (email_id,)).fetchone()
        self.assertEqual(row["body"], message.body)
        self.assertEqual(row["html_body"], message.html_body)

    def test_price_tick_unique_on_instrument_ts_source(self) -> None:
        tick = Tick(
            instrument="gold",
            ts_utc=parse_utc("2026-11-18T03:00:00Z"),
            price=60000.0,
            source="replay",
        )
        self.assertIsNotNone(insert_price_tick(self.conn, tick))
        self.assertIsNone(insert_price_tick(self.conn, tick))
        other_source = Tick(instrument="gold", ts_utc=tick.ts_utc, price=60001.0, source="kite")
        self.assertIsNotNone(insert_price_tick(self.conn, other_source))
        self.assertEqual(count_rows(self.conn, "price_ticks"), 2)

    def test_raw_fact_tables_are_append_only(self) -> None:
        item = FeedItem(feed_name="wire", guid="g", link="https://example.com/a", title="A")
        insert_item(self.conn, self.feed_id, item)
        insert_price_tick(
            self.conn,
            Tick(instrument="gold", ts_utc=parse_utc("2026-11-18T03:00:00Z"), price=60000.0, source="test"),
        )
        insert_observation(
            self.conn,
            Observation(
                series="test_series",
                as_of_utc=parse_utc("2026-11-18T00:00:00Z"),
                value=1.0,
                source="test",
            ),
        )
        insert_analysis(self.conn, context_json={"trigger": "test"}, model_analyst="a", model_verifier="v")
        for sql in (
            "UPDATE items SET title = 'changed'",
            "UPDATE price_ticks SET price = 1",
            "UPDATE observations SET value = 1",
            "UPDATE analyses SET verdict = 'pass'",
            "DELETE FROM items",
            "DELETE FROM price_ticks",
            "DELETE FROM observations",
            "DELETE FROM analyses",
        ):
            with self.assertRaises(sqlite3.IntegrityError):
                self.conn.execute(sql)

    def test_foreign_key_enforced(self) -> None:
        item = FeedItem(feed_name="wire", guid="g", link="https://example.com/a", title="A")
        with self.assertRaises(sqlite3.IntegrityError):
            insert_item(self.conn, 9999, item)

    def test_init_db_is_idempotent(self) -> None:
        self.conn.close()
        self.conn = init_db(self.db_path)
        self.assertEqual(schema_version(self.conn), SCHEMA_VERSION)
        self.assertEqual(count_rows(self.conn, "feeds"), 1)

    def test_open_initialized_missing_database(self) -> None:
        with self.assertRaises(FileNotFoundError):
            open_initialized(self.tmp / "missing.db")

    def test_open_uninitialised_database_raises_schema_error(self) -> None:
        path = self.tmp / "empty.db"
        connect(path, create=True).close()
        with self.assertRaises(SchemaError):
            open_initialized(path)

    def test_indices_exist(self) -> None:
        indices = {
            row["name"]
            for row in self.conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        self.assertIn("idx_items_pub", indices)
        self.assertIn("idx_items_backlog", indices)
        self.assertIn("idx_price_ticks_instrument_ts", indices)
        self.assertIn("idx_observations_series_asof", indices)
        self.assertIn("idx_run_log_component", indices)
        self.assertIn("idx_memory_facts_scope_status", indices)
        self.assertIn("idx_memory_facts_status_expiry", indices)
        self.assertIn("idx_agent_traces_role_ts", indices)
        self.assertIn("idx_agent_traces_trigger", indices)


if __name__ == "__main__":
    unittest.main()
