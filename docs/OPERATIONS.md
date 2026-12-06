# Operations

## 1. Requirements

- Python **3.11+** (developed on 3.14).
- One third-party runtime dependency: **PyYAML**.
- No framework, daemon, Node build or network at test time.
- A single always-on host for live runs. Feed and Kite reachability depend on
  that host's DNS/network; do not trust smoke-test verdicts measured elsewhere.

## 2. Install

From a checkout:

```bash
cd commodities-news
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
```

That installs the `commodities` console script and the `src/commodities`
package. Without installing, the repo-root shim lets you run:

```bash
python3 -m commodities --help
```

When running tests without an install, `tests/_support.py` adds `src/` to
`sys.path` automatically. For direct imports from a shell:

```bash
export PYTHONPATH="$PWD/src"
```

## 3. Secrets and environment (OpenCode first)

The default LLM is **OpenCode Go**:

| Setting | Default |
|---|---|
| `llm.provider` | `opencode_go` |
| `llm.base_url` | `https://opencode.ai/inference/go` |
| `llm.api_key_env` | `OPENCODE_API_KEY` |
| analyst model | `deepseek-v4.1-flash` |
| verifier model | `deepseek-v4.1-flash` |

`llm.provider: opencode_payg` uses `https://opencode.ai/inference` with the
same key. One key works for both plans; Go has an included allowance and PAYG
bills per call. Neither plan needs a second model provider for the verifier.

Keep secrets in one local env file, readable only by the run user:

```bash
install -d -m 700 ~/.config/commodities-news
install -m 600 /dev/null ~/.config/commodities-news/env
$EDITOR ~/.config/commodities-news/env
chmod 600 ~/.config/commodities-news/env
```

Contents (no quotes, one `KEY=value` per line):

```text
OPENCODE_API_KEY=...
GMAIL_USER=sender@example.com
GMAIL_APP_PASSWORD=...
EIA_API_KEY=...
FRED_API_KEY=...
KITE_API_KEY=...
KITE_API_SECRET=...
KITE_ACCESS_TOKEN=...
```

The CLI reads this file automatically, including values with spaces or shell
metacharacters. There is no need to `source` it in a shell.

The systemd units already use
`EnvironmentFile=-%h/.config/commodities-news/env`, so timers do not need a
shell profile. `.env` in the repo root is also read by the config loader for
ad-hoc runs; never commit it. Config stores only the *names* of these
variables and `doctor` prints only `set`/`MISSING`, never a value.

`KITE_ACCESS_TOKEN` expires daily. The CLI reads the standard env file
directly (no shell sourcing, so a password with shell metacharacters is safe).
The daily refresh is automated by `scripts/auto_zerodha_login.py`, which writes
only `KITE_ACCESS_TOKEN` back to the env file with mode `0600` and never prints
the token. The interactive `commodities kite-login` remains as a manual
fallback.

## 4. First run

```bash
# 1. Create or migrate the schema (v1 upgrades in place).
python3 -m commodities init-db

# 2. Prove the whole pipeline offline, with no keys and no network.
python3 -m commodities demo

# 3. Diagnose config, schema, keys, pollers, outbox and Kite token.
python3 -m commodities doctor --dry-run
```

Expected `init-db` output:

```text
initialized database var/commodities.db (schema v5, journal=wal, foreign_keys=True)
```

Expected `demo` tail:

```text
demo now=2026-11-17T05:00:00+00:00 db=var/demo.db outbox=var/demo-outbox: seeded 4 headline(s), 248 tick(s), 1 trigger(s); cycle ok (7 steps), 1 analysis row(s); brief=dry_run, heartbeat=dry_run; 1 alert, 1 brief, 1 health .eml
```

Every `doctor` check is either `ok`, `warn`, `fail` or `note`. A missing
optional key is a warning; a missing database is a failure (`exit 1`).

### Models and providers

- `llm.provider: stub` is the deterministic offline path used by the demo and
  tests. It needs no key and opens no socket.
- `opencode_go` / `opencode_payg` use the OpenCode Console endpoint with one
  `ses_...` session id reused by analyst, verifier and the content retry.
- `anthropic` and `openai_compatible` remain available. A provider swap is a
  config edit; the email templates and audit trail do not change.

One real OpenCode call (spends a few tokens when the key is set; prints no
assistant text and no key):

```bash
python3 -m commodities.llm --live-check
```

### Prices and Kite

Default `prices.provider: kite`. The four config entries carry the Kite
underlying (`GOLD`, `SILVER`, `COPPER`, `CRUDEOIL`); the daily dump resolves
the actual front-month `tradingsymbol`. Placeholders such as `GOLD_FRONT` are
not used as symbols.

```bash
# Download/parse the MCX dump and print the four resolved front months.
python3 -m commodities.prices --check-kite

# Daily token refresh (password + TOTP; writes only KITE_ACCESS_TOKEN).
python3 scripts/auto_zerodha_login.py --env ~/.config/commodities-news/env

# Verify the current token without logging in again.
python3 scripts/auto_zerodha_login.py --check

# Manual interactive fallback (only if the auto flow is unavailable).
python3 -m commodities kite-login
```

`csv` is the offline replay provider and reads
`fixtures/prices/<instrument>_5m.csv`. Use it for rehearsals:

```bash
# edit config for one run, or keep a separate rehearsal config
prices:
  provider: csv
  fixtures_dir: fixtures/prices
```

### Briefs, heartbeat, replay, backups

```bash
# Default dry-run: render to var/outbox/*.eml, never send.
python3 -m commodities brief --kind morning
python3 -m commodities brief --kind evening --dry-run
python3 -m commodities heartbeat --always --dry-run

# Re-run a stored analysis with the current LLM clients; writes an .eml only.
python3 -m commodities replay 1 --dry-run

# Verified online SQLite backup (0600, integrity_check, 14-file retention).
python3 -m commodities backup --db var/commodities.db --backup-dir var/backups
```

`replay` is an audit tool, not a sender: `--live` does not send the rendered
message. `brief` and `heartbeat` default to dry-run; pass `--live` to permit a
real send. `--dry-run` and `--live` together are a usage error (exit 2).

## 5. Dry-run guarantees

- **Price, news and poller** components receive `dry_run` and write no fact
  rows, no feed-health rows and no trigger rows.
- A dry run **may still read the network** (Kite bars, RSS feeds, pollers) so
  an operator can see what would happen. Use `prices.provider: csv`, disable
  feeds or use the demo when the run must be fully offline.
- **Mail**: `--dry-run` forces the null transport even when `mail.provider:
  smtp`. It writes a standard `.eml` with `X-Commodities-Dry-Run: true` under
  `paths.outbox_dir`.
- **Analyses and run logs are still written** in a dry run; they are the audit
  trail of what was attempted. Re-running the same clock does not duplicate
  triggers, analyses or emails.
- `--now` pins the job clock and run-log start/finish, so output is
  reproducible.

`mail.provider: auto` resolves at config load time: SMTP when `GMAIL_USER`,
`GMAIL_APP_PASSWORD` and at least one recipient exist, otherwise null.
`--dry-run` still forces null.

## 6. Scheduling

Each job is short-lived; never run two at once. Use `flock` (or systemd) around
every command. Example crontab (`CRON_TZ=Asia/Kolkata`):

```cron
CRON_TZ=Asia/Kolkata
*/2 * * * *   cd /srv/commodities-news && flock -n var/pollers.lock .venv/bin/commodities pollers --due --only eia --live >> var/log/cron.log 2>&1
*/10 * * * *  cd /srv/commodities-news && flock -n var/pollers-cftc.lock .venv/bin/commodities pollers --due --only cftc --live >> var/log/cron.log 2>&1
*/5 * * * *   cd /srv/commodities-news && flock -n var/event.lock .venv/bin/commodities cycle --event-only --live >> var/log/cron.log 2>&1
*/30 * * * *  cd /srv/commodities-news && flock -n var/cycle.lock .venv/bin/commodities cycle >> var/log/cron.log 2>&1
30 8 * * *    cd /srv/commodities-news && flock -n var/brief.lock .venv/bin/commodities brief --kind morning --live >> var/log/cron.log 2>&1
0 22 * * *    cd /srv/commodities-news && flock -n var/brief.lock .venv/bin/commodities brief --kind evening --live >> var/log/cron.log 2>&1
0 9 * * *     cd /srv/commodities-news && flock -n var/heartbeat.lock .venv/bin/commodities heartbeat --live >> var/log/cron.log 2>&1
0 2 * * *     cd /srv/commodities-news && flock -n var/backup.lock .venv/bin/commodities backup >> var/log/cron.log 2>&1
```

The cycle cadence is owned by cron (every 30 minutes in `deploy/cron.example`);
there is no `schedule.cycle_minutes` knob. The separate
2-minute EIA and 10-minute CFTC `pollers --due --only …` timers handle release
windows; each poller checks its own window, so off-window runs are no-ops. A
persisted `poller_last:<name>` timestamp in `schema_meta` enforces each source's
minimum interval (EIA 2 minutes, CFTC 10 minutes, daily sources once a day), so
the 30-minute full cycle cannot attempt a source that a dedicated timer just
ran. The 30-minute full cycle covers the remaining sources such as the daily
FRED calendar. The separate 5-minute `cycle --event-only` timer polls only the
three Federal Reserve feeds and handles FOMC/EIA events; a quiet event cycle
makes no LLM call and sends no email. An event stays `scheduled` for its
20-minute reaction window and is re-assessed every event tick; it moves to
`triggered` when every relevant instrument has one trigger (or the window closes
with at least one), and to `below_threshold` only at window close with none.
Each instrument trigger is unique on `(event_id, instrument)`.

| Poller | Schedule | Enabled |
|---|---|---|
| EIA weekly petroleum | Wed 10:30 ET, every 2 min for 90 min | yes (needs `EIA_API_KEY`) |
| CFTC COT | Fri 15:30 ET, every 10 min for 90 min | yes (no key) |
| FRED release calendar | daily 06:00 IST | yes (needs `FRED_API_KEY`) |
| COMEX registered stocks | daily 18:30 ET | **no** — CME returns 403/anti-scraping |
| LME stocks | daily 09:15 London | **no** — Cloudflare bot challenge |

Blocked sources are reported as `blocked`; they never fail the cycle.

For systemd, use one `Type=oneshot` service per job and a `.timer` whose
`OnCalendar=` matches the times above. The units in `deploy/systemd/` use
`flock` and the shared `EnvironmentFile`; install with `deploy/install.sh`.

**Current host (2026-11-19).** The schedule runs from a managed crontab block
(`crontab -l`, bounded by `# BEGIN commodities-news` / `# END commodities-news`).
The systemd units are installed but disabled because this user manager is
currently stuck on start jobs; even a direct `systemctl --user start
commodities-doctor.service` stays in `waiting`. To switch back, fix/restart the
user manager, enable the timers, and remove the cron block so jobs do not run
twice.

## 7. Logs and database

- Rotating log: `var/log/commodities.log` (5 MB × 5 backups), UTC timestamps,
  secret-shaped values redacted. stderr mirrors it.
- Audit: `var/commodities.db`. Every job writes one `run_log` row; failed hooks
  record the exception type/message.
- Schema v2 adds the LLM audit/accounting columns on `analyses`
  (`session_id`, `cost_usd`, `allowance_usd`, `billing_source`, `transport`,
  `request_id`, `latency_ms`, `fallback`) and the
  `triggers(instrument, created_at)` index. A v1 file upgrades in place on
  `init-db`, `open_initialized` or any job that opens it.
- Do not edit fact tables. `items`, `price_ticks`, `observations` and
  `analyses` reject UPDATEs by trigger.
- WAL creates `-wal`/`-shm` files. Back up with SQLite's online backup, not a
  raw `cp` while a job is running:

```bash
python3 -m commodities backup --db var/commodities.db --backup-dir var/backups
python3 - <<'PY'
import glob, sqlite3
p = sorted(glob.glob("var/backups/commodities-*.db"))[-1]
c = sqlite3.connect(p)
print(p, c.execute("pragma integrity_check").fetchone()[0])
print("schema", c.execute("select value from schema_meta where key='schema_version'").fetchone()[0])
PY
```

Keep at least 14 days of daily backups (the dry-run evaluation window). The DB
is the audit trail; the `.eml` outbox is disposable.

## 8. Command reference

| Command | Purpose | Exit codes |
|---|---|---|
| `commodities --help` | list commands/global flags | 0 |
| `commodities init-db [--db PATH] [--dry-run]` | create/migrate schema (v2) | 0 ok, 1 failure, 2 bad config/path |
| `commodities doctor [--dry-run]` | diagnose config/DB/env/pollers/outbox/Kite | 0 no hard failure, 1 failure, 2 bad config |
| `commodities cycle [--dry-run|--live] [--now ISO]` | one full cycle + run_log | 0 ok, 1 step failure, 2 setup error |
| `commodities brief --kind morning\|evening [--dry-run\|--live]` | render/send a brief (default dry-run) | 0 ok/suppressed, 1 failed, 2 setup |
| `commodities heartbeat [--always] [--dry-run\|--live]` | health check (default dry-run) | 0 ok/suppressed, 1 failed, 2 setup |
| `commodities replay ID [--dry-run\|--live]` | re-run stored context, write .eml, no send | 0 ok, 1 failure, 2 bad ID/config |
| `commodities backup [--backup-dir PATH] [--keep N]` | verified online copy | 0 ok, 1 failure, 2 setup |
| `commodities kite-login [--print-url-only]` | manual interactive fallback; writes only KITE_ACCESS_TOKEN | 0 ok, 1 exchange failure, 2 missing key |
| `python3 scripts/auto_zerodha_login.py [--check]` | automated daily password+TOTP refresh; writes only KITE_ACCESS_TOKEN | 0 ok, 1 failure, 2 missing config |
| `commodities demo [--db PATH] [--outbox PATH] [--now ISO]` | offline no-key scenario | 0 ok, 1 failure |
| `commodities eval [--days N] [--json] [--out FILE]` | read-only phase-9 report | 0 ok, 2 bad DB |
| `python3 -m commodities.prices --check-kite` | resolve MCX front months | 0 ok, 1 error |
| `python3 -m commodities.llm --live-check` | one OpenCode call if keyed | 0 ok/skipped, 1 error |

Global flags work before or after the subcommand: `--config`, `--db`,
`--dry-run`, `--live`, `--now`, `--log-level`.

## 9. Troubleshooting

- **`config file not found`** — run from the repo root, pass `--config`, or set
  `COMMODITIES_CONFIG`.
- **`no schema; run init-db`** — the file exists but is empty/old; run
  `init-db` against the same `--db`.
- **`database schema vN is newer`** — the code is older than the DB. Upgrade
  the code; do not delete the audit trail.
- **doctor says MISSING for a key you set** — the CLI loads the repo `.env`
  and `~/.config/commodities-news/env` automatically; confirm the line is
  `KEY=value` in one of those files and the file is readable. systemd and cron
  use the same env file; no shell sourcing is required.
- **`Kite credentials are missing`** — set `KITE_API_KEY` and
  `KITE_ACCESS_TOKEN`; refresh the token with
  `python3 scripts/auto_zerodha_login.py`.
- **Kite login cannot listen** — only affects the manual fallback; the default
  callback port 8080 is busy. Pass `kite-login --port 8090` and register the
  same redirect URL in the Kite app, or use the auto script.
- **`mail.provider: auto` resolved to null** — either Gmail credentials are
  absent or there are no recipients. `doctor` says which; the dry-run outbox
  still proves rendering.
- **No email in dry-run** — expected; look in `var/outbox/*.eml`.
- **A cycle failed on `price_monitor`** — a missing/expired Kite token is an
  operational failure, not a crash. Other steps still ran; fix the token and
  re-run.
- **Feed verdicts differ by host** — expected. Re-run the phase-1 smoke test on
  the target host; `unreachable` is not `dead`.

## 10. Live-run gate

Do not flip `mail.provider: smtp` or run without `--dry-run` until:

1. all tests and `scripts/dev_check.sh` pass from the target host;
2. the phase-1 smoke test has been re-run on that host;
3. `doctor` is `OK` with only expected warnings;
4. the offline demo and one live dry-run cycle have both been inspected;
5. the 14-day dry run has been evaluated against the spec's kill criteria;
6. `KITE_ACCESS_TOKEN` refresh and DB backups are proven.

## 11. MORNING CHECKLIST

Run these in order. Commands assume `cd ~/commodities-news` and the venv
activated; `$ENV` is `~/.config/commodities-news/env`.

1. **Add keys to the env file and lock it down.**

   ```bash
   install -d -m 700 ~/.config/commodities-news
   install -m 600 /dev/null ~/.config/commodities-news/env
   $EDITOR ~/.config/commodities-news/env       # OPENCODE_API_KEY, Gmail, EIA, FRED, Kite
   chmod 600 ~/.config/commodities-news/env
   ls -l ~/.config/commodities-news/env
   ```

   Expected: `-rw------- ... env`.

2. **Initialize or migrate the database.**

   ```bash
   python3 -m commodities init-db
   ```

   Expected: `initialized database var/commodities.db (schema v5, journal=wal, foreign_keys=True)`.

3. **Run the no-key demo.**

   ```bash
   python3 -m commodities demo --db var/demo.db --outbox var/demo-outbox --now 2026-11-17T10:30:00+05:30
   ```

   Expected: `cycle ok (7 steps)`, `1 alert, 1 brief, 1 health .eml`, exit 0.
   Inspect one alert:

   ```bash
   grep -E "^(Subject|MOVE|LIKELY DRIVER|Automated summary)" var/demo-outbox/*-alert-*.eml
   ```

   Expected: a subject, `MOVE`, `LIKELY DRIVER`, and the fixed footer.

4. **Run `doctor`.**

   ```bash
   python3 -m commodities doctor --dry-run
   ```

   Expected: `result: OK` with warnings only for keys you deliberately left
   unset. Every check must show `schema v5`.

5. **Make one real OpenCode call.**

   ```bash
   python3 -m commodities.llm --live-check
   ```

   Expected: a JSON line with `status: ok`, model ids and token/cost
   accounting. Without `OPENCODE_API_KEY` it prints `skipped: no key` and exits
   0. No assistant text and no key are printed.

6. **Check the Kite instrument mapping.**

   ```bash
   python3 -m commodities.prices --check-kite
   ```

   Expected: four instruments (`gold`, `silver`, `copper`, `crude`), each with
   a resolved `MCX` front-month `tradingsymbol` and expiry. A missing token
   fails here with a clear message; run step 7.

7. **Refresh the daily Kite token.**

   ```bash
   python3 scripts/auto_zerodha_login.py --env ~/.config/commodities-news/env
   python3 scripts/auto_zerodha_login.py --check
   ```

   Expected: `Kite access token refreshed for AB1234 ... value not printed`,
   then `Kite token OK for user AB1234`. The 08:40 timer runs this
   automatically; the manual command is for the first run or a missed timer.
   Re-run step 6.

8. **Run one live dry-run cycle.**

   ```bash
   python3 -m commodities cycle --dry-run --now 2026-11-18T10:30:00+05:30
   ```

   Expected: `cycle ok (dry-run, run_log id=...)`; price and news steps report
   real counts; `data_pollers` runs only if a window is due; mail writes
   `.eml` files and sends nothing. Inspect:

   ```bash
   python3 -c 'import sqlite3; c = sqlite3.connect("var/commodities.db"); [print(*row) for row in c.execute("select id, component, ok, detail from run_log order by id desc limit 3")]'
   ```

   Expected: one new `cycle` row with `ok=1`. The `sqlite3` CLI is optional;
   this uses the stdlib `sqlite3` module instead.

9. **Run one real cycle (only after steps 1–8 are clean).**

   ```bash
   python3 -m commodities cycle
   ```

   Expected: exit 0 and either no alert (quiet) or an alert in the recipient
   inbox. If `mail.provider: auto`, check `doctor` first: it must say
   `provider smtp`. The first Gmail send may land in spam; mark it not spam.

10. **Install the timers.**

    ```bash
    ./deploy/install.sh --enable
    ```

    Expected: each `commodities-*.timer` copied and enabled; no sudo.

11. **Verify the timers.**

    ```bash
    systemctl --user list-timers 'commodities-*'
    # Expect the 30-minute cycle plus the 2-minute poller timer and the
    # 5-minute event timer (plus briefs, heartbeat, doctor, backup, kite).
    systemctl --user status commodities-cycle.timer
    journalctl --user -u commodities-cycle.service -n 20 --no-pager
    ```

    Expected: cycle every 30 minutes, briefs at 08:30/22:00 IST, heartbeat at
    09:00 IST, backup daily; the last cycle service exited 0.

If any step fails, stop and fix it before sending real mail. The 14-day
dry-run evaluation starts only after all eleven steps pass.
