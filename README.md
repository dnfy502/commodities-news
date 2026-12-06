# commodities-news

Feed evaluation for a commodity-news alert system (Gold, Silver, Copper, Crude).

**Status: Phase 1 (smoke test) complete. Phases 2–5 not run — they need 7–14 days
of 5-minute polling and that window has not elapsed.** Anything the report says
about lag, uniqueness, event coverage or price reaction is marked
`inconclusive (n=0)` rather than estimated.

Report: [`reports/phase1_smoke.md`](reports/phase1_smoke.md)

## Layout

| file | purpose |
|---|---|
| `feeds_to_test.txt` | input list, `name\|url\|declared-status` |
| `db.py` | SQLite schema + connection |
| `smoke_test.py` | Phase 1: poll each feed once, store everything, assign a verdict |
| `keywords.py` | the commodity/macro keyword lists (printed in the report) |
| `tagger.py` | keyword tagger, importable |
| `spotcheck.py` | reproducible stratified sample of 30 tags for hand checking |
| `spotcheck_verdicts.json` | the hand judgements (25/30 correct = 83%) |
| `report_phase1.py` | regenerates the report from SQLite |
| `data/commodities_news.db` | all captured data |

## Re-run

```bash
cd ~/Desktop/commodities-news
python3 smoke_test.py feeds_to_test.txt   # one poll per feed
python3 report_phase1.py                  # rebuild reports/phase1_smoke.md
```

Stdlib only — no pip installs needed.

## Run it on dnfyHome, not the workstation

The primary workstation's DNS is filtered: `reuters.com`, `mining.com`,
`bbc.co.uk`, `eia.gov`, `marketwatch.com`, `rigzone.com`, `ecb.europa.eu` and
others fail to resolve, and Cloudflare/Google DoH are both blocked, so there is
no workaround. The same script there reported **36 DEAD** feeds; from dnfyHome it
reports **9**. Run where DNS is clean or the verdicts are fiction.

`smoke_test.py` labels pure network failures `UNREACHABLE` rather than `DEAD` for
exactly this reason.

## Verdict semantics

| verdict | meaning |
|---|---|
| `ALIVE` | parses, ≥1 item, newest item ≤7 days old |
| `STALE` | parses, but newest item >7 days old (a zombie — HTTP 200 and items, no usable news) |
| `BLOCKED` | `robots.txt` disallows the path, or HTTP 401/403/429/451 |
| `DEAD` | HTTP 404/410, non-XML body, or XML with 0 items |
| `UNREACHABLE` | this machine's network failed (DNS/route/timeout) — says nothing about the feed |

Rules honoured: only the RSS URLs in the input file are requested (no article
page is ever fetched), `robots.txt` is fetched and obeyed per host using RFC 9309
semantics, a browser User-Agent is sent, requests to one host are spaced ≥1s
apart, and each feed is polled at most once per run.

## Schema

- `feeds` — the input list
- `robots` — per-host `robots.txt` result, so blocking is auditable
- `smoke_runs` — one row per poll: status, redirect chain, parse, item count,
  newest/oldest pubDate, description stats, link styles, verdict, notes
- `smoke_items` — one row per item: guid, title, link, `pubdate_utc`,
  `first_seen_utc`, `desc_text`
- `item_tags` — label per item, with the keywords that matched

All timestamps are stored in UTC (ISO 8601).

## Historical: what was not built at the feed-smoke-test stage

This section is kept as history from the single-poll feed evaluation. The
production build below now has the 5-minute collector/price loop, backlog
exclusion on a feed's first poll, cross-feed near-duplicate matching, event
coverage against the 10 largest moves, and price-reaction analysis.

## Production build

**Status: integrated product.** The pipeline runs end to end:
prices → news → structured pollers → event triggers → context pack →
analyst → verifier → mailer, plus two briefs a day, a heartbeat, replay,
backups and a read-only evaluation report.

The phase-1 status above still stands for the feed smoke test: it is a
single-poll feed evaluation, not the 14-day production evaluation. The
production build's own gate is the 14-day dry run in the spec.

### Architecture in one paragraph

One Python package, one SQLite file, no daemon. Every scheduled job is a
short-lived command wrapped in `flock`. Inputs land in the store: Kite/CSV
5-minute bars, robots-aware RSS headlines, and EIA/CFTC/FRED observations.
A price move or a due FOMC/EIA event creates a trigger; the context assembler
builds one bounded, citable pack; the analyst drafts on `deepseek-v4.1-flash`,
the verifier checks it on the same `deepseek-v4.1-flash`; only a pass is emailed. A rejected
draft gets one retry, then a plain move alert says the driver is unclear.
Per-instrument cooldown, a daily email cap and a daily LLM spend cap are
enforced in code, not by the model.

### Commands

```bash
python3 -m commodities --help
python3 -m commodities init-db
python3 -m commodities demo                    # offline, no keys, no network
python3 -m commodities doctor --dry-run
python3 -m commodities cycle --dry-run --now 2026-11-18T10:30:00+05:30
python3 -m commodities brief --kind morning --dry-run
python3 -m commodities heartbeat --always --dry-run
python3 -m commodities replay 1 --dry-run
python3 -m commodities backup --db var/commodities.db
python3 -m commodities kite-login
```

`python3 -m commodities` works from a fresh checkout through a small repo-root
shim; `pip install -e .` provides the `commodities` console script instead.
Only PyYAML is required.

`demo` seeds a deterministic 2026-11-17 day from the synthetic fixtures, runs
the full cycle with `llm.provider: stub` and `mail.provider: null`, and writes
one alert, one brief and one health `.eml` under `var/demo-outbox/` in about
two seconds. It is the no-key morning test.

`llm.provider: opencode_go` (the default) uses
`https://opencode.ai/inference/go` with `OPENCODE_API_KEY`; `opencode_payg`
uses `https://opencode.ai/inference`. `mail.provider: auto` selects Gmail SMTP
only when both Gmail credentials and recipients are present; otherwise it
writes `.eml` files. `--dry-run` always forces the disk-only mailer.

### Tests

```bash
python3 -m unittest discover -s tests -v
./scripts/dev_check.sh
```

The suite covers config validation and env expansion, schema v5 creation and
the v1→v2→v3 migration, WAL and append-only triggers, UTC↔IST conversion and
session windows, run-log rows, price triggers, news parsing/robots/dedupe,
structured pollers, context assembly, the OpenCode transports and retry loop,
brief/heartbeat rendering, mail limits, the evaluation harness, and the full
integrated cycle and CLI. Integration tests inject fake price/news providers
and the deterministic stub LLM; no test opens a socket. `scripts/dev_check.sh`
runs the demo and the suite in a temporary config/database/outbox, then checks
replay, brief, heartbeat, backup and doctor. It leaves `var/` alone.

Setup, exact commands and the 11-step morning checklist:
[`docs/OPERATIONS.md`](docs/OPERATIONS.md#11-morning-checklist).

### Layout

| path | purpose |
|---|---|
| `src/commodities/config.py` | YAML + env validation, typed config, stdlib `.env`, OpenCode-first LLM |
| `src/commodities/db.py`, `schema.sql` | SQLite v2, WAL/FK, in-place migration, append-only row helpers |
| `src/commodities/timeutil.py` | UTC `...Z` storage, IST display, sessions, `--now` |
| `src/commodities/runlog.py` | one `run_log` row per job run |
| `src/commodities/models.py` | shared dataclasses and strict JSON contracts |
| `src/commodities/prices/` | sessions, per-contract series, trigger rule, Kite client, monitor |
| `src/commodities/news/` | robots-aware RSS/Atom collector, dedupe, tagging, health |
| `src/commodities/pollers/` | EIA, CFTC, FRED calendar; blocked CME/LME reported, not bypassed |
| `src/commodities/context/` | bounded, citable context packs |
| `src/commodities/llm/` | prompts, transports, analyst/verifier parsing, retry, accounting |
| `src/commodities/mail/` | templates, rendering, cooldown/cap policy, null and SMTP transports |
| `src/commodities/jobs/` | integrated cycle, morning/evening brief, heartbeat |
| `src/commodities/eval/` | read-only evaluation report and feed bake-off |
| `src/commodities/demo.py` | offline no-key scenario |
| `config/config.yaml` | instruments, 68 feed verdicts, pollers, schedule, limits, models, prices, mail |
| `fixtures/` | synthetic 5-minute prices and RSS; never real data |
| `docs/ARCHITECTURE.md` | components, data flow, interfaces, ownership map |
| `docs/OPERATIONS.md` | install, env, dry-run, scheduling, backup, morning checklist |

### Deliberate deviations and open items

- The root `commodities/` directory is a dev-only shim for uninstalled
  `python -m commodities`; the distribution package remains `src/commodities`.
- `kite_symbol` remains a placeholder (`GOLD_FRONT`); resolution uses
  `kite_underlying` against Kite's daily MCX dump. The roll rule and symbols
  still need a live check from the target host.
- EIA and CFTC are enabled, but their release windows have not been observed
  live from the target host yet. CME and LME stay disabled because the
  publishers block automated access; no bypass is attempted.
- Event analyses below half the normal threshold are stored with
  `status='below_threshold'` and rendered as a "below threshold; no alert"
  note in the next brief; they never produce an alert.
- The evaluation harness is read-only and reports metrics; reader-value capture
  (the feedback loop in the spec) is not built.
- See `docs/ARCHITECTURE.md` §9 for the spec decisions still open.
