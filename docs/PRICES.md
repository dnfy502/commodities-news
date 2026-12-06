# Price monitor and price triggers (build-order step 2)

This document covers the code that turns Zerodha Kite Connect data into
`price_ticks` rows and `triggers` rows. It is deliberately narrow: the news
collector, context pack, analyst, verifier and mailer are later phases.

## 1. Shape

```
src/commodities/prices/
  sessions.py   MCX session maths (IST, weekdays, boundaries)
  kite.py       Kite Connect v3 client, instrument dump, roll rule, roll state
  series.py     merge/dedupe, session filter, 30-minute returns per contract
  triggers.py   floor vs sigma threshold, cooldown, suppression
  monitor.py    one operational pass: fetch -> store -> detect -> insert
  __main__.py   --replay / --check-kite / --calibrate
src/commodities/providers/prices.py
                CsvReplayProvider (offline) and KiteProvider (live adapter)
```

Data flow for one pass:

```
Kite instrument dump ──► front/next contract (roll rule)
        │
Kite 5-min candles ─────► Bar(source="kite:<tradingsymbol>")
        │
        ├─► price_ticks (instrument, ts_utc, close, source)
        │
        └─► per-source rolling returns ──► threshold ──► triggers (pending)
                                                           │
                                                    later phases read it
```

The store is the only hand-off. The price monitor writes no email and calls no
LLM. On a quiet cycle it writes ticks and nothing else.

### Why the source is part of the key

`price_ticks` is unique on `(instrument, ts_utc, source)`. The source is
`kite:<tradingsymbol>` (for example `kite:GOLD26DECFUT`) or `csv_replay` for
fixtures. A roll changes the source, which is how every consumer can tell the
two contracts apart without a new schema column.

## 2. Sessions

* MCX trades **09:00-23:30 Asia/Kolkata, Monday-Friday** from
  `instruments.*.session` in `config/config.yaml`.
* The start is inclusive, the end exclusive: 09:00 IST is open, 23:30 IST is
  closed, and a bar stamped 23:30 is dropped.
* IST is UTC+05:30 all year. **DST is irrelevant for India.** The code still
  uses `zoneinfo` so a future non-IST session would work, but there is no
  seasonal shift to model.
* `trading_date_ist()` is the IST calendar date. The midnight-UTC boundary
  matters: `2026-11-18T20:00:00Z` is already 01:30 IST on 19 November.
* `same_session(a, b)` is true only when both instants are inside the same
  session. Two times outside are not "the same session"; a Friday close and a
  Monday open are not.
* Holidays are **not** in the configuration. The module treats a weekday
  holiday as open. That is safe for triggers because no bars arrive, and the
  stale-tick check suppresses detection. The heartbeat is the right place to
  report a missing session.
* `session_bounds_utc(date)` returns UTC bounds for a local trading date. An
  overnight session (end <= start) ends on the following local day; a
  `00:00-00:00` session is a full 24 hours, used only by offline replay.

## 3. Instrument dump and contract selection

The authoritative endpoints are in
[`docs/research/data-sources.md`](research/data-sources.md) §1. The code uses
only these:

| Purpose | Request |
|---|---|
| MCX instrument dump | `GET https://api.kite.trade/instruments/MCX` |
| All-exchange dump (USD/INR) | `GET https://api.kite.trade/instruments` |
| Candles | `GET /instruments/historical/{instrument_token}/{interval}` |
| LTP | `GET /quote/ltp?i=...` |
| Volume/OI for the roll rule | `GET /quote?i=...` |
| Token health | `GET /user/profile` |

The dump needs **no auth in practice**; the code sends no `Authorization`
header for it. Quotes and history send
`Authorization: token <api_key>:<access_token>` plus `X-Kite-Version: 3`.

Kite's terms allow local storage for the account holder's own analysis. Keep
the raw OHLC series local; emails should carry derived summaries (the move,
direction, a short line), not forwardable price tables, and the recipient list
stays fixed in config.

### Caching

* `var/cache/kite_instruments_MCX.csv` (relative to the project root) holds the
  full dump, not just four rows. Expired tokens can never be re-fetched from
  Kite, so keeping the whole dump is deliberate.
* A sidecar `kite_instruments_MCX.meta.json` holds the ETag and fetch time.
* The cache is fresh when it was fetched after the most recent **08:00 IST**
  boundary and is no older than 24 hours. A conditional request sends
  `If-None-Match`; a 304 reuses the CSV.
* If a refresh fails and the cache is no older than 48 hours, the client uses
  the stale cache with an explicit `warning`; older than that it raises, so a
  dead network is visible instead of silently trading week-old contracts.

### Exact-name matching

Selection filters `exchange == "MCX"`, `instrument_type == "FUT"` and an
**exact** `name` match on `GOLD`, `SILVER`, `COPPER` or `CRUDEOIL`. It never
uses `tradingsymbol.startswith`, because that would also select `GOLDM`,
`GOLDGUINEA`, `GOLDPETAL`, `SILVERM`, `SILVERMIC` and `CRUDEOILM`.

The chain is sorted by `(expiry, tradingsymbol, token)`; expired rows are
dropped. The nearest non-expired expiry is the head of the chain.

`config/config.yaml` has placeholders such as `kite_symbol: GOLD_FRONT`.
`underlying_for()` strips `_FRONT` and maps the slug/placeholder through a
documented default table (`gold -> GOLD`, `crude -> CRUDEOIL`, ...). A future
`kite_underlying` config key overrides it. No contract symbol is hard-coded.

## 4. Roll rule

The active front month is stored per instrument in
`var/state/front_month.json`, written atomically (temp file, fsync,
`os.replace`). It is **not** in SQLite; the current schema (v2) has no
`roll_events` table.

Rule, applied in `decide_front_month()`:

1. **Initial resolution**: pick the nearest non-expired expiry. If that
   contract is already within three calendar days of its own expiry and a next
   contract exists, start on the next one. Starting on a contract that expires
   tomorrow would be wrong.
2. **Expiry roll**: when the active contract is within three calendar days of
   its expiry, switch to the next expiry.
3. **Volume roll**: when next-month volume exceeds active-month volume for two
   consecutive polls, switch to the next expiry. The rule cannot fire more
   than seven calendar days before the active expiry.
4. Once a contract has become active (including via an early volume roll), it
   stays active until its own expiry window. This prevents the next poll from
   seeing that the earlier contract is still listed and rolling backwards. A
   stale/expired token that is missing from the dump rolls to the nearest
   contract.

Worked examples with the synthetic dump dated 2026-11-18:

| Instrument | Chain (nearest first) | Active front | Why |
|---|---|---|---|
| GOLD | `GOLD26DECFUT` 12-04, `GOLD27FEBFUT` 02-05 | `GOLD26DECFUT` | nearest, 16 days to expiry |
| CRUDEOIL | `CRUDEOIL26NOVFUT` 11-19, `CRUDEOIL26DECFUT` 12-19 | `CRUDEOIL26DECFUT` | initial expiry window (1 day to Nov expiry) |
| COPPER | `COPPER26NOVFUT` 11-30, `COPPER26DECFUT` 12-31 | `COPPER26NOVFUT` | nearest, 12 days to expiry |

GOLD rolls on **2026-12-01**, three days before the 2026-12-04 expiry. The
fixture's next contract is ~10% higher, but no return spans the roll: see
`fixtures/prices/rollover/` and `tests/test_prices_series.py`.

The research note's line `next.expiry - today <= 3` is read here as the
**active/front** contract's expiry minus three days. Using the second-nearest
expiry would roll months too late. This is recorded as an ambiguity in §10.

## 5. The continuous series and returns

`series.py` does four things:

1. **Merge and sort** bars by `(ts_utc, source)`.
2. **De-duplicate** identical `(source, timestamp)` rows; a repeated timestamp
   from a different contract is kept as a separate series.
3. **Drop bars outside the session**, including the 23:30 bar, weekends and
   the 23:30-09:00 break.
4. **Compute rolling returns per source.** A 30-minute return is
   `close(t) / close(t - 30m) - 1`, using closes from **one** source.

A window is rejected when:

* its endpoints are not exactly 30 minutes apart on the bar grid;
* an internal gap exceeds 10 minutes (one missing 5-minute bar is tolerated,
  two consecutive missing bars are not);
* any bar is outside one trading session;
* it would need bars from two sources (a roll).

That last rule is the entire roll-jump defence. There is no adjustment factor
and no stitched series in the trigger path. The stitched series that the
research note mentions is only useful for display/volatility and is not needed
here because the sigma is estimated from per-source returns too.

During the roll window the monitor fetches **both** the front and next
contract. Both histories are stored (`source` distinguishes them) so the new
contract already has enough bars when it becomes active. A trigger may name
either contract during that window; `DetectedTrigger.source` says which, and
every return remains internally consistent.

Trigger evaluation does **not** skip the session open by default
(`skip_session_open_minutes=0`). The spec only forbids closed, stale and gap
windows; suppressing 09:00-09:05 silently lost a genuine 09:00-09:30 move. A
caller may pass an explicit non-zero skip when the opening print is known to be
noise. (Historical note: the default used to be five minutes.)

## 6. Threshold maths

For each instrument:

```
threshold = max(floor_pct, sigma_multiplier * sample_stdev(30-minute returns))
```

* `floor_pct` is `instruments.<slug>.floor_pct` (gold 0.6, silver 1.2,
  copper 1.0, crude 1.5).
* `sigma_multiplier` is `limits.trigger_sigma_multiplier` (3 by default).
* The standard deviation is the **sample** standard deviation (`n-1`) in
  percentage points.
* Returns are restricted to the trailing `limits.sigma_lookback_days` (20)
  distinct IST trading dates present in the stored ticks. Weekends and holidays
  do not count as trading days because they have no bars.
* The estimate requires **at least 30 samples over at least 2 trading days**.
  With less history the floor is used and the detail says
  `floor_cold_start` / "insufficient history". A single day can never produce
  a sigma, even if it has hundreds of bars.

Worked numbers:

```
Low volatility:
  sigma of 30-min returns       = 0.14%
  3 x sigma                     = 0.42%
  gold floor                    = 0.60%
  threshold                     = max(0.60, 0.42) = 0.60%   (floor wins)

Higher volatility:
  sigma                         = 0.21%
  3 x sigma                     = 0.63%
  gold floor                    = 0.60%
  threshold                     = 0.63%                     (sigma wins)

Cold start:
  12 samples over 1 trading day < 30 samples and < 2 days
  threshold                     = 0.60%                     (floor_cold_start)
```

With ~75 five-minute bars per session, 20 trading days give roughly 1,500
30-minute returns. A +1.56% 30-minute move clears both examples; +0.55% does
not clear the 0.60% floor.

The threshold is applied to the **absolute** return. A -1.56% move and a
+1.56% move are treated the same.

### Selection and suppression

`detect_triggers()` returns **at most one** trigger per instrument per run:
the largest absolute qualifying window, after all filters.

The run is suppressed when:

* the market is closed at `now`;
* the newest bar is older than `limits.stale_tick_minutes` (15);
* the window crosses a session break or a roll (already impossible in the
  series; checked again in detection);
* a price trigger for that instrument exists inside
  `instruments.<slug>.cooldown_minutes` (60). The cooldown query uses
  `triggers.created_at`; it never reads `emails.subject`.

## 7. Monitor API

```python
run_price_monitor(
    config,
    conn,
    *,
    now=None,                         # ISO string or aware datetime
    dry_run=False,
    logger=None,
    provider=None,                    # injected fake/CsvReplayProvider
    env=None,                         # defaults to os.environ
    overlap_minutes=60,
    initial_lookback_days=30,
    initial_lookback_start=None,      # replay only
    candidate_start_utc=None,         # replay only
    candidate_lookback_minutes=90,
    interval_minutes=5,
    include_usdinr=True,
    include_volume_for_roll=True,
) -> PriceMonitorResult
```

`PriceMonitorResult` fields:

```python
status: str                  # "ok" | "skipped" | "failed"
detail: str
ticks_written: int           # actual rows
triggers_created: int        # actual rows, status "pending"
instruments: tuple[str, ...] # open instruments attempted
errors: tuple[str, ...]
would_write_ticks: int       # dry-run projection
would_create_triggers: int   # dry-run projection
triggers: tuple[dict, ...]   # detected moves for logging/CLI
dry_run: bool
```

Operational sequence:

1. Return `skipped` if no enabled instrument is open; no provider is built and
   no network call is made.
2. Build `KiteProvider` from `KITE_API_KEY` + `KITE_ACCESS_TOKEN` if no
   provider was injected. Missing credentials return `failed` with a
   recoverable detail naming only the environment variables.
3. Resolve front/next contracts and refresh roll state (one dump + one optional
   `/quote` for volume).
4. Fetch bars since the last stored tick minus 60 minutes. On the first run,
   fetch 30 calendar days to seed the sigma estimate. Only bars whose 5-minute
   interval has completed by `now` are stored, so the in-progress bar at the
   cycle instant cannot create a partial-bar move.
5. Persist each bar close as a tick with `source="kite:<symbol>"`. The bar
   close is the canonical tick for the 30-minute rule; off-grid LTP prints are
   not written into `price_ticks`, because an intra-cycle timestamp would break
   the 5-minute grid. `KiteProvider.latest_ticks()` is still available for
   health checks and future callers.
6. Read stored ticks since the sigma window, merge them with the new bars and
   detect triggers.
7. Insert each detected trigger with `status="pending"` unless `dry_run`.

Idempotency is enforced by the `price_ticks` unique key and by the cooldown
query plus an exact-window duplicate check on `triggers`. Re-running the same
`now` writes no ticks and creates no trigger. A dry run writes no
`price_ticks` or `triggers`; the live provider may still refresh its local
instrument-dump cache and roll-state JSON, which are operational caches rather
than fact rows.

Provider/network failures never escape: they become `status="failed"` with the
error in `errors`, so the cycle and heartbeat can report the outage. USD/INR
failure is not even a failure; it is context only.

## 8. Config keys used

| Key | Use |
|---|---|
| `instruments.<slug>.name` | database instrument and trigger instrument |
| `instruments.<slug>.kite_symbol` | placeholder mapped to the exact Kite `name` |
| `instruments.<slug>.enabled` | skipped when false |
| `instruments.<slug>.floor_pct` | threshold floor |
| `instruments.<slug>.cooldown_minutes` | per-instrument cooldown |
| `instruments.<slug>.session.start/end/timezone` | session filtering |
| `limits.stale_tick_minutes` | stale suppression |
| `limits.trigger_sigma_multiplier` | sigma multiple |
| `limits.sigma_lookback_days` | trailing trading days for sigma |
| `paths.db` | `--calibrate` default database |
| `paths.fixtures_dir` | documented fixture root; `--replay` defaults to the relative path `fixtures/prices` |

Environment variables: `KITE_API_KEY`, `KITE_ACCESS_TOKEN`; the login job also
uses `KITE_API_SECRET`, but quotes/history do not. Values are never printed or
written by this code.

There is no config key for the Kite underlying or for cache/state directories
yet. The defaults are documented above. For the integration phase, add
`instruments.<slug>.kite_underlying` to make the mapping explicit instead of
relying on the placeholder convention.

## 9. Commands

All commands run from the repository root
`/home/dnfy/Desktop/commodities-news`.

### Tests (offline; no network)

```bash
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s tests -p 'test_prices_*.py' -v
```

### Replay the synthetic fixtures end to end

```bash
rm -f /tmp/pricecheck.db
python3 -m commodities.prices \
  --replay fixtures/prices \
  --write /tmp/pricecheck.db
```

Expected: `status: "ok"`, 2,000 ticks (four fixtures × 500 bars), and one gold
trigger around **+1.56%** with `threshold_used: 0.6`. Re-running against the
same database writes 0 ticks and creates 0 triggers.

Pin the clock mid-fixture:

```bash
python3 -m commodities.prices \
  --replay fixtures/prices \
  --now 2026-11-10T01:35:00Z \
  --write /tmp/pricecheck-pinned.db
```

The replay uses a **synthetic full-day UTC session** because the foundation
fixtures are not laid out on MCX's 09:00-23:30 IST clock. The real config file
is unchanged; only the in-memory config for the replay run is altered.

### Check the public instrument dump (no API key)

```bash
python3 -m commodities.prices --check-kite
python3 -m commodities.prices --check-kite --offline   # cache only, no network
```

This prints the nearest and active front/next contracts for all four
instruments, their expiries, tokens and roll dates. The default forces a
conditional network request (a 304 reuses the cache); `--offline` uses the
cached dump and fails if it does not exist. If the host blocks Kite, the
default exits 1 with the classified error.

### Calibrate thresholds from stored ticks

```bash
python3 -m commodities.prices --calibrate --days 20 --db var/commodities.db
```

Prints, per instrument: bars, samples, trading days, mean/stdev/min/max,
p50/p90/p95 of absolute returns, floor, sigma threshold, how the threshold was
chosen, and the count of stored windows that would have triggered. It uses the
configured MCX session, so out-of-hours bars (including the synthetic replay
fixture's known move) are excluded.

### Inspect the database without the `sqlite3` CLI

```bash
python3 - <<'PY'
import sqlite3
conn = sqlite3.connect('/tmp/pricecheck.db')
print(conn.execute('select count(*) from price_ticks').fetchone())
print(conn.execute('select instrument, return_pct, threshold_used, status from triggers').fetchall())
PY
```

### Live operation

```bash
# The daily login job writes KITE_ACCESS_TOKEN; never commit it.
export KITE_API_KEY='...'
export KITE_ACCESS_TOKEN='...'
python3 -m commodities.prices --check-kite
```

There is no `run` subcommand in this file; the cycle integration calls
`run_price_monitor(config, conn, now=..., dry_run=...)` from
`jobs/cycle.py`.

## 10. Failure modes and deviations

### Operational failure modes

| Symptom | Classification | Behaviour |
|---|---|---|
| HTTP 401 on quote/history | `TokenExpired` | no retry; monitor returns `failed`; rerun the login job |
| HTTP 403 `TokenException` on quote/history | `TokenException` | when a token refresher is wired (auto-login secrets present), refresh once, retry once; a second 403 fails the monitor |
| HTTP 429 | `RateLimited` with `Retry-After` | retried after the header (cap 60 s); otherwise `failed` |
| HTTP 5xx | `KiteAPIError` | three retries with exponential backoff; then `failed` |
| DNS/TLS/timeout | `Unreachable` | three retries; dump may use a ≤48 h cache with a warning |
| `--check-kite` network blocked | `Unreachable` | default exits 1; `--offline` reads a cache if one exists |
| HTTP 4xx other than 429 | `KiteAPIError` | never retried |
| Dump has no `GOLD`/`SILVER`/`COPPER`/`CRUDEOIL` FUT | resolution error | that instrument is `failed`; the rest continue |
| Market closed | not an error | `skipped`, no network, no trigger |
| Newest bar older than 15 min | stale | no trigger; ticks already fetched are still stored |
| Kite returns no key in `quote/ltp` | `PriceProviderError` | quote is never indexed blindly; monitor `failed` |
| USD/INR dump/quote fails | non-fatal | `quote_usdinr()` returns `None` |
| Roll-state JSON corrupt | recovered | empty state; next run resolves from the dump |
| Holiday (weekday, no bars) | not modelled | stale suppression; heartbeat should alert |
| Replay fixture missing | `FileNotFoundError` | monitor `failed` with the instrument name |

### Deviations / ambiguities

1. **Bare `KiteProvider` constructor.** The foundation test constructs
   `KiteProvider(api_key=..., access_token=...)` and expects data methods to
   raise `NotImplementedError`. Credentials alone cannot resolve a contract
   without the instrument dump or config, so that legacy path still raises a
   clear wiring error. Real code uses `KiteProvider.from_config(config)` or
   passes `contracts={slug: Instrument}`. This keeps the old contract honest
   without guessing a symbol.
2. **Roll wording.** The research note says `next.expiry - today <= 3`; the
   deliverable says "at expiry-3 calendar days". This implementation uses the
   active/front contract's expiry minus three days. Using the second-nearest
   expiry would roll months too late. Reported as a spec ambiguity.
3. **Initial expiry window.** The task says "nearest non-expired expiry", but
   also "switch at expiry-3". On 2026-11-18 the nearest crude contract expires
   the next day. Initial resolution therefore starts on the next expiry and
   reports `reason: expiry_window`; the nearest contract is still shown in
   `--check-kite` as `nearest`.
4. **Early volume roll persistence.** Once a volume roll has moved the active
   contract forward, later polls hold it instead of rolling back to the still
   listed nearest expiry (`reason: hold_active`).
5. **Replay session.** The synthetic fixtures run on UTC timestamps outside
   real MCX hours. `--replay` uses a 24-hour synthetic UTC session so the
   documented +1.5% fixture move is exercised; live runs always use config.
6. **Trigger sigma across the roll window.** Both front and next contract
   returns feed the sigma estimate, but each return is inside one source. The
   two contracts track the same commodity; this avoids a sigma gap during the
   roll.
7. **USD/INR contract choice.** The front **monthly** CDS future is used; Kite
   also lists weeklies (`USDINR26D18FUT`). If no monthly exists, the nearest
   CDS future is used. Failure is always `None`.
8. **Staleness uses bar open time.** Stored ticks are bar closes stamped at
   the bar's opening time (the foundation `Bar.to_tick` convention). The stale
   check is therefore conservative by up to one bar.
9. **No separate LTP tick stream.** The trigger uses 5-minute bar closes stored
   as ticks. Kite LTP prints are not persisted in `price_ticks`: they carry
   off-grid timestamps, have no bar/tick discriminator in the current schema, and would
   corrupt the 5-minute spacing used by `rolling_return`. `KiteProvider`
   exposes `latest_ticks()` for callers that need a live quote.

### Config/schema needs for the integration phase

These are **not** edited by this work; they are recommendations.

1. Add `instruments.<slug>.kite_underlying` (`GOLD`, `SILVER`, `COPPER`,
   `CRUDEOIL`) so the `GOLD_FRONT` placeholder convention is not load-bearing.
2. Consider a `roll_events` table or a JSON column if rollovers must be
   auditable in SQLite. Today `var/state/front_month.json` is the only roll
   record.
3. `triggers` has no column for the threshold source (`sigma` / `floor` /
   `floor_cold_start`), sigma value, sample count or contract source. The
   monitor logs these in `PriceMonitorResult.triggers` and `detail`; storing
   them would need a schema change.
4. Add an index on `triggers(instrument, created_at)` (the cooldown query) and
   a uniqueness constraint on
   `(instrument, kind, window_start_utc, window_end_utc)` if idempotency should
   be enforced by SQLite rather than by the code's duplicate check.
5. `price_ticks` stores closes only. OHLC bars would need new columns or a
   separate table; the trigger rule uses closes only, so v1 does not need it.

## 11. Public helpers worth importing

```python
from commodities.prices.sessions import (
    is_market_open, same_session, session_bounds_utc, trading_date_ist,
    expected_bar_gap,
)
from commodities.prices.series import merge_bars, prepare_bars, continuous_series, rolling_return
from commodities.prices.triggers import (
    compute_threshold, threshold_from_values, detect_triggers, in_cooldown,
)
from commodities.prices.kite import (
    KiteClient, filter_contracts, decide_front_month, parse_instruments_csv,
    load_roll_state, save_roll_state,
)
from commodities.prices.monitor import run_price_monitor, PriceMonitorResult
```

`KiteClient.historical()` returns `KiteCandle` records (the documented candle
array with a UTC timestamp); `KiteProvider.bars()` converts them to the shared
`Bar` model. This keeps the client independent of the database-facing model.

Pure selection functions (`filter_contracts`, `decide_front_month`,
`parse_instruments_csv`, `parse_candles`, `parse_quote_payload`,
`compute_threshold`, `rolling_return`) take data and return data; they do not
read files or open sockets, which is why the tests need no network.
