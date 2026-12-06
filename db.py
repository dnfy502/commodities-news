#!/usr/bin/env python3
"""SQLite schema + connection helper for the commodities-news feed evaluation.

Everything the report claims must be derivable from this database.
"""
import os
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "data" / "commodities_news.db"

SCHEMA = """
PRAGMA journal_mode=WAL;

-- one row per feed in feeds_to_test.txt
CREATE TABLE IF NOT EXISTS feeds (
    name             TEXT PRIMARY KEY,
    url              TEXT UNIQUE NOT NULL,
    declared_status  TEXT,
    feed_host        TEXT,
    created_utc      TEXT NOT NULL
);

-- robots.txt result per host, so we can show we respected it
CREATE TABLE IF NOT EXISTS robots (
    host         TEXT PRIMARY KEY,
    fetched_utc  TEXT NOT NULL,
    http_status  INTEGER,
    fetched_ok   INTEGER,
    user_agent   TEXT,
    note         TEXT
);

-- one row per smoke-test poll
CREATE TABLE IF NOT EXISTS smoke_runs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    feed_name         TEXT NOT NULL,
    url               TEXT NOT NULL,
    polled_utc        TEXT NOT NULL,
    robots_ok         INTEGER,
    http_status       INTEGER,
    final_url         TEXT,
    redirect_count    INTEGER,
    redirect_chain    TEXT,
    parse_ok          INTEGER,
    feed_format       TEXT,
    item_count        INTEGER,
    dated_items       INTEGER,
    newest_pubdate_raw TEXT,
    newest_pubdate_utc TEXT,
    newest_age_hours  REAL,
    oldest_pubdate_utc TEXT,
    has_description   INTEGER,
    desc_missing_pct  REAL,
    median_desc_len   INTEGER,
    has_source        INTEGER,
    has_author        INTEGER,
    wrapper_links     INTEGER,
    direct_links      INTEGER,
    same_host_links   INTEGER,
    verdict           TEXT,
    notes             TEXT,
    error             TEXT,
    FOREIGN KEY (feed_name) REFERENCES feeds(name)
);

-- one row per item captured during the smoke test (backlog by definition)
CREATE TABLE IF NOT EXISTS smoke_items (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    smoke_run_id   INTEGER NOT NULL,
    feed_name      TEXT NOT NULL,
    guid           TEXT,
    title          TEXT,
    link           TEXT,
    pubdate_raw    TEXT,
    pubdate_utc    TEXT,
    first_seen_utc TEXT NOT NULL,
    desc_chars     INTEGER,
    desc_text      TEXT,
    has_desc       INTEGER,
    has_source     INTEGER,
    has_author    INTEGER,
    link_kind      TEXT,
    FOREIGN KEY (smoke_run_id) REFERENCES smoke_runs(id)
);

CREATE INDEX IF NOT EXISTS idx_smoke_items_run  ON smoke_items(smoke_run_id);
CREATE INDEX IF NOT EXISTS idx_smoke_items_feed ON smoke_items(feed_name, pubdate_utc);
CREATE INDEX IF NOT EXISTS idx_smoke_runs_feed  ON smoke_runs(feed_name, polled_utc);
"""


def connect(path=None):
    p = Path(path) if path else DB_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(p, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


if __name__ == "__main__":
    con = connect()
    tables = [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    print(f"db: {DB_PATH}")
    print(f"tables: {', '.join(tables)}")
    for t in tables:
        if t.startswith("sqlite_"):
            continue
        n = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        print(f"  {t:14} rows={n}")
