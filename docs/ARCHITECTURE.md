# Architecture

**Status: integrated (build order steps 1-9 complete).** Price polling, RSS
collection, structured pollers, context assembly, analyst/verifier LLM calls,
briefs, heartbeat, SMTP sending and the evaluation harness all run. The
deterministic `stub` LLM and `null` mailer remain available for offline replay
and tests; they are opt-in modes, not unfinished contracts.

*Historical note: this file originally described the step-1 foundation, when
the later phases were contracts only. The interface sections below are kept as
the design record; the components named there now have real implementations.*

## 1. Shape

One Python package, one SQLite file, no framework, no daemon. Every scheduled
job is a short-lived command wrapped in `flock`. Each component writes to the
database; components do not call each other's internals. Only the analyst and
verifier call an LLM.

```
                     ┌──────────────────────────────┐
  Kite / CSV replay  │                              │
  RSS feeds          │        SQLite (WAL)          │
  EIA/CME/LME/COT    │  raw facts are append-only   │
  FRED calendar      │                              │
                     └──────────────┬───────────────┘
                                    │
              cycle (every 30 min)  │
   prices → news → pollers → context → analyst → verifier → mail
                                    │
                              run_log + rotating log
```

Dry-run is a first-class parameter threaded from the CLI through the cycle
hooks into the mailer. `llm.provider: stub` and `mail.provider: null` make the
whole pipeline exercisable offline with no key and no socket.

## 2. Layout and ownership

| Path | Purpose | Phase |
|---|---|---|
| `src/commodities/config.py` | YAML load, env expansion, typed validation, `.env` loader | 1 (done) |
| `src/commodities/db.py` | connection, WAL/FK, schema migrate, append-only row helpers | 1 (done) |
| `src/commodities/schema.sql` | full data model, indices, append-only triggers | 1 (done) |
| `src/commodities/timeutil.py` | UTC storage, IST display, session windows, `--now` | 1 (done) |
| `src/commodities/runlog.py` | one `run_log` row per job run | 1 (done) |
| `src/commodities/models.py` | shared dataclasses and strict JSON parsing | 1 (done) |
| `src/commodities/providers/prices.py` | `PriceProvider`, CSV replay, Kite Connect provider | 2 (done) |
| `src/commodities/providers/news.py` | `NewsProvider` contract (collector owns the implementation) | 3 (done) |
| `src/commodities/providers/llm.py` | `LLMClient`, deterministic `StubLLM` | 5 (done) |
| `src/commodities/providers/mail.py` | `Mailer`, disk-only `NullMailer`, SMTP | 6 (done) |
| `src/commodities/jobs/cycle.py` | ordered hooks, run log, dry-run, event-only path | integrated |
| `src/commodities/jobs/brief.py` | scheduled brief, move table, verified drivers | 8 (done) |
| `src/commodities/jobs/heartbeat.py` | heartbeat interface, raises until phase 8 | 1 + 8 |
| `src/commodities/eval/` | empty package for phase 9 metrics | 9 |

The repo-root `commodities/` directory is only a development shim so
`python -m commodities` works from a checkout without installation. The
distribution package is `src/commodities` (`[tool.setuptools.packages.find]
where = ["src"]`).

## 3. Invariants

- **Time.** Every stored timestamp is UTC ISO 8601 with a literal `Z`, second
  precision: `2026-11-18T03:19:00Z`. Parsing accepts offsets and naive values
  (naive means UTC), but writes are canonical. IST (`Asia/Kolkata`, UTC+05:30)
  is display only via `format_ist()`. `--now` pins both job logic and the
  run-log start/finish for reproducible dry runs.
- **Raw inputs are never overwritten.** `items`, `price_ticks`, `observations`
  and `analyses` have `BEFORE UPDATE` triggers that abort. Corrections are new
  rows. `feeds` (health mirror), `events` (status), `emails` (delivery state)
  and `run_log` are operational state and may be updated.
- **Every table** has an integer primary key and `created_at`.
- **De-duplication.** `items.guid` and `items.link_hash` are globally unique;
  `price_ticks(instrument, ts_utc, source)` is unique. The link hash
  normalises scheme/host case, drops fragments and a trailing slash.
- **Secrets.** Config stores env-var *names* in `*_env` fields. Those fields are
  never `${...}`-expanded, so a secret cannot leak into a config object or log.
  `doctor` prints only `set`/`MISSING`.
- **Audit.** One `run_log` row per job run, inserted at start and finalised on
  success or failure. The exact context pack, analyst/verifier JSON and models
  belong in `analyses` from phase 5 onward.

## 4. Data model

| Table | Key fields | Notes |
|---|---|---|
| `feeds` | name, url, role, enabled, last_status, last_checked_utc, newest_item_utc | config mirror + health |
| `items` | feed_id, guid, link_hash, title, title_norm, description, pub_utc, first_seen_utc, commodities, themes, is_backlog | unique guid/link_hash |
| `price_ticks` | instrument, ts_utc, price, source, first_seen_utc | unique (instrument, ts, source) |
| `observations` | series, as_of_utc, published_utc, value, unit, source, first_seen_utc | structured data |
| `events` | name, scheduled_utc, kind, status, instruments | calendar |
| `triggers` | instrument, kind, window_start/end_utc, return_pct, threshold_used, status | why analysis ran |
| `analyses` | trigger_id, context_json, analyst_json, verifier_json, models, verdict, retries, tokens | full audit trail |
| `emails` | analysis_id, kind, subject, body, recipients, sent_utc, status | what was sent |
| `run_log` | component, started_utc, finished_utc, ok, detail | every run |
| `schema_meta` | key, value | schema version and time format |

Indices cover the common reads: items by feed/pub/backlog, ticks by
instrument/time, observations by series/as-of, triggers by instrument/window,
emails by analysis/sent, run-log by component/time.

## 5. Interfaces later agents implement

These are the contracts as committed. Keep signatures stable; adding optional
keyword arguments is fine, changing positional semantics is not.

### 5.1 Price provider (phase 2)

```python
class PriceProvider(Protocol):
    name: str

    def latest_ticks(self, instruments: Sequence[str]) -> list[Tick]: ...
    def bars(
        self,
        instrument: str,
        start_utc: datetime | None = None,
        end_utc: datetime | None = None,
        interval_minutes: int = 5,
    ) -> list[Bar]: ...
```

`KiteProvider` is implemented (`prices/kite.py` and the provider wrapper):
resolve MCX symbols from the daily instrument dump, handle the front-month
rollover, clip to the 09:00–23:30 IST session, treat a failed daily token as an
operational health failure, store USD/INR separately, and never log
credentials. (This paragraph described a stub during step 1; that is history.)

### 5.2 News provider (phase 3)

```python
class NewsProvider(Protocol):
    name: str

    def fetch_feed(
        self,
        feed: FeedConfig,
        *,
        now: datetime | None = None,
        timeout_seconds: float = 25.0,
    ) -> FeedPollResult: ...
```

`FeedPollResult` carries `status` (`alive|stale|blocked|dead|unreachable`),
HTTP status, parsed items, robots decision and error. Rules: only configured
URLs, robots.txt per RFC 9309, browser UA, ≥1 second between requests to one
host, no article scraping, health recorded on every poll.

### 5.3 LLM client (phase 5)

```python
class LLMClient(Protocol):
    name: str

    def complete_json(self, request: LLMRequest) -> LLMResponse: ...
```

`LLMRequest(system, user, model, temperature=0.0, max_tokens=1500)`.
`LLMResponse(text, model, tokens_in, tokens_out, raw)` with `.json()` strict
parsing. `StubLLM` reads the context pack JSON from `user`, cites real ids and
is deterministic; the verifier stub rejects citations absent from the pack.

### 5.4 Mailer (phase 6)

```python
class Mailer(Protocol):
    name: str

    def send(self, message: EmailMessage) -> MailResult: ...
```

`NullMailer` writes a UTF-8 `.eml` under `paths.outbox_dir` and returns
`MailResult(status="dry_run", path=...)`. Live SMTP must enforce per-instrument
cooldown, the daily cap, three retries, and record every outcome in `emails`.

### 5.5 Cycle hooks (phases 2–7)

```python
def hook_price_monitor(ctx: CycleContext) -> StepResult
def hook_news_collector(ctx: CycleContext) -> StepResult
def hook_data_pollers(ctx: CycleContext) -> StepResult
def hook_context_assembler(ctx: CycleContext) -> StepResult
def hook_analyst_verifier(ctx: CycleContext) -> StepResult
def hook_mailer(ctx: CycleContext) -> StepResult
```

`CycleContext` exposes `config`, `conn`, `now`, `dry_run`, `logger` and a
per-cycle `state` dict. Return `StepResult.completed(...)`,
`StepResult.skipped(...)` or `StepResult.failed(...)`. Exceptions are caught
per step, logged, recorded and mark the cycle failed; remaining steps still run.

### 5.6 Database helpers (stable)

```python
init_db(db_path, *, now=None) -> sqlite3.Connection
open_initialized(db_path) -> sqlite3.Connection
connect(db_path, *, create=True) -> sqlite3.Connection
apply_schema(conn, *, now=None) -> int
migrate(conn, *, now=None) -> int
schema_version(conn) -> int | None
sync_feeds(conn, feeds, *, now=None) -> dict[str, int]
insert_item(conn, feed_id, item: FeedItem, *, now=None) -> int | None
insert_price_tick(conn, tick: Tick, *, now=None) -> int | None
insert_price_ticks(conn, ticks, *, now=None) -> int
insert_bar(conn, bar: Bar, *, now=None) -> int | None
insert_observation(conn, observation: Observation, *, now=None) -> int
insert_event(conn, event: Event, *, now=None) -> int
insert_trigger(conn, trigger: Trigger, *, now=None) -> int
insert_analysis(conn, *, context_json, model_analyst, model_verifier,
                trigger_id=None, analyst_json=None, verifier_json=None,
                verdict=None, retries=0, tokens_in=0, tokens_out=0,
                now=None) -> int
insert_email(conn, message: EmailMessage, *, now=None) -> int
update_email_status(conn, email_id, *, status, sent_utc=None, error=None) -> None
update_feed_health(conn, feed_id, *, status, checked_utc, http_status=None,
                   newest_item_utc=None, error=None) -> None
```

### 5.7 Run log

```python
with run_log(conn, component, now=..., detail={...}) as entry:
    entry.add("key", value)      # JSON-serialisable
    entry.mark_failed("reason")  # optional, writes ok=0 without raising
```

Raising inside the context writes `ok=0`, records the exception type/message,
then re-raises.

### 5.8 Models

`Bar`, `Tick`, `FeedItem`, `Observation`, `Event`, `Trigger`, `ContextPack`
(and its `Context*` parts), `AnalystDraft`/`AnalystDriver`, `VerifierResult`/
`VerifierIssue`, `EmailMessage`, `RunRecord`. `AnalystDraft.from_json()`,
`VerifierResult.from_json()` and `ContextPack.from_json()` validate strictly;
`parse_json_object()` tolerates one Markdown fence and rejects prose.

## 6. Flow of one cycle

1. `price_monitor` reads bars since the previous cycle, computes 30-minute
   returns inside a session, applies the floor/σ rule and cooldown, writes
   `price_ticks` and `triggers`.
2. `news_collector` polls enabled feeds, stores new items with first-seen time,
   tags and health; first-poll backlog is marked and excluded from context.
3. `data_pollers` run only sources whose schedule is due.
4. `context_assembler` builds one bounded pack per trigger: prices, ≤25
   headlines, relevant observations, nearby events, with H/D/E ids.
5. `analyst_verifier` drafts, verifies against the pack only, retries once,
   then falls back to a plain move alert. Full request/response goes to
   `analyses`.
6. `mailer` renders in code, enforces cooldowns/caps, sends or writes `.eml`.

A quiet cycle writes no facts beyond run health and spends nothing. The cycle
itself is the unit of `run_log`; each future component may add its own rows.

## 7. Config

Top-level sections: `instruments`, `feeds`, `pollers`, `schedule`, `limits`,
`recipients`, `models`, `llm`, `mail`, `paths`. Adding an instrument is one
mapping entry with a unique slug, a Kite symbol placeholder, a floor, a
cooldown and a session. Adding a feed is one list entry. Unknown/missing keys,
bad roles/URLs/emails/timezones and model conflicts fail with the dotted path.

Relative paths resolve against the project root (the directory above
`config/`). `COMMODITIES_DB` overrides `paths.db`; `COMMODITIES_CONFIG` selects
the file. `llm.provider` accepts `anthropic`, `openai_compatible`, `stub`;
`mail.provider` accepts `null`, `smtp`.

## 8. Testing

`tests/` uses stdlib `unittest` and is pytest-compatible. Every test creates
its own temp DB/config; no test touches the network, the real outbox or
`var/`. Fixtures are synthetic and labelled as such. `scripts/dev_check.sh`
runs init-db, all tests, a pinned dry-run cycle, a run-log assertion, doctor and
the replay stub in one temp directory.

## 9. Open decisions carried forward

These come from the spec and are intentionally not decided in code:

- real MCX symbols and the continuous front-month rollover rule (phase 2);
- run host and its DNS/robots behaviour (phase 3 smoke test on that host);
- exact brief times and recipient preferences (defaults 08:30/22:00 IST);
- whether to accept the starting trigger floors or calibrate them;
- EIA route confirmation before the poller is enabled;
- feedback-capture mechanism for reader value;
- live model ids, spend control and verifier model separation (phase 5).
