# Evaluation harness and the 14-day dry run

Build-order step 9. This document defines every metric in
`python -m commodities.eval`, the sample sizes it needs, how to set the kill
thresholds before the run, and what the current schema cannot measure.

The harness is **read-only** and offline. It opens SQLite with `mode=ro` and
`PRAGMA query_only = ON`; it never inserts, updates or migrates, and it makes no
network request. A report can be run against a copy of the production database
while the pipeline is live.

## Commands

From the repository root `/home/dnfy/Desktop/commodities-news`:

```bash
# Full report, Markdown to stdout (the default)
python3 -m commodities.eval report --db var/commodities.db --days 14

# Full report as JSON
python3 -m commodities.eval report --db var/commodities.db --days 14 --json

# Write the report to a file; prints only the destination
python3 -m commodities.eval report --db var/commodities.db --days 14 \
  --markdown --out var/eval/report-2026-11-18.md

# Pin the clock for a reproducible dry run
python3 -m commodities.eval report --db var/commodities.db --days 14 \
  --now 2026-11-18T18:00:00Z --json

# Feed bake-off only
python3 -m commodities.eval bakeoff --db var/commodities.db --days 14
python3 -m commodities.eval bakeoff --db var/commodities.db --days 14 --json

# Only the evaluation tests
python3 -m unittest discover -s tests -p 'test_eval_*.py' -v

# Full suite
python3 -m unittest discover -s tests -v
```

Exit codes are `0` for a report, and `2` for bad arguments, a missing database,
or a database without the core schema (run `commodities init-db --db PATH`).
`--out FILE` creates parent directories and writes UTF-8; `--json` and
`--markdown` are mutually exclusive. Markdown tables are clipped so no line is
longer than 100 characters.

### CLI wiring still needed in `commodities/cli.py`

The main CLI does not own this package. Add one subcommand that forwards
arguments to `commodities.eval.__main__`:

```text
commodities eval report --db PATH --days 14 [--json|--markdown] [--out FILE] [--now ISO]
commodities eval bakeoff --db PATH --days 14 [--json|--markdown] [--out FILE] [--now ISO]
```

`commodities.eval.__main__.main(argv)` returns the process exit code and can be
called from a thin `argparse` handler. Keep the read-only open; do not route
this through `db.init_db` or `db.open_initialized`, which migrate a database.

## Report sections and formulas

All timestamps are read as UTC. Days are counted from `--now` backwards, so
`--days 14` means `[now - 14 days, now]`.

### 1. Move coverage (`eval/moves.py`)

A **move** is a return over exactly 30 minutes between two ticks from the same
`price_ticks.source` (the same contract). The rules are:

1. Both endpoints are in the window; the whole 30-minute window is inside
   `[start, end]`.
2. Both endpoints are in the same trading session. The default is the spec's
   MCX session: Monday-Friday, 09:00-23:30 Asia/Kolkata. A window that crosses
   the overnight break, a weekend, or a roll is rejected.
3. Every internal gap is at most 10 minutes. A 30-minute window with only the
   two endpoints is rejected; one missing 5-minute bar is tolerated.
4. Windows come from one source. A roll from `kite:GOLD26DECFUT` to
   `kite:GOLD27FEBFUT` cannot create a return because the two contracts are
   separate groups.

The harness then selects the largest absolute moves. Overlapping windows of
the same instrument are not double-counted: the largest window wins, then the
next-largest **non-overlapping** one, until 10 moves exist across instruments.
Per-instrument top-10 lists are built with the same rule.

```text
candidate_windows = every valid 30-minute window before overlap suppression
denominator       = number of selected largest moves, at most 10
covered           = selected moves with at least one analysis whose trigger
                    window overlaps [move.start, move.end] and whose instrument
                    matches
coverage          = covered / denominator * 100
pass_only         = selected moves covered by a verdict="pass" analysis
```

A fallback analysis (`analyses.fallback = 1`) remains visible as diagnostic
**coverage** (`covered`), but it is **not** a verified driver: a fallback is a
plain move alert that says the driver is unclear. The kill criterion therefore
uses `pass_only` (verdict="pass"). Six fallback-only moves out of ten are a
`KILL`, even though the diagnostic `covered` count is six.

Sample rules:

* `denominator = 0`: the move criterion is `NOT MEASURED` (`0/0`).
* `0 < denominator < 10`: `INCONCLUSIVE`; the kill criterion needs a full ten.
* `denominator = 10`: `KILL` when `pass_only < 6`, otherwise `PASS`.
  `covered` and its percentage stay in the report as a diagnostic.

Reports also include the per-move window, source, magnitude, and covering
analysis ids.

### 2. Timing and consequence risk (`eval/timing.py`)

For every analysis created in the window:

1. Resolve the move start from `triggers.window_start_utc`; if the analysis has
   no trigger row, use `context_json.trigger.window_utc[0]`.
2. Resolve every cited id against the stored context pack:
   * `H*` item -> `pub_utc` (article publication);
   * `D*` data point -> `as_of_utc` (data vintage);
   * `E*` event -> `time_utc`.
3. Classify against the move start:
   * `before`: source time < move start (a possible cause);
   * `after`: source time > move start (a possible consequence);
   * `unclear`: unknown id, missing timestamp, or no trigger window; a
     timestamp exactly equal to the start is also `unclear`.

Driver-level measures:

```text
consequence_risk = drivers with at least one "after" citation
                   / drivers with at least one "before" or "after" citation
acknowledgement  = drivers with an "after" citation whose analyst timing is
                   "after" or "unclear" (or whose claim/summary explicitly
                   says the source may be a consequence)
ack_rate         = acknowledged / drivers with an "after" citation
```

`source_consequence` is the item-level share `after / (before + after)`.
`n=0` when no citation can be classified. The full per-analysis/per-driver
detail is in JSON; Markdown shows the headline numbers.

### 3. Lateness and feed volume (`eval/lateness.py`)

For each configured feed, over **non-backlog** items whose `first_seen_utc` is
in the window:

```text
lag_i        = first_seen_utc_i - pub_utc_i          (seconds; may be negative
                                                      if a clock is wrong)
median lag   = statistics.median(lag_i)
p90 lag      = nearest-rank 90th percentile:
               sorted(lags)[ceil(0.9 * n) - 1]
items/day    = non-backlog items / window length in days
undated share= items without a parseable pub_utc / non-backlog items
```

Nearest-rank p90 is deliberate: no interpolation, so the number is always an
actual observed lag. `n=0` is printed when there are no dated items; median,
p90 and undated share are `n/a`, not zero.

Backlog rows are stored with `items.is_backlog = 1` and are excluded from every
lag, volume, relevance, first-to-publish and move-coverage metric. The report
counts them explicitly (`backlog_excluded`). A feed with no items reports
`item_count = 0`, `items_per_day = 0.0`, and `n/a` lag.

`health_counts` is one count per configured feed from the current
`feeds.last_status` mirror, not a poll-history percentage. Schema v2 has no
feed-health history table, so a feed that was down for three days and is alive
now still shows `alive`.

### 4. False triggers (`eval/quality.py`)

```text
false trigger = a price trigger whose selected analysis context pack contains
                zero items AND zero events
noise share   = false triggers / price triggers with a parseable context pack
```

Triggers with no analysis are `unmeasured`, not noise. An unparseable
`context_json` is counted as `invalid_context` and excluded from both numerator
and denominator. This is the "no news and no event, so the alert had no story"
check; it is not a claim that the price move itself was false.

### 5. Verifier rejections (`eval/quality.py`)

```text
rejected          = analyses with verdict="fail" OR analyses.fallback = 1
rejection share   = rejected / analyses created in the window
```

Reasons are read from `verifier_json.issues[].problem`, whitespace-normalised
and grouped by exact text. A rejection without an issue gets
`unspecified verifier failure`; a fallback without a verifier issue gets
`fallback: no verified driver`. `unknown` counts analyses with no verdict and
no fallback. A very low rejection rate is a signal to spot-check the verifier by
hand, not proof of correctness.

### 6. Cost (`eval/quality.py`)

The harness detects `analyses.cost_usd` and `analyses.allowance_usd` with
`PRAGMA table_info`:

* both columns absent (schema v1): status `not recorded`, totals `None`, no
  invented zero;
* `cost_usd` present: one row per analysis plus a UTC-day rollup;
* `allowance_usd` present: per-analysis values are shown, and the daily cap is
  the maximum recorded positive value for that UTC day. A zero allowance is
  treated as not set, matching the heartbeat's convention;
* if the column exists but every value is zero, the message says so: treat it
  as unpopulated until the integration writes spend.

`days_with_cost` counts UTC days with analysis rows, including a recorded
`$0.00` day.

### 7. Reader value (`eval/quality.py`)

Schema v1 has no feedback table and no agreed feedback mechanism. The report
says **`not captured in v1`** and the kill criterion is `NOT MEASURED`.

If a table whose name contains `feedback` exists, the harness looks for a
column named `rating`, `verdict`, `feedback`, `value`, `usefulness` or `label`
and counts case-insensitive values:

```text
useful       = useful, yes, y, true, 1, up, helpful
not useful   = not_useful, not useful, no, n, false, 0, down, unhelpful
already known= already_known, already known, already_knew, already knew, known,
               knew, duplicate
bad share    = (not useful + already known) / all responses
```

A feedback table with no rows is `NOT MEASURED` (`n=0`). A table with no
recognisable rating column is `table_present_unreadable`.

### 8. Feed bake-off (`eval/bakeoff.py`)

Per feed, over non-backlog items whose `first_seen_utc` is in the window:

| Metric | Formula |
|---|---|
| Availability | `last_status` is `alive` or `stale`; `unknown` is available only when the feed has items. This is the current mirror, not uptime. |
| Lag | Median and nearest-rank p90 of `first_seen_utc - pub_utc` (same as lateness). |
| Items/day | Non-backlog items / window days. |
| Relevance rate | Items with a non-empty `commodities` tag / all items. |
| First-to-publish | Share of multi-feed near-duplicate clusters where this feed has the unique earliest `first_seen_utc`. |
| Move coverage | For each of the ten largest moves, credit the feed if it has a non-backlog item tagged to that instrument with publication time in `[move.start - 3h, move.end + 30m]`; rate = hits / measurable moves. |

Near-duplicate clustering:

1. Normalise titles with the collector's `normalise_title`.
2. Union exact `title_norm` groups within 36 hours.
3. Add fuzzy pairs when the token-set Jaccard is at least 0.9 (or the shorter
   title has at least four tokens and containment of the shorter title is at
   least 0.9, which catches a one-word addition), the items are from different
   feeds, and their first-seen times are within 36 hours.
4. Count only clusters with at least two feeds.
5. The winner is the feed with the unique earliest `first_seen_utc`. An exact
   tie credits no feed and is counted as a tie, not resolved alphabetically.

`first_publish_share` is `wins / clusters the feed participated in`; the JSON
also reports `first_publish_share_all` (`wins / all multi-feed clusters`) so a
feed that ignores half the stories is not rewarded by a small denominator.

Labels are recommended only when the feed has at least **20 non-backlog
items** and there are at least **10 measurable moves**. Otherwise the label is
`insufficient data (n=<items>)`, with the missing sample stated. The report's
`sample_sufficient` flag is true only when every configured feed clears both
minimums. When a feed's sample is sufficient:

| Label | Rule |
|---|---|
| `trigger` | Median lag <= 30 min, relevance >= 50%, move coverage >= 50%. |
| `headline` | Median lag <= 3 h, relevance >= 30%, and (move coverage >= 30% or first-to-publish >= 50%). |
| `context` | Relevance >= 20% but the trigger/headline tests fail. |
| `noise` | Relevance < 20% and no top-move coverage, or relevance below 20% with no other evidence. |

`headline` is the spec's "headline wire". Thresholds are constants in
`bakeoff.py`; record them before the run.

## Kill criteria and statuses

`build_report` emits exactly three criteria. Statuses are literal strings:

| Criterion | Status rule |
|---|---|
| Move coverage (10 largest) | `KILL` if fewer than 6 of 10 have a **verified** (`verdict="pass"`) driver; `PASS` at 6 or more; `INCONCLUSIVE` if fewer than 10 moves exist; `NOT MEASURED` if 0. Pass-or-fallback coverage stays visible as a diagnostic only. |
| Reader value (>30% bad) | `KILL` if bad share > 30%; `PASS` otherwise; `NOT MEASURED` when no usable feedback exists or responses are 0. |
| Lateness vs move-to-news gap | `KILL` if the median wire-feed first-seen lag is longer than the median post-move publication gap; `PASS` otherwise; `INCONCLUSIVE` if either side has no data. |

The **move-to-news gap** is computed from the ten selected moves only. For each
move, take the earliest non-backlog item tagged to the instrument published at
or after the move start and within six hours of the move end; the gap is
`pub_utc - move.start_utc`. The median is over moves that have such an item.
This is a publication gap; comparing it with the first-seen lag answers the
spec's question "is the news always after the fact by the time we see it?".
The lag side uses wire-role feeds when any wire feed has a dated item; if the
config has no wire feed, it falls back to all feeds and says so in the detail.

The overall decision is:

* `KILL` if any criterion is `KILL`;
* otherwise `INCONCLUSIVE` if any is `INCONCLUSIVE`;
* otherwise `NOT MEASURED` if any is `NOT MEASURED`;
* otherwise `PASS`.

A `NOT MEASURED` criterion is listed in the report; it is not silently treated
as a pass. The reader-value criterion will keep overall decisions at
`NOT MEASURED` in v1, which is honest: there is no feedback data.

## Set the thresholds before the 14-day dry run

The thresholds are code constants so they cannot drift with config during the
run. Before the first dry-run day, record the following in the run log or a
signed note:

```text
Evaluation start (UTC):        ____________________
Evaluation end (UTC):          ____________________
Report window (days):          14
Move coverage minimum:         6 of 10
Reader bad-response maximum:   30%
Lateness rule:                 wire median first-seen lag <= move-to-news gap
Bake-off sample minimum:       20 items/feed and 10 measurable moves
Code commit:                   ____________________
Operator:                      ____________________
```

Change the constants **before** the run if the team agrees to different
values:

| Constant | File | Default |
|---|---|---|
| `MOVE_COVERAGE_MINIMUM` | `src/commodities/eval/report.py` | 6 |
| `READER_BAD_MAXIMUM` | `src/commodities/eval/report.py` | 0.30 |
| `MOVE_NEWS_GAP_HOURS` | `src/commodities/eval/report.py` | 6.0 |
| `MIN_ITEMS_FOR_LABEL` | `src/commodities/eval/bakeoff.py` | 20 |
| `MIN_MOVES_FOR_LABEL` | `src/commodities/eval/bakeoff.py` | 10 |
| `CONTEXT_LOOKBACK_HOURS` | `src/commodities/eval/bakeoff.py` | 3.0 |
| `CONTEXT_LOOKAHEAD_MINUTES` | `src/commodities/eval/bakeoff.py` | 30 |
| `TITLE_JACCARD_THRESHOLD` | `src/commodities/eval/bakeoff.py` | 0.9 |
| `TITLE_CONTAINMENT_THRESHOLD` | `src/commodities/eval/bakeoff.py` | 0.9 |
| `TITLE_WINDOW_HOURS` | `src/commodities/eval/bakeoff.py` | 36.0 |

After the run starts, do not change a threshold. Re-run against the same
database copy with `--now` pinned to the end instant so two reports are
comparable.

## Running the 14-day dry run

1. **Confirm dry-run.** Keep `mail.provider: null` (or pass `--dry-run` to the
   cycle and brief jobs). The evaluation harness is read-only regardless.
2. **Freeze the start.** Record the date and commit above. Let the cycle,
   collector, pollers, analyst/verifier and briefs write for 14 days. Run the
   report daily as a health check; the decision uses the final day.
3. **Check data presence before deciding.** A report with `n=0` is not a pass.
   At minimum:
   * `move_coverage.denominator` should reach 10;
   * `lateness.item_count` should be non-zero for the wire feeds;
   * `bakeoff.clusters` should be non-zero before reading first-to-publish;
   * `quality.verifier.total` should be non-zero before reading rejection rate.
4. **Final run.** Pin `--now` to the end instant and write both Markdown and
   JSON to `var/eval/`. Keep the JSON as the machine-readable audit trail and
   the Markdown as the human summary.
5. **Reader value.** If no feedback table exists, the email usefulness kill
   criterion stays `NOT MEASURED`. Do not replace it with a proxy; either add a
   feedback table and collect responses, or record that criterion as
   unmeasured in the decision note.
6. **Decide.** Any `KILL` means the next step in the spec is a decision (pay for
   a better feed, change the design, or stop), not more tuning.

```bash
mkdir -p var/eval
python3 -m commodities.eval report --db var/commodities.db --days 14 \
  --now 2026-12-02T18:00:00Z --json --out var/eval/report.json
python3 -m commodities.eval report --db var/commodities.db --days 14 \
  --now 2026-12-02T18:00:00Z --markdown --out var/eval/report.md
python3 -m commodities.eval bakeoff --db var/commodities.db --days 14 \
  --now 2026-12-02T18:00:00Z --markdown --out var/eval/bakeoff.md
```

## What v1 cannot measure

These are reported as `n=0`, `NOT MEASURED` or `inconclusive`; they are never
estimated from unrelated data:

* **Reader value.** No feedback table, no agreed reply/link mechanism. Email
  usefulness and "already knew it" cannot be measured.
* **Consensus surprise.** Free feeds carry the released value, not the market
  expectation. The tool can say an EIA/FOMC event happened, not whether it
  surprised.
* **Feed uptime history.** `feeds` stores only the latest status. A feed that
  failed overnight and recovered looks `alive` now.
* **True publication revisions.** `pub_utc` is the feed's claimed date; a
  publisher correction is a new row, and the harness does not second-guess it.
* **Full article text / paywalled wires.** Only the feed's title/description
  is stored, and article pages are never fetched.
* **Market depth, order flow, physical premiums, analyst research.** Not
  available from the configured free sources.
* **Per-recipient attribution.** A feedback table, if added, is counted by
  response; v1 has no recipient identity to break down beyond the recipient
  list stored on the email.
* **Email opens / clicks.** No tracking is implemented.
* **A holiday calendar.** The session check treats a weekday holiday as open;
  a day with no ticks simply produces no moves.

## Schema compatibility

The harness detects optional `analyses` columns with `PRAGMA table_info` and
works with both schema versions:

| Column | Effect when present | Effect when absent |
|---|---|---|
| `fallback` | A `fallback=1` analysis is a diagnostic covered move, never a verified one; the kill criterion uses `pass_only`. | Only `verdict="pass"` covers a move. |
| `cost_usd` | Per-analysis and per-day cost. | Cost is `not recorded`. |
| `allowance_usd` | Maximum positive value per UTC day. | Allowance is `None`. |
| `billing_source` | Shown per analysis in the cost detail. | Blank. |
| `transport`, `session_id` | Detected and listed in `schema.optional_analyses_columns`; no metric depends on them. | Not required. |

`to_dict()` includes `schema.analyses_columns` and a boolean map, so a report
always states which generation of the schema it read.

## Deliberate decisions and ambiguities

1. **Coverage is verified-only for the decision.** The spec says "verified
   driver", so the kill criterion uses `pass_only`. `covered` (pass or
   fallback) is kept as a diagnostic with its own percentage; the kill detail
   names both so the fallback-only case cannot be mistaken for a pass.
2. **Session is the spec's MCX session.** The CLI is database-only and has no
   `--config`; the default is Monday-Friday 09:00-23:30 Asia/Kolkata. A custom
   session can be passed to `build_report(..., session=SessionConfig(...))` by
   an integration that loads config. Offline replay fixtures with a synthetic
   full-day session produce no moves unless the caller overrides it.
3. **Overlap suppression.** The top ten are the ten largest **non-overlapping**
   windows per instrument. Without this, one large move would fill several
   slots with shifted windows.
4. **Window boundary.** A move must be fully inside the report window. A
   window that starts before `--days` and ends inside is not counted.
5. **p90 is nearest-rank.** No interpolation; the figure is always a real
   observed lag.
6. **Items/day uses the report window**, not active days. A feed that published
   everything in one day still divides by 14.
7. **Lateness filters on `first_seen_utc`**, because the report asks what was
   collected in the window. A very old article first seen inside the window is
   counted (unless it is a first-poll backlog row).
8. **Cost days are UTC days.** This is the storage timezone; it avoids a
   timezone-dependent report. The email cap remains an IST-day rule in the
   mailer.
9. **Move-to-news gap uses publication time**, not first-seen time. That makes
   the comparison meaningful: feed delay versus the market's own gap to news.
10. **Bake-off labels need 20 items and 10 moves.** A smaller sample says
    `insufficient data (n=...)`. The label is a recommendation, not a verdict;
    the operator still decides what to drop.
11. **First-to-publish ties credit nobody.** An exact same-second first-seen on
    two feeds is reported as a tie, not resolved by feed name.
12. **Health is a snapshot.** The current mirror is what exists; no historical
    availability percentage is fabricated.

## Tests

The evaluation tests build a temporary database from explicit rows and never
open a socket. They cover:

| File | Covers |
|---|---|
| `tests/test_eval_moves.py` | roll and gap rejection, largest selection, overlap suppression, coverage numerator/denominator, pass vs fallback, n=0. |
| `tests/test_eval_timing.py` | before/after/unclear, unknown ids, missing windows, consequence acknowledgement, unreadable analyst JSON. |
| `tests/test_eval_lateness.py` | median/p90, backlog exclusion, undated share, items/day, n=0. |
| `tests/test_eval_quality.py` | false triggers, verifier reasons, cost with v1 and v2 columns, reader value. |
| `tests/test_eval_bakeoff.py` | first-to-publish, ties, relevance, move coverage, labels, insufficient data. |
| `tests/test_eval_report.py` | KILL/PASS/INCONCLUSIVE/NOT MEASURED, deterministic Markdown/JSON, 100-column limit. |
| `tests/test_eval_cli.py` | rc=0 reports and rc=2 for missing/uninitialized databases, JSON to file. |
