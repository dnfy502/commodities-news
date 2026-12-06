# Briefs and heartbeat (build-order step 8)

This document covers the two scheduled jobs that keep the pipeline honest:

| Job | Code | `run_log` component |
|---|---|---|
| Morning brief | `src/commodities/jobs/brief.py` | `brief:morning` |
| Evening brief | `src/commodities/jobs/brief.py` | `brief:evening` |
| Daily heartbeat | `src/commodities/jobs/heartbeat.py` | `heartbeat` |

Both jobs are plain code. **Neither calls an LLM.** The analyst and verifier
have already written their output to `analyses`; these jobs only read it.

## Public API

```python
from commodities.jobs.brief import (
    BriefRequest, BriefResult, run_brief,
    brief_period, previous_successful_brief, compute_move,
    collect_drivers, collect_events, collect_observations,
)
from commodities.jobs.heartbeat import HeartbeatResult, run_heartbeat

run_brief(config, conn, BriefRequest(kind="morning", now=..., dry_run=True),
          *, mailer=None, now=None) -> BriefResult

run_heartbeat(config, conn, *, now=None, dry_run=True, mailer=None,
              always=False) -> HeartbeatResult
```

`mailer` is injectable, which is how tests run the live-send path without a
socket. With no mailer, `dry_run=True` (the default) builds the phase-6
`NullMailer` and writes one `.eml` under `paths.outbox_dir`. `run_brief`'s
`now` keyword overrides `BriefRequest.now`; `run_heartbeat` accepts an ISO
string or an aware `datetime`.

`BriefResult.status` is one of `sent`, `dry_run`, `suppressed`, `failed`.
`HeartbeatResult.status` uses the same values. A `suppressed` run is a
**successful job** that intentionally wrote no email (cap, re-run lock, or a
clean heartbeat without `always=True`). Only `failed` should produce a non-zero
process exit. This separation is deliberate: whether mail left the machine is
not the same question as whether the job ran.

## Brief period

The period is `[previous successful brief of the same kind, now]`.

* The previous anchor is the newest `run_log` row with component
  `brief:morning` or `brief:evening` and `ok=1`, **and** a `detail.status` of
  `sent` or `dry_run`. A suppressed run (daily cap or re-run lock) is
  `ok=1` but did not produce an email, so it is skipped; otherwise a suppressed
  day would silently shorten the next period. A failed run is skipped for the
  same reason.
* If no previous successful brief exists, the period falls back to **12
  hours**. That covers the first morning/evening run after installation
  without claiming a full day of history the store does not have.
* The period end is `now`, and both bounds are printed in the move section in
  IST plus a UTC line.

The morning and evening anchors are independent: a failed evening run does not
move the morning period, and vice versa.

The brief run writes exactly one `run_log` row (started at `now`), with
`status`, period bounds, subject, email id, reason, counts and warnings. The
row is written even when the brief is suppressed, so the operator can see why.

## Move table

The table is always exactly four rows, in this order: **Gold, Silver, Copper,
Crude**. A reduced config still renders four rows; a missing instrument falls
back to its title-cased name and the default 09:00–23:30 IST session.

### Return rule

For each instrument:

1. Look back up to 48 hours before the period start (enough to find the last
   tick before a mid-session period start).
2. Pick the **latest trading session** that has at least one tick in the
   period. For a morning brief at 08:30 IST this is the previous MCX session;
   for an evening brief it is the current session to date.
3. Clip the reporting window to `max(period_start, session_start)` …
   `min(now, session_end)`.
4. Pick the source of the **latest tick in that window** (the current
   contract). Never mix two sources.
5. Baseline = that source's last tick at/before the window start. Endpoint =
   that source's last tick at/before the window end. The endpoint must be
   within **30 minutes** of the window end (normal five-minute bar alignment);
   otherwise the row is `n/a`, not a stale number.
6. Baseline and endpoint must be in the **same trading session** and the
   endpoint must be later than the baseline. Otherwise `n/a`.

The rendered `Window` column is the actual baseline-to-endpoint duration, not a
rounded claim. During a roll, the table uses only the new contract; if the new
contract has no baseline yet, the row is `n/a` until it does. A session gap is
never spliced into a return.

The section header also prints:

```text
  Period: 17 Nov 2026 08:30 IST to 18 Nov 2026 08:30 IST
  UTC:    2026-11-17T03:00:00Z to 2026-11-18T03:00:00Z
  One source and one session; gaps are never spliced.
  Instrument   Move  Window  Latest tick
  Gold        +1.2%  14h25m  17 Nov 2026 23:25 IST [2026-11-17T17:55:00Z]
  Copper        n/a       -  17 Nov 2026 23:25 IST [2026-11-17T17:55:00Z]
```

`n/a` means the data cannot support a return. It does **not** mean flat. The
latest tick is still shown so a reader can distinguish “no data” from “data
stopped”. Tiny non-zero moves (below the template's 0.05% flat threshold) render
as `flat`, the existing mail convention.

### Why the phase-6 template table is patched

`BriefInput.moves` requires a numeric `move_pct` for every row. The job renders
the body with `render_brief` for all validation, formatting, section order and
the fixed footer, then replaces only the move section with its own four-row
table so missing returns can be `n/a` and every row can carry a latest tick.
The rest of the email is untouched template output.

## Drivers

Drivers come from `analyses` rows in the period:

```sql
WHERE a.created_at >= period_start AND a.created_at <= now
  AND a.verdict = 'pass'
  AND COALESCE(a.fallback, 0) = 0   -- fallback only if the column exists
ORDER BY a.created_at DESC, a.id DESC
```

*Historical note: an earlier draft accepted `fallback = 1` rows as drivers.
That was wrong and was fixed (AUDIT P0-1): a fallback is the verifier-rejected
"driver unclear" move alert, not evidence. Fallback rows are counted only as
`analyses_rejected`, which lets the summary say no verified driver was found.*


* The analysis is joined to `triggers` for the instrument. If the trigger row is
  missing, the context pack's `trigger.instrument` is used as a fallback.
* Only the four brief instruments are considered. Other analyses are counted as
  skipped.
* The `analyses.fallback` column exists in schema v3 and is checked
  defensively with `PRAGMA table_info` so an older or hand-built database still
  runs. A `fallback=1` row is excluded even if its verdict says `pass`.
* **Verifier bullets are preferred.** Each bullet's trailing citation marker
  (`[H1]`, `[E1, H1]`) is stripped and the code rebuilds the detailed source
  line from the stored context pack: headline source with publish and
  first-seen times, event time, or data as-of time. A bullet whose citations
  cannot be resolved from the pack is skipped rather than printed without a
  source.
* If a passing analysis has no usable verifier bullets, its **top-ranked
  analyst driver** (lowest `rank`) is used as the label, with the driver's cite
  ids.
* Bullets are deduplicated on normalised text (case, whitespace, terminal
  punctuation). Duplicate claims from a newer analysis win.
* At most **8** bullets. Analyses are read newest-first, so the cap keeps the
  most recent verified drivers; the final list is ordered by analysis time,
  with each analysis's bullets kept in verifier order.
* Each bullet is prefixed with the instrument display name unless the text
  already starts with it (for example `Gold: ...`).

There is no LLM call and no new `analyses` row.

## Events

The events section queries `events` for `scheduled_utc` in
`[now, now + 24h]`, excluding `cancelled`/`canceled`. It is sorted by time.
Each line shows the IST time with UTC in brackets, plus the event `kind` in
parentheses when it is not `other`:

```text
- FOMC statement: 19 Nov 2026 00:30 IST [2026-11-18T19:00:00Z] (fomc)
```

An empty section says `Nothing scheduled in the next 24 hours.`

## Supply and positioning

For every series in `observations` with a latest `as_of_utc <= now`:

* include it only if its `first_seen_utc` **or** `published_utc` is in the
  brief period (new data since the last brief);
* compare the latest value with the previous observation **by `as_of_utc`**
  (then `id`), not by insertion order;
* render value, unit, signed change (when a previous value exists), as-of time
  in IST with UTC, and source.

Series with no new observation are omitted; the section says `No new supply or
positioning data.` Series are sorted by newest `as_of_utc` first.

## Quiet day

A brief is quiet when **no instrument moved at or above its configured
`floor_pct`** and there are **no verified drivers**. A `n/a` move is not a
qualifying move; events ahead and old supply data do not make a day noisy.

A quiet brief still sends, with the code-generated line:

```text
SUMMARY
- Nothing unusual since the last brief.
```

A non-quiet brief gets a code-generated summary naming the above-threshold
moves, for example `Above-threshold move: Gold +1.2%, Silver -1.5%.` This
prevents the template's own quiet fallback from firing when only a driver, not
a move, made the day newsworthy.

## Brief mail policy

### Shared re-run lock

Briefs use a **60-minute re-run lock shared by morning and evening**, not the
per-instrument alert cooldown. If a brief email was sent/dry-run in the previous
60 minutes, the new brief is `suppressed` with a reason naming the previous
send. At exactly 60 minutes a new brief is allowed (the boundary matches
`EmailPolicy`'s cooldown convention). The alert cooldown is never consulted.

This is an application-level lock backed by `emails`, not a database lock. The
deployment's `flock` wrapper is still what prevents two jobs overlapping.

### Daily cap

`EmailPolicy.from_config(config, conn, now_utc=now).check("brief")` always
allows a brief: `limits.emails_per_day` is an **alert** cap, not a global mail
cap. Alerts consume it; briefs, heartbeats and health notices never do. A brief
is still suppressed by the 60-minute re-run lock below, and that suppressed run
writes no new `emails` row.

The scheduled brief/heartbeat jobs **do not send the `[Health] Daily email cap
reached` notice**; that notice remains owned by the alert mailer path. This
avoids a busy alert day producing another email and keeps routine scheduled
mail independent of alert volume.

### Send failure

The transport (real SMTP or fake) is called once; retries are the mailer's job.
A failed result or raised exception produces `status="failed"`, a `failed`
`emails` row (so the next heartbeat reports it), and a reason. A failed brief is
not counted by the daily cap.

### Idempotence

Running the same brief at the same `now` twice sends once:

1. the 60-minute lock sees the first email;
2. the second run writes a `brief:*` run-log row with `status="suppressed"` but
   no new email row.

The same-`now` reason says “re-running the same clock does not send a second
brief”. A failed send is retryable at the same instant because failed rows are
not in the lock query.

## Heartbeat

`run_heartbeat` collects and renders one `HealthInput`. The body has the fixed
`[Health]` subject and the sections `STALE FEEDS`, `PRICES STOPPED`, `SEND
FAILURES`, then `NOTES`. Problems come first; the all-clear summary is in
`NOTES` after any run-error/budget notes.

### What is a problem

A heartbeat sends when **any** of these is true:

| Check | Rule |
|---|---|
| Stale feed | An enabled feed's newest item is older than `limits.feed_stale_alert_hours` (24 h). `news.health.feeds_stale_since` also flags feeds that have never produced an item. |
| Prices stopped | During an open instrument session, the newest tick is older than `limits.stale_tick_minutes` (15 min), or no tick exists. Exactly 15 minutes is not yet stale. |
| Send failure | Any `emails` row with `status='failed'` in the last 24 h. |
| Run error | Any `run_log` row with `ok=0` in the last 24 h. An unfinished row is reported only after a 60-minute grace period, so a job still running is not called crashed and the heartbeat does not report its own row. |
| LLM budget | Spend today is at or over the cap. At exactly the cap the alarm fires (the spec says “when hit”); with a zero cap, only positive spend alarms. |

Feed verdicts of `dead`, `blocked` or `unreachable` are reported in `NOTES` as
informational lines but do **not** trigger a send by themselves. The spec's feed
trigger is 24 hours without a new item, which is the practical consequence; a
blocked feed with fresh items is a source-policy fact, not a pipeline outage.

### What is collected

* Per-feed `last_status`, `last_checked_utc`, newest item time and age. The
  machine-readable list is in `HeartbeatResult.checks["feeds"]`; the body shows
  an aggregate, the oldest alive feed, and one line per non-alive/non-stale
  feed.
* Per-instrument market-open flag, last tick, age, source and stale verdict in
  `checks["prices"]`.
* Last **successful** email (status `sent` or `dry_run`) with its kind, subject,
  time and status.
* Every failed email in the lookback, with redacted error text.
* Every run error in the lookback, with a redacted reason.
* LLM spend today vs the cap.

### LLM spend columns

Schema v2 has **`cost_usd` and `allowance_usd`**. The heartbeat computes spend
as `SUM(cost_usd + allowance_usd)` for the IST day and always uses
`limits.llm_spend_cap_usd_per_day` as the cap. On a Go plan `cost_usd` is zero
and the allowance is the budget consumed; adding it is what makes the cap fire.

*Historical note: an earlier implementation summed only `cost_usd` and used
`MAX(allowance_usd)` as the cap. That misreported a `$6.00` allowance as
`$0.00 of $6.00` and was fixed (AUDIT P1-4).*

### All-clear and `always`

* `always=False` (default): a clean run returns `status="suppressed"`, writes no
  email, and still writes a `heartbeat` run-log row. This is the alert-only
  safety net.
* `always=True`: a clean run sends the same compact note with `No problems
  detected.` plus feed/price/last-send/spend lines. This is the daily “still
  alive” note.

The 09:00 timer can use either mode. The mode is recorded in the run-log
detail (`always: true|false`) so the operator can see which one ran. Changing it
is a timer/CLI decision, not a code change.

### Re-run and cap

A standard `[Health]` email is not re-sent within **10 minutes** of a prior
sent/dry-run `[Health]` (the cap-notice subject is different and unaffected).
This prevents a manual re-run from duplicating the daily note. The global daily
email cap is applied to health mail as well; a capped heartbeat is
`suppressed` with the policy's reason.

### Secrets

The body is built from feed names, instrument names, configured recipients,
partial prior subjects and failure reasons. No environment variable is read.
Failure text is scrubbed for `password=`/`token=`/`secret=`/`api_key=` shapes
before it reaches the template, and the configured recipient list is never
printed in the body. Tests seed fake credentials and assert they never appear.

## Commands

From the repository root:

```bash
cd /home/dnfy/Desktop/commodities-news

# All tests (no network)
python3 -m unittest discover -s tests -v

# Only this phase
python3 -m unittest discover -s tests -p 'test_brief_*.py' -v
python3 -m unittest discover -s tests -p 'test_heartbeat_*.py' -v

# Fixture-driven render into a temporary var/outbox via NullMailer
python3 -m unittest discover -s tests -p 'test_*_fixture.py' -v
```

The fixture tests print nothing by default, but leave the rendered `.eml` in
their temporary config's `paths.outbox_dir`. The JSON inputs are documented in
`fixtures/brief/README.md`.

There is **no brief/heartbeat CLI subcommand yet** (see “Integration needs”).
Until one lands, an operator can pin a clock and run the job with the same
public API the future CLI will call:

```bash
python3 - <<'PY'
import sys
sys.path.insert(0, "src")
from datetime import datetime, timezone
from commodities.config import load_config
from commodities.db import init_db
from commodities.jobs.brief import BriefRequest, run_brief

config = load_config("config/config.yaml", load_env=False)
conn = init_db(config.paths.db)
now = datetime(2026, 11, 18, 3, 0, tzinfo=timezone.utc)
result = run_brief(config, conn, BriefRequest("morning", now, dry_run=True))
print(result.status, result.subject, result.reason)
conn.close()
PY
```

For a heartbeat, call `run_heartbeat(config, conn, now=..., always=True)` the
same way. Keep `dry_run=True` until the outbox copy reads well on a phone.

## Integration needs (not applied here)

These are recommendations for the config, schema and CLI owners. This work did
not edit their files.

1. **CLI.** Add `commodities brief --kind morning|evening [--now ISO]
   [--dry-run|--live]` and `commodities heartbeat [--now ISO]
   [--dry-run|--live] [--always]`. Both should print the result status, reason,
   counts and the `.eml` path in dry-run, and exit non-zero only for
   `status="failed"`.
2. **systemd timers.** Morning at `schedule.morning_brief` (08:30 IST), evening
   at `schedule.evening_brief` (22:00 IST), heartbeat at
   `schedule.heartbeat` (09:00 IST), each wrapped in `flock` as the spec
   requires. The heartbeat timer chooses `--always` for a daily note or omits
   it for alert-only behaviour.
3. **Config.** A `limits.brief_cooldown_minutes` key (default 60) would let the
   operator tune the shared brief lock without a code change. A
   `schedule.heartbeat_always: true|false` key would put the mode in config
   instead of the timer. Neither exists today; the constants are
   `BRIEF_LOCK_MINUTES` and the `always` argument.
4. **Schema.** Add `analyses.cost_usd` and `analyses.allowance_usd` to make the
   budget check real; the job already adapts when they appear. Add
   `analyses.fallback` if a plain move alert that could not name a driver
   should still supply a brief bullet. The current code detects and uses it.
5. **CC.** `EmailMessage` has one `recipients` tuple, so `recipients.cc` is not
   used by these jobs. If CC is wanted, the mailer/model needs a CC field; keep
   `recipients.to` as the delivered list until then.
6. **Schema/ops.** The shared brief lock and the heartbeat re-run guard are
   application-level queries on `emails`. They rely on the deployment's
   `flock` to prevent concurrent duplicate sends. Do not run briefs in parallel
   without that wrapper.

## Deviations and ambiguities

1. **“Period return” vs one session.** A 24-hour period necessarily contains
   an overnight break. Returning `previous brief → now` across that break would
   be a false intraday move, which the spec explicitly rejects for triggers.
   The table therefore reports the latest continuous session inside the period
   (full previous session for the morning brief, session-to-date for the
   evening brief) and prints the full period above it. Every return remains one
   source and one session.
2. **Sparse ticks extend the `Window` column.** The baseline is the last tick
   at/before the session window start, not forcibly at the period start. With
   normal five-minute bars the two coincide; with sparse data the actual window
   is shown, so the number is never presented as a tighter period than it is.
3. **`n/a` for a roll.** If the new contract has no baseline in the session,
   the row is `n/a` for that brief rather than showing the old contract's
   return under the new contract's latest tick. This is deliberate and
   documented in the table.
4. **Top-driver fallback.** The deliverable says “verifier bullets / top driver
   label”. The verifier's bullets are used when they resolve to sources; the
   top-ranked analyst claim is the fallback only when there are no usable
   verifier bullets.
5. **Feed verdicts.** The spec's heartbeat trigger is 24 hours of feed
   staleness. A `dead`/`blocked` verdict is shown in `NOTES` but does not
   trigger by itself; the stale check will fire after 24 hours of no items.
6. **Budget “when hit”.** The spec says the daily LLM cap sends a health email
   “when hit”. The code treats `spend >= cap` as the alarm (with a zero cap,
   only positive spend). The deliverable's “over cap” wording is a subset.
7. **`allowance_usd`.** No schema defines it. The job reads it as a daily cap
   value (`MAX`), falling back to config when absent or zero. If a future
   schema records per-call allowances instead, switch to `SUM`.
8. **Cap notice.** Scheduled brief/heartbeat jobs do not emit the
   `[Health] Daily email cap reached` notice; the alert path owns it. A capped
   brief returns the reason and is visible in `run_log`.
9. **`cc`.** The current `EmailMessage` contract has no CC field, so
   `recipients.cc` is ignored by these jobs.

## Tests

| File | Covers |
|---|---|
| `tests/test_brief_period.py` | fallback 12 h, morning/evening anchors, suppressed/failed anchors skipped, `now` override, same-now idempotence, shared 60-minute lock, cap suppression, message fields, NullMailer `.eml`, failed send, invalid request |
| `tests/test_brief_moves.py` | four rows on any config, `n/a`, period-return maths, roll handling (no baseline and latest-contract), overnight gap exclusion, partial data, flat threshold, quiet/non-quiet summaries |
| `tests/test_brief_drivers.py` | verified bullets and source lines, dedupe, cap 8, fail verdict exclusion, optional `fallback` column, top-driver fallback, uncitable bullets skipped, non-brief instruments skipped, next-24h events, observation comparison and filtering |
| `tests/test_heartbeat_health.py` | stale feed, prices stopped vs market closed, failed send, run errors and unfinished-run grace, budget over/at cap, missing columns, cap suppression, last send, per-feed checks, no secrets, `always=True`, dedupe |
| `tests/test_brief_fixture.py`, `tests/test_heartbeat_fixture.py` | JSON fixtures end-to-end through `NullMailer`, MIME headers, section order, phone width, redaction |

All tests use a temporary database and a temporary `var/outbox`; none opens a
network socket or touches the repository's `var/`.
