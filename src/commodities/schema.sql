-- Commodities briefing tool — SQLite schema (version 5)
--
-- Invariants:
--   * every timestamp is UTC ISO 8601 with a literal Z suffix.
--   * every table has an INTEGER PRIMARY KEY and created_at.
--   * fact/raw rows are append-only: triggers below reject UPDATEs of items,
--     price_ticks, observations and analyses.  Corrections are new rows.
--   * foreign keys are enabled per connection by commodities.db.connect().

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_meta (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    key        TEXT NOT NULL UNIQUE,
    value      TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS feeds (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT NOT NULL UNIQUE,
    url              TEXT NOT NULL,
    role             TEXT NOT NULL CHECK (role IN ('wire', 'official', 'context')),
    enabled          INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    last_status      TEXT,
    last_http_status INTEGER,
    last_checked_utc TEXT,
    newest_item_utc  TEXT,
    last_error       TEXT,
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS items (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    feed_id        INTEGER NOT NULL REFERENCES feeds(id) ON DELETE RESTRICT,
    guid           TEXT NOT NULL,
    link           TEXT NOT NULL,
    link_hash      TEXT NOT NULL,
    title          TEXT NOT NULL,
    title_norm     TEXT NOT NULL,
    description    TEXT NOT NULL DEFAULT '',
    pub_utc        TEXT,
    first_seen_utc TEXT NOT NULL,
    commodities    TEXT NOT NULL DEFAULT '[]',
    themes         TEXT NOT NULL DEFAULT '[]',
    is_backlog     INTEGER NOT NULL DEFAULT 0 CHECK (is_backlog IN (0, 1)),
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (guid),
    UNIQUE (link_hash)
);

CREATE INDEX IF NOT EXISTS idx_items_feed_pub ON items (feed_id, pub_utc);
CREATE INDEX IF NOT EXISTS idx_items_pub ON items (pub_utc);
CREATE INDEX IF NOT EXISTS idx_items_first_seen ON items (first_seen_utc);
CREATE INDEX IF NOT EXISTS idx_items_backlog ON items (is_backlog, pub_utc);
CREATE INDEX IF NOT EXISTS idx_items_title_norm ON items (title_norm);

CREATE TABLE IF NOT EXISTS price_ticks (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    instrument     TEXT NOT NULL,
    ts_utc         TEXT NOT NULL,
    price          REAL NOT NULL CHECK (price > 0),
    source         TEXT NOT NULL,
    first_seen_utc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (instrument, ts_utc, source)
);

CREATE INDEX IF NOT EXISTS idx_price_ticks_instrument_ts ON price_ticks (instrument, ts_utc);

CREATE TABLE IF NOT EXISTS observations (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    series         TEXT NOT NULL,
    as_of_utc      TEXT NOT NULL,
    published_utc  TEXT,
    value          REAL NOT NULL,
    unit           TEXT NOT NULL DEFAULT '',
    source         TEXT NOT NULL DEFAULT '',
    first_seen_utc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_observations_series_asof ON observations (series, as_of_utc);
CREATE INDEX IF NOT EXISTS idx_observations_published ON observations (published_utc);

CREATE TABLE IF NOT EXISTS events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    scheduled_utc TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'other',
    status        TEXT NOT NULL DEFAULT 'scheduled',
    instruments   TEXT NOT NULL DEFAULT '[]',
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_events_scheduled ON events (scheduled_utc);
CREATE INDEX IF NOT EXISTS idx_events_status ON events (status, scheduled_utc);

CREATE TABLE IF NOT EXISTS triggers (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    instrument        TEXT NOT NULL,
    kind              TEXT NOT NULL CHECK (kind IN ('price', 'event', 'scheduled')),
    window_start_utc  TEXT NOT NULL,
    window_end_utc    TEXT NOT NULL,
    return_pct        REAL NOT NULL,
    threshold_used    REAL NOT NULL,
    status            TEXT NOT NULL DEFAULT 'pending',
    event_id          INTEGER REFERENCES events(id) ON DELETE RESTRICT,
    created_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_triggers_instrument_window ON triggers (instrument, window_start_utc);
CREATE INDEX IF NOT EXISTS idx_triggers_instrument_created ON triggers (instrument, created_at);
CREATE INDEX IF NOT EXISTS idx_triggers_status ON triggers (status, created_at);
CREATE INDEX IF NOT EXISTS idx_triggers_event ON triggers (event_id);

-- One event trigger per instrument per event.  Price triggers have a NULL
-- event_id, so the partial index leaves them alone.
CREATE UNIQUE INDEX IF NOT EXISTS uq_triggers_event_instrument
ON triggers (event_id, instrument) WHERE event_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS analyses (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger_id     INTEGER REFERENCES triggers(id) ON DELETE RESTRICT,
    context_json   TEXT NOT NULL,
    analyst_json   TEXT,
    verifier_json  TEXT,
    model_analyst  TEXT NOT NULL,
    model_verifier TEXT NOT NULL,
    verdict        TEXT,
    retries        INTEGER NOT NULL DEFAULT 0,
    tokens_in      INTEGER NOT NULL DEFAULT 0,
    tokens_out     INTEGER NOT NULL DEFAULT 0,
    session_id     TEXT NOT NULL DEFAULT '',
    cost_usd       REAL NOT NULL DEFAULT 0,
    allowance_usd  REAL NOT NULL DEFAULT 0,
    billing_source TEXT NOT NULL DEFAULT '',
    transport      TEXT NOT NULL DEFAULT '',
    request_id     TEXT,
    latency_ms     INTEGER NOT NULL DEFAULT 0,
    fallback       INTEGER NOT NULL DEFAULT 0,
    requests_json  TEXT,
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_analyses_trigger ON analyses (trigger_id);
CREATE INDEX IF NOT EXISTS idx_analyses_created ON analyses (created_at);

CREATE TABLE IF NOT EXISTS emails (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    analysis_id INTEGER REFERENCES analyses(id) ON DELETE RESTRICT,
    kind        TEXT NOT NULL CHECK (kind IN ('alert', 'brief', 'health')),
    subject     TEXT NOT NULL,
    body        TEXT NOT NULL,
    html_body   TEXT,
    recipients  TEXT NOT NULL,
    sent_utc    TEXT,
    status      TEXT NOT NULL DEFAULT 'draft',
    error       TEXT,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_emails_analysis ON emails (analysis_id);
CREATE INDEX IF NOT EXISTS idx_emails_sent ON emails (sent_utc);
CREATE INDEX IF NOT EXISTS idx_emails_status ON emails (status, created_at);

CREATE TABLE IF NOT EXISTS run_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    component    TEXT NOT NULL,
    started_utc  TEXT NOT NULL,
    finished_utc TEXT,
    ok           INTEGER NOT NULL DEFAULT 0 CHECK (ok IN (0, 1)),
    detail       TEXT,
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_run_log_component ON run_log (component, started_utc);
CREATE INDEX IF NOT EXISTS idx_run_log_started ON run_log (started_utc);

-- Long-lived agent memory (v5).  ``memory_facts`` is a curated, revisable view
-- over raw facts: rows may be superseded or expire, unlike the append-only
-- inputs above.  ``source_item_id`` points at the news item that first
-- evidenced the fact.
CREATE TABLE IF NOT EXISTS memory_facts (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    scope              TEXT NOT NULL,
    horizon            TEXT NOT NULL CHECK (horizon IN ('structural', 'episodic', 'transient')),
    summary            TEXT NOT NULL,
    sentiment          TEXT NOT NULL CHECK (sentiment IN ('bullish', 'bearish', 'neutral', 'mixed')),
    source_item_id     INTEGER REFERENCES items(id),
    first_seen_utc     TEXT NOT NULL,
    last_confirmed_utc TEXT NOT NULL,
    expires_at_utc     TEXT,
    status             TEXT NOT NULL CHECK (status IN ('active', 'stale', 'superseded', 'expired')),
    superseded_by      INTEGER REFERENCES memory_facts(id),
    updated_utc        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_memory_facts_scope_status
ON memory_facts (scope, status, last_confirmed_utc);

CREATE INDEX IF NOT EXISTS idx_memory_facts_status_expiry
ON memory_facts (status, expires_at_utc);

CREATE TABLE IF NOT EXISTS memory_meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_utc TEXT NOT NULL
);

-- One row per agent LLM invocation (including retries and failures).  The
-- table is an audit trail, not a fact table: rows are append-only by
-- convention and never updated by the cycle.
CREATE TABLE IF NOT EXISTS agent_traces (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc           TEXT NOT NULL,
    cycle_run_id     INTEGER,
    agent_role       TEXT NOT NULL CHECK (agent_role IN ('memory_updater', 'analyst', 'verifier')),
    trigger_id       INTEGER,
    instrument       TEXT,
    model            TEXT NOT NULL,
    attempt          INTEGER NOT NULL DEFAULT 1,
    prompt_json      TEXT NOT NULL,
    response_text    TEXT,
    parsed_json      TEXT,
    verdict_or_ops   TEXT,
    input_tokens     INTEGER NOT NULL DEFAULT 0,
    output_tokens    INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd         REAL NOT NULL DEFAULT 0.0,
    latency_ms       INTEGER NOT NULL DEFAULT 0,
    ok               INTEGER NOT NULL CHECK (ok IN (0, 1)),
    error            TEXT
);

CREATE INDEX IF NOT EXISTS idx_agent_traces_role_ts
ON agent_traces (agent_role, ts_utc);

CREATE INDEX IF NOT EXISTS idx_agent_traces_trigger
ON agent_traces (trigger_id);

-- Raw inputs are append-only.  A correction is a new row, never an overwrite.
CREATE TRIGGER IF NOT EXISTS trg_items_append_only
BEFORE UPDATE ON items
BEGIN
    SELECT RAISE(ABORT, 'items is append-only; insert a correction row instead');
END;

CREATE TRIGGER IF NOT EXISTS trg_price_ticks_append_only
BEFORE UPDATE ON price_ticks
BEGIN
    SELECT RAISE(ABORT, 'price_ticks is append-only; insert a correction row instead');
END;

CREATE TRIGGER IF NOT EXISTS trg_observations_append_only
BEFORE UPDATE ON observations
BEGIN
    SELECT RAISE(ABORT, 'observations is append-only; insert a correction row instead');
END;

CREATE TRIGGER IF NOT EXISTS trg_analyses_append_only
BEFORE UPDATE ON analyses
BEGIN
    SELECT RAISE(ABORT, 'analyses is append-only; insert a correction row instead');
END;

-- DELETE is an overwrite too: deleting a fact row destroys the audit trail.
CREATE TRIGGER IF NOT EXISTS trg_items_no_delete
BEFORE DELETE ON items
BEGIN
    SELECT RAISE(ABORT, 'items is append-only; deleting a fact row is not allowed');
END;

CREATE TRIGGER IF NOT EXISTS trg_price_ticks_no_delete
BEFORE DELETE ON price_ticks
BEGIN
    SELECT RAISE(ABORT, 'price_ticks is append-only; deleting a fact row is not allowed');
END;

CREATE TRIGGER IF NOT EXISTS trg_observations_no_delete
BEFORE DELETE ON observations
BEGIN
    SELECT RAISE(ABORT, 'observations is append-only; deleting a fact row is not allowed');
END;

CREATE TRIGGER IF NOT EXISTS trg_analyses_no_delete
BEFORE DELETE ON analyses
BEGIN
    SELECT RAISE(ABORT, 'analyses is append-only; deleting a fact row is not allowed');
END;
