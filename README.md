# commodities-news

Verified, source-cited explanations for **Gold, Silver, Copper, and Crude Oil** moves.

`commodities-news` tracks live MCX commodity prices, robots-respecting RSS feeds, and official macro/supply data releases in a single SQLite store. When a significant price move or scheduled release occurs, it assembles a bounded context pack, drafts an explanation with an Analyst LLM, independently checks every claim and citation with a Verifier LLM, and emails a concise brief or move alert — **explaining moves after they happen, with zero trade signals or price predictions.**

---

## Architecture

One Python package, one SQLite file (WAL mode), no long-running daemon. Every scheduled job is a short-lived `flock`-guarded CLI command. Components communicate exclusively through SQLite rather than calling each other's internals.

```mermaid
flowchart TB
    subgraph inputs ["1. Data Ingestion"]
        prices["Kite Connect / CSV Replay<br/>(MCX 5m bars + USD/INR)"]
        rss["RSS / Atom Collector<br/>(RFC 9309 robots-aware, deduped, tagged)"]
        pollers["Structured Pollers<br/>(EIA petroleum · CFTC COT · FRED calendar)"]
    end

    subgraph storage ["2. Single SQLite Store (WAL · schema v5)"]
        raw[("Append-Only Raw Facts<br/>price_ticks · items · observations · analyses")]
        ops[("Operational State<br/>feeds · events · triggers · emails · run_log")]
        memdb[("Curated Memory & Traces<br/>memory_facts · agent_traces")]
    end

    subgraph memory ["3. Durable Fundamental Memory"]
        updater["Memory Updater<br/>(ADD / CONFIRM / SUPERSEDE / EXPIRE<br/>+ zero-LLM TTL sweep)"]
    end

    subgraph pipeline ["4. Analysis & Verification Pipeline"]
        trigger["Trigger Engine<br/>(Price move thresholds &<br/>scheduled FOMC / EIA events)"]
        context["Context Assembler<br/>(Bounded, citable ContextPack:<br/>prices + news + data + memory)"]
        analyst["Analyst LLM<br/>(Drafts JSON bullets with source IDs)"]
        verifier{"Verifier LLM<br/>(Checks claims & citations<br/>against ContextPack)"}
        fallback["Plain Move Alert<br/>(Driver unclear)"]
    end

    subgraph delivery ["5. Policy, Delivery & Operations"]
        guards["Code-Enforced Guardrails<br/>(Per-instrument cooldown ·<br/>daily email cap · daily LLM spend cap)"]
        mailer["Mailer<br/>(Gmail SMTP or disk .eml outbox)"]
        outputs["Emails & Reports<br/>(Move Alerts · Morning/Evening Briefs ·<br/>Daily Heartbeat · Read-Only Eval)"]
    end

    prices --> raw
    rss --> raw
    rss --> ops
    pollers --> raw
    pollers --> ops

    raw --> updater
    updater --> memdb

    raw --> trigger
    ops --> trigger
    trigger --> context
    raw --> context
    memdb --> context

    context --> analyst
    analyst --> verifier
    verifier -->|"FAIL (1 retry max)"| analyst
    verifier -->|"FAIL after retry"| fallback
    verifier -->|"PASS"| guards
    fallback --> guards

    analyst -.->|"audit & cost"| memdb
    verifier -.->|"audit & cost"| memdb
    verifier --> raw

    guards --> mailer
    ops --> mailer
    mailer --> outputs
    mailer --> ops
```

### Verification & Retry Loop

Only the **Analyst**, **Verifier**, and **Memory Updater** invoke an LLM. Both Analyst and Verifier see **only** the stored `ContextPack` — nothing from environment variables, wall clock, or live DB queries leaks into prompts, making every past analysis byte-for-byte replayable via `commodities replay`.

```mermaid
flowchart LR
    pack["Stored ContextPack"] --> a1["Analyst LLM<br/>(Attempt 1)"]
    a1 --> v1{"Verifier LLM"}
    v1 -->|"PASS"| send["Send Verified Alert"]
    v1 -->|"FAIL + issues"| a2["Analyst LLM<br/>(1 Retry with critique)"]
    a2 --> v2{"Verifier LLM"}
    v2 -->|"PASS"| send
    v2 -->|"FAIL"| plain["Send Plain Move Alert<br/>(Driver unclear)"]
```

---

## Key Design Principles

- **No daemon, no framework:** Short-lived CLI jobs scheduled via `systemd` timers or `cron`, each serialized with `flock`. Only `PyYAML` is required outside Python's standard library.
- **Append-only raw data:** `items`, `price_ticks`, `observations`, and `analyses` are protected by SQLite `BEFORE UPDATE` triggers. Corrections and memory updates are new rows; raw history is never mutated.
- **Zero-leak secret handling:** Config YAML stores environment-variable *names* rather than values. [`src/commodities/secrets.py`](src/commodities/secrets.py) loads credentials from `~/.config/commodities-news/env` (mode `0600`) or `.env`, validates permissions, and masks loaded secret values in logs and traces.
- **Guardrails in code, not prompts:** Per-instrument alert cooldowns, daily email caps, and a shared daily LLM spend cap (covering both `analyses` and `memory_updater` traces) are enforced deterministically in Python.
- **First-class offline mode:** `--dry-run`, `llm.provider: stub`, `prices.provider: csv`, and `mail.provider: null` let you run the full pipeline and test suite with zero API keys and zero network sockets.

---

## Quick Start

### 1. Run the Offline Demo (No Keys, No Network)

`python3 -m commodities` works directly from a fresh checkout (or install with `pip install -e .` for the `commodities` console script):

```bash
pip install -r requirements.txt   # PyYAML only
python3 -m commodities demo
```

`demo` seeds a deterministic day from synthetic fixtures in `fixtures/`, runs the full cycle with the stub LLM and disk-only mailer, and writes sample **alert**, **brief**, and **health** `.eml` files to `var/demo-outbox/` in ~2 seconds.

### 2. Configure Secrets for Live Mode

Copy `.env.example` to a `0600` file outside the repo (preferred) or `.env` in the repo root (gitignored):

```bash
mkdir -p ~/.config/commodities-news && chmod 700 ~/.config/commodities-news
cp .env.example ~/.config/commodities-news/env
chmod 600 ~/.config/commodities-news/env
# Fill in API keys, Kite credentials, Gmail App Password, and MAIL_FROM / MAIL_TO
```

Verify your setup before going live:

```bash
python3 -m commodities init-db
python3 -m commodities doctor --dry-run
```

> **Note on providers:** `llm.provider: opencode_go` (default) uses `OPENCODE_API_KEY`; `opencode_payg`, `anthropic`, `openai_compatible`, and `stub` are also supported in [`config/config.yaml`](config/config.yaml). `mail.provider: auto` uses Gmail SMTP only when Gmail credentials and recipients are configured; `--dry-run` always forces the disk-only `.eml` outbox.

---

## CLI Commands

```bash
python3 -m commodities --help
python3 -m commodities init-db                                        # create or migrate SQLite schema (v5)
python3 -m commodities doctor --dry-run                             # check config, schema, env keys, pollers, Kite token
python3 -m commodities demo                                         # offline end-to-end demo (no keys, no network)
python3 -m commodities cycle --dry-run --now 2026-11-18T10:30:00+05:30
python3 -m commodities pollers --due --dry-run                      # run due EIA / CFTC / FRED pollers
python3 -m commodities brief --kind morning --dry-run               # morning or evening brief
python3 -m commodities heartbeat --always --dry-run                 # daily system health email
python3 -m commodities replay 1 --dry-run                           # byte-for-byte replay of stored analysis #1
python3 -m commodities backup --db var/commodities.db               # verified online SQLite backup
python3 -m commodities kite-login                                   # interactive Kite request_token exchange
python3 -m commodities eval report                                  # read-only evaluation report & feed bake-off
```

---

## Scheduled Cadence (IST)

Ready-to-install `systemd` user units live in [`deploy/systemd/`](deploy/systemd/) (with a cron fallback in [`deploy/cron.example`](deploy/cron.example)):

| Job | Schedule (IST) | Command |
|---|---|---|
| Full cycle | Every 30 min | `python3 -m commodities cycle` |
| Event fast-path | Every 5 min | `python3 -m commodities cycle --event-only --live` |
| EIA poller | Every 2 min (when due) | `python3 -m commodities pollers --due --only eia --live` |
| CFTC poller | Every 10 min (when due) | `python3 -m commodities pollers --due --only cftc --live` |
| Morning brief | Daily `08:30` | `python3 -m commodities brief --kind morning --live` |
| Evening brief | Daily `22:00` | `python3 -m commodities brief --kind evening --live` |
| Health heartbeat | Daily `09:00` | `python3 -m commodities heartbeat --live` |
| Pre-market doctor | Daily `08:15` | `python3 -m commodities doctor` |
| Kite token refresh | Daily `08:40` | `python3 scripts/auto_zerodha_login.py` |
| SQLite backup | Daily `03:15` | `python3 -m commodities backup` |

---

## Repository Layout

| Path | Purpose |
|---|---|
| `src/commodities/cli.py` | CLI entrypoint, flag handling, and job dispatch |
| `src/commodities/config.py` | Typed YAML config loader, validation, and env-backed overrides |
| `src/commodities/secrets.py` | Canonical env-file loader, secret registry, permission audit, redaction |
| `src/commodities/db.py`, `schema.sql` | SQLite WAL/FK connection, schema v5 migrations, append-only triggers |
| `src/commodities/models.py` | Shared dataclasses and strict JSON contracts |
| `src/commodities/timeutil.py`, `runlog.py` | UTC storage, IST display, MCX session windows, per-run audit logging |
| `src/commodities/prices/` | Kite Connect client, MCX contract rollover, 5m series, move triggers, auto-login |
| `src/commodities/news/` | RFC 9309 robots-aware RSS/Atom collector, dedupe, commodity/theme tagging, feed health |
| `src/commodities/pollers/` | EIA petroleum, CFTC COT, and FRED release calendar (blocked CME/LME reported, not bypassed) |
| `src/commodities/memory/` | Durable `memory_facts` store, TTL sweep, incremental updater, Markdown snapshot renderer |
| `src/commodities/context/` | Ranking and assembly of bounded, citable `ContextPack` objects |
| `src/commodities/llm/` | Analyst/Verifier prompts, transports, retry orchestrator, strict parsing, `agent_traces` |
| `src/commodities/mail/` | Mobile-first HTML + plain-text templates, cooldown/cap limits, SMTP and disk-only mailers |
| `src/commodities/jobs/` | Integrated cycle, morning/evening briefs, daily heartbeat, shared daily LLM spend accounting |
| `src/commodities/eval/` | Read-only evaluation report and feed bake-off harness |
| `src/commodities/demo.py` | Deterministic offline no-key demo scenario |
| `config/config.yaml` | Instruments, feed catalogue, pollers, thresholds, limits, models, and provider settings |
| `deploy/` | `systemd` service/timer units, installer/uninstaller scripts, and `cron.example` |
| `fixtures/` | Synthetic 5-minute prices, RSS feeds, poller payloads, and LLM fixtures (no real data) |
| `tests/` | Unit and end-to-end offline integration tests |

---

## Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
./scripts/dev_check.sh
```

`scripts/dev_check.sh` runs the full unit/integration suite plus offline `demo`, `replay`, `brief`, `heartbeat`, `backup`, and `doctor` checks in a temporary directory without touching `var/` or opening any network sockets.

---

## Documentation

- [Spec & Design](docs/SPEC.md) — product scope, trigger rules, and evaluation gate
- [Architecture](docs/ARCHITECTURE.md) — component boundaries, invariants, and SQLite schema
- [Operations](docs/OPERATIONS.md) — setup, secrets, dry runs, backups, and morning checklist
- [Deployment](docs/DEPLOYMENT.md) — `systemd` timers, `cron` fallback, and `flock` locking
- Subsystem guides: [Prices](docs/PRICES.md) · [News](docs/NEWS.md) · [Pollers](docs/POLLERS.md) · [Context](docs/CONTEXT.md) · [LLM](docs/LLM.md) · [Briefs](docs/BRIEFS.md) · [Mail](docs/MAIL.md) · [Eval](docs/EVAL.md)

---

## Historical: Phase 1 Feed Smoke Test

<details>
<summary>Standalone stdlib scripts used during initial feed evaluation (click to expand)</summary>

Before the integrated package under `src/commodities/` was built, a single-poll feed smoke test evaluated 68 candidate RSS feeds using stdlib-only scripts at the repo root:

- `feeds_to_test.txt` — candidate feed list (`name|url|declared-status`)
- `smoke_test.py`, `db.py`, `keywords.py`, `tagger.py` — one-pass RFC 9309 robots-aware poller and keyword tagger
- `spotcheck.py`, `spotcheck_verdicts.json` — stratified 30-item hand audit (25/30 = 83% accurate)
- `report_phase1.py` → [`reports/phase1_smoke.md`](reports/phase1_smoke.md) — generated Phase 1 verdict report (`ALIVE`, `STALE`, `BLOCKED`, `DEAD`, `UNREACHABLE`)

To re-run the standalone smoke test:

```bash
python3 smoke_test.py feeds_to_test.txt
python3 report_phase1.py
```

</details>
