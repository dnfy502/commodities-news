# Structured-data pollers

Build order step 7. One module per source, one shared HTTP client, one
scheduler, and fixtures for every parser. Nothing here calls an LLM.

The public API lives in `src/commodities/pollers/__init__.py`:

```python
from commodities.pollers import run_due_pollers, PollerResult

results = run_due_pollers(config, conn, now="2026-11-18T15:30:00Z")
```

Each source also exposes a parser and a runner:

| Source | Parser | Runner |
| --- | --- | --- |
| EIA | `parse_eia` | `run_eia` |
| CFTC COT | `parse_cftc` | `run_cftc` |
| FRED calendar | `parse_fred_release`, `parse_fred_bundle` | `run_fred_calendar` |
| LME | `parse_westmetall` | `run_lme` |
| CME/COMEX | none by design | `run_cme` |

`run_due_pollers` returns one `PollerResult` per configured poller, including
skipped ones, and never raises for a single source:

```python
PollerResult(
    name="eia_weekly_petroleum",
    status="ok",                 # ok | skipped | blocked | failed
    observations_written=3,
    events_written=0,
    detail="3 new observation(s) ...",
    error="",
    fetched_at=datetime(...),
)
```

## Commands

```bash
# Show all five sources, whether config enables them, their schedules and
# their real access status (including the CME/LME blocks). No network.
python3 -m commodities.pollers --list

# Offline parser/runner check. Uses the canonical fixture and, unless --db or
# $COMMODITIES_DB names a database, a throw-away SQLite file under /tmp.
python3 -m commodities.pollers --poll eia --fixture

# Same, into a named database.
python3 -m commodities.pollers --poll eia --fixture --db var/pollers.db

# Live. EIA and FRED require their key; CME reports the block; LME reports the
# official block and leaves the Westmetall fallback off unless opted in.
python3 -m commodities.pollers --poll eia --live
python3 -m commodities.pollers --poll fred --live
python3 -m commodities.pollers --poll cftc --live
python3 -m commodities.pollers --poll lme --live
python3 -m commodities.pollers --poll cme --live

# Scheduler check. Reads config.pollers, runs only enabled pollers whose
# window contains --now. --dry-run fetches/parses but writes nothing.
python3 -m commodities.pollers --due --now 2026-11-18T15:30:00Z
python3 -m commodities.pollers --due --now 2026-11-18T15:30:00Z --dry-run
# Source-scoped scheduling: the EIA unit runs every 2 minutes, the CFTC unit
# every 10. --only still honours the source's own release window.
python3 -m commodities.pollers --due --only eia --live
python3 -m commodities.pollers --due --only cftc --live

# Poller test suite only (no network, no keys).
python3 -m unittest discover -s tests -p 'test_pollers_*.py' -v
```

Exit codes:

* `0` — ran; `ok` or `blocked` (a block is a truthful result, not a crash).
* `1` — a poller failed, or a fixture result was skipped for a non-key reason.
* `2` — usage error, bad `--now`, unknown poller, or a required API key is
  missing. The message names the variable; it never prints a value.

## Shared behaviour

**Network.** Standard-library `urllib` only. A browser-like User-Agent, a
25-second timeout, `Accept-Encoding: identity`, at most one request per second
per host, and retries only for network failures, HTTP 429 and 5xx. `Retry-After`
is honoured (seconds or HTTP-date). 4xx responses are not retried.

**Fixtures first.** Every parser takes bytes and returns model rows without I/O.
Tests never open a socket. Each parser has a malformed fixture that raises
`SchemaChanged`; a missing field, changed unit or non-numeric value is never
turned into zero or a partial write.

**Append-only and idempotent.** Raw rows are never updated. An observation is
deduped on `(series, as_of_utc, source, value)`; a changed value for the same
period is a revision and becomes a new row with a new `published_utc`. Events
are deduped on `(name, scheduled_utc)`. Running the same source twice at the
same instant inserts nothing the second time.

**Times.** `as_of_utc` is the data's own period or report date. `published_utc`
is the time we fetched it, because none of these sources gives a usable
per-row release timestamp. `first_seen_utc` is written by the database layer.
Everything is stored UTC and displayed in IST.

**Block classification.** For the two publishers that block automation, a
401/403/451 response (or a challenge page) becomes `status=blocked` with the
reason in `detail` and `error`; the heartbeat can therefore say "CME blocked"
instead of silently omitting warehouse stocks. For EIA/CFTC/FRED a 4xx is a
failed request, not a block. The poller never rotates user agents, spoofs
referrers, uses a proxy, or opens a browser to defeat a challenge.

**Dry run.** `--dry-run` still fetches and parses (unless a fixture is
supplied), writes no observations or events, and reports how many rows would
have been written.

---

## 1. EIA — weekly US crude stocks

| | |
| --- | --- |
| Endpoint | `GET https://api.eia.gov/v2/petroleum/stoc/wstk/data/` |
| Auth | `EIA_API_KEY` query parameter |
| Series | `WCESTUS1` — U.S. Ending Stocks excluding SPR of Crude Oil |
| Unit | `MBBL` (thousand barrels); any other unit fails the poller |
| Stored series | `weekly_us_crude_stocks` |
| `as_of_utc` | EIA `period` (week-ending Friday), midnight UTC |
| `published_utc` | our fetch time; EIA gives no release timestamp |
| Row limit | `length=4` recent weeks, descending, to catch a revision |
| Evidence | `docs/research/data-sources.md` §2 and §9 |

Request shape:

```text
?api_key=$EIA_API_KEY
&frequency=weekly
&data[0]=value
&facets[series][]=WCESTUS1
&length=4
&sort[0][column]=period
&sort[0][direction]=desc
```

A `warnings[]` entry containing `incomplete return` fails the poller: a
truncated response is not a data point. A documented `value: null` (a
holiday-shortened week) is skipped; if every row is null, the poller fails
rather than writing an empty week.

**Revisions.** EIA returns only the current value per period and has no
vintage field. We diff by value: same period with a different value inserts a
new row and leaves the old row intact, so the brief can say "revised from X to
Y". There is no consensus forecast here and none is invented.

**Schedule.** Wednesday 10:30 America/New_York, 90-minute window, intended
polling every 2 minutes. The window is owned by code because the 90-minute
coverage matters more than a free-text config string.

| Season | Source time | UTC | IST |
| --- | --- | --- | --- |
| EDT (Mar–Nov) | Wed 10:30–12:00 | 14:30–16:00 | 20:00–21:30 |
| EST (Nov–Mar) | Wed 10:30–12:00 | 15:30–17:00 | 21:00–22:30 |

**Holiday shift.** If the Wednesday is an observed US federal holiday, the
window moves to Thursday 12:00–14:00 America/New_York. This is a conservative
assumption based on the WPSR holiday note (a closure moved a release to
Thursday 12:00/14:00 ET); the EIA API has no machine-readable holiday flag. If
EIA publishes normally, the shifted poll simply finds no new data and writes
nothing. The federal-holiday calculation covers the eleven observed holidays,
including weekend observance. An announced closure that is not a federal
holiday (for example a shutdown) is not inferable from the API; run
`python3 -m commodities.pollers --poll eia --live` on the announced day.

**Enablement.** Recommended once `EIA_API_KEY` is set and the live check
returns 200. The current config has the poller disabled.

**Morning live check** (prints no secret):

```bash
curl -sg -o /dev/null -w 'eia %{http_code}\n' \
  "https://api.eia.gov/v2/petroleum/stoc/wstk/data/?api_key=$EIA_API_KEY&frequency=weekly&data[0]=value&facets[series][]=WCESTUS1&length=1&sort[0][column]=period&sort[0][direction]=desc"
# expect: eia 200   (403/400 => key missing or unregistered)

curl -sg "https://api.eia.gov/v2/petroleum/stoc/wstk/data/?api_key=$EIA_API_KEY&frequency=weekly&data[0]=value&facets[series][]=WCESTUS1&length=1&sort[0][column]=period&sort[0][direction]=desc" \
 | python3 -c "import json,sys;d=json.load(sys.stdin)['response']['data'][0];print(d['period'],d['value'],d['units'])"
# expect: 2026-11-06 414417 MBBL (period within ~8 days of today; older => stalled)
```

---

## 2. CFTC — Commitments of Traders, legacy futures-only

| | |
| --- | --- |
| Endpoint | `GET https://publicreporting.cftc.gov/resource/6dca-aqww.json` |
| Auth | none; no token |
| Query | `$where` on four contract codes, `$order` report date desc, `$limit=24` |
| Sources | `cftc` |
| Unit | `contracts` |
| `as_of_utc` | CFTC report date (Tuesday), midnight UTC |
| `published_utc` | our fetch time |
| Evidence | `docs/research/data-sources.md` §4 |

Contract codes are the key; names drift. In 2026 the WTI row is
`WTI-PHYSICAL - NEW YORK MERCANTILE EXCHANGE`, not the older
`CRUDE OIL, LIGHT SWEET`.

| Instrument | Code | Stored series |
| --- | --- | --- |
| Gold | `088691` | `cot_gold_net`, `cot_gold_open_interest` |
| Silver | `084691` | `cot_silver_net`, `cot_silver_open_interest` |
| Copper | `085692` | `cot_copper_net`, `cot_copper_open_interest` |
| Crude (WTI) | `067651` | `cot_crude_net`, `cot_crude_open_interest` |

Net is `noncomm_positions_long_all - noncomm_positions_short_all`; spreading is
excluded because CFTC counts it on neither side. Near-miss codes (`MICRO GOLD`,
`WTI FINANCIAL CRUDE OIL` `06765A`, ICE WTI `067411`) are ignored.

The latest report date must contain exactly one row for all four codes. A
missing code or a null/non-numeric position fails the poller; it is never
written as zero. The Socrata misspelling `noncomm_postions_spread_all` is not
needed for net/OI, so it is deliberately not parsed.

**Schedule.** Friday 15:30 America/New_York, 90-minute window, intended
polling every 10 minutes.

| Season | Source time | UTC | IST |
| --- | --- | --- | --- |
| EDT (Mar–Nov) | Fri 15:30–17:00 | 19:30–21:00 | Sat 01:00–02:30 |
| EST (Nov–Mar) | Fri 15:30–17:00 | 20:30–22:00 | Sat 02:00–03:30 |

CFTC says historical rows are not updated once published, so a correction
normally arrives as a new week. The append-only writer handles either case.

**Enablement.** Recommended: no key is needed. The current config has it
disabled.

**Morning live check:**

```bash
curl -s -o /dev/null -w 'cot %{http_code} %{size_download}\n' https://www.cftc.gov/dea/newcot/deafut.txt
# expect: cot 200 ~432000

curl -s https://www.cftc.gov/dea/newcot/deafut.txt | python3 -c "
import csv,sys
rows=list(csv.reader(sys.stdin))
print('rows',len(rows))
print('gold', [r[2] for r in rows if r[3]=='088691'][:1])"
# expect: rows ~378, gold ['2026-11-10'] (latest Tuesday)
```

`--poll cftc --live` uses the Socrata JSON route directly; the CSV is only a
cross-check.

---

## 3. FRED — release calendar, dates only

| | |
| --- | --- |
| Endpoint | `GET https://api.stlouisfed.org/fred/release/dates` |
| Auth | `FRED_API_KEY` |
| Required flag | `include_release_dates_with_no_data=true` |
| Output | `events` rows only; never `observations` |
| `kind` | `fred_release` |
| Horizon | 60 days from the ET date of the run |
| Evidence | `docs/research/data-sources.md` §3 |

Five release ids:

| Event | `release_id` | Assumed time (ET) | Instruments |
| --- | --- | --- | --- |
| CPI | 10 | 08:30 | gold, silver, copper |
| PPI | 46 | 08:30 | gold, silver, copper |
| Payrolls (Employment Situation) | 50 | 08:30 | gold, silver, copper |
| GDP | 53 | 08:30 | copper, crude |
| FOMC Press Release | 101 | 14:00 | gold, silver |

FRED returns a date, not a time of day. The times above are a scheduling
assumption based on the normal release slots, not a FRED fact; they are
computed in America/New_York so DST is handled. FRED's own caveat is that its
release dates "do not necessarily represent when data will be available on
FRED".

**What is stored.** One event per `(name, scheduled_utc)` with the release
title, the assumed scheduled time, `kind='fred_release'` and the instruments
list. No series values, no FRED observations, no cached FRED content. If all
five calendars return no dates in the horizon, the poller fails loudly: with
the flag set, an all-empty calendar means the flag or the release ids changed,
not a quiet month.

**Terms.** FRED permits personal, non-commercial use and forbids incorporating
FRED content into a database/archive/cache. The narrow reading — dates only,
no values — is the one this build uses. The mailer phase must reproduce the
required notice verbatim in the email footer:

> This product uses the FRED® API but is not endorsed or certified by the
> Federal Reserve Bank of St. Louis.

Do not use FRED content to train ML/LLMs. Passing a release date into a prompt
is not training.

**Schedule.** Daily 06:00 Asia/Kolkata (the config value; the research
recommendation is 06:30). The `allow_config_schedule` flag means a parseable
config time is honoured. Five requests, one per release, at ≤1 req/s.

**Enablement.** Recommended once `FRED_API_KEY` is set. The current config has
it disabled.

**Morning live check:**

```bash
curl -s -o /dev/null -w 'fred %{http_code}\n' \
  "https://api.stlouisfed.org/fred/release/dates?release_id=50&api_key=$FRED_API_KEY&file_type=json&include_release_dates_with_no_data=true&sort_order=asc&limit=5"
# expect: fred 200   (400 => key problem)

curl -s "https://api.stlouisfed.org/fred/release/dates?release_id=50&api_key=$FRED_API_KEY&file_type=json&include_release_dates_with_no_data=true&sort_order=asc&limit=2" \
 | python3 -c "import json,sys;[print(r['release_id'],r['date']) for r in json.load(sys.stdin)['release_dates']]"
# expect: 50 <a future date>; empty => the include_release_dates flag was dropped
```

---

## 4. LME — copper stocks, official blocked

**Official path.** `https://www.lme.com/en/market-data/warehouse-stocks` returns
HTTP 403 with a Cloudflare `Just a moment...` interstitial from this host. The
poller attempts it once per scheduled run and classifies the result as
`status=blocked` with detail `Cloudflare bot challenge (HTTP 403)`. It writes
no observations and does not attempt to defeat the challenge. If the official
path ever returns 200, the poller fails loudly: no verified official format or
API exists, so it will not guess.

**Westmetall fallback (disabled by default, probationary).**
`https://www.westmetall.com/en/markdaten.php` publishes an `LME Stocks` table
(metal, tonnes, change) one business day behind. robots.txt is permissive, but
automation/redistribution permission is unproven. The fallback is therefore
off unless `LME_WESTMETALL_FALLBACK=1` is set in the environment. Every row is
labelled `westmetall (mirror of LME, probationary)`.

| | |
| --- | --- |
| Parser | `parse_westmetall`, finds the table by header text |
| Stored series | `lme_copper_stocks_t`, `lme_aluminium_stocks_t` |
| Unit | `t` (tonnes) |
| `as_of_utc` | the date in the `LME Stocks <date>` heading, midnight UTC |
| `published_utc` | our fetch time |
| Evidence | `docs/research/data-sources.md` §6 |

The parser normalises thousands separators and the Unicode minus (`−1,625`).
A missing table header, a missing copper row, or an unparseable number raises;
it never writes zero. A page that shows the same date as yesterday is
idempotent: the observation already exists, so nothing new is written.

**Schedule.** Daily 09:15 Europe/London (publication is after 09:00 London).

| Season | Source time | UTC | IST |
| --- | --- | --- | --- |
| BST (Mar–Oct) | 09:15–10:15 | 08:15–09:15 | 13:45–14:45 |
| GMT (Oct–Mar) | 09:15–10:15 | 09:15–10:15 | 14:45–15:45 |

**Enablement.** Keep disabled in v1 unless Westmetall confirms automated daily
reads. If confirmed, enable the poller with the fallback env var and keep the
"probationary" source label; cross-check against official LME numbers monthly.
The current config has the poller disabled.

**Morning live checks:**

```bash
curl -s -o /dev/null -w 'lme %{http_code}\n' https://www.lme.com/en/Metals/Non-ferrous/LME-Copper
# expect: lme 403 (Cloudflare challenge). A 200 is not permission to automate.

curl -s https://www.westmetall.com/en/markdaten.php | grep -o 'LME Stocks' | head -1
# expect: LME Stocks ; absence => table moved, keep the poller disabled
```

---

## 5. CME/COMEX — warehouse stocks, hard-blocked

Canonical report files:

```text
https://www.cmegroup.com/delivery_reports/Gold_Stocks_Report.xlsx
https://www.cmegroup.com/delivery_reports/Silver_Stocks_Report.xlsx
https://www.cmegroup.com/delivery_reports/Copper_Stocks_Report.xlsx
```

Every one returned HTTP 403 from the research host, with an explicit
anti-scraping notice naming scripts, spiders, robots and other tools and
pointing to a licensed channel. The poller:

* attempts one URL politely once per scheduled run;
* returns `status=blocked` with the reason and an evidence excerpt;
* writes no observations and has no XLSX parser by design;
* refuses even a 200, because the site terms still prohibit automated access.

**Enablement.** Ship disabled. It stays disabled until CME grants a licensed
feed (DataMine/DataSphere) or the subscriber email channel is used. No user
agent rotation, proxy, referrer spoofing or browser automation.

**Heartbeat.** Do not silently omit COMEX. `--list` always shows the blocked
status, and `python3 -m commodities.pollers --poll cme --live` records it on
demand. Wire the `poller_infos()` status or a direct `run_cme` result into the
phase-8 heartbeat.

**Morning live check (expected to fail — this is the check):**

```bash
curl -s -o /dev/null -w 'cme %{http_code}\n' https://www.cmegroup.com/delivery_reports/Gold_Stocks_Report.xlsx
# expect: cme 403. Any 200 means this host is not blocklisted, but the terms
# still forbid scripts; the poller will still refuse to parse.
```

---

## Scheduler semantics

`run_due_pollers(config, conn, now=..., dry_run=..., http=...)`:

1. Reads `config.pollers` in file order.
2. A `source` not in the registry becomes a failed result, not an exception.
3. `enabled: false` becomes `skipped` with the reason and the source's real
   status (so a disabled CME still says "blocked").
4. An enabled poller is due only inside its window. Outside the window it is
   `skipped` with the next window in source time and IST.
5. A missing key becomes `skipped` without any network call.
6. A source-level exception is caught and becomes `failed`; the loop continues.

**Config schedule text.** `config.pollers[].schedule` is free text. The parser
understands `daily HH:MM ZONE`, `Weekday HH:MM ZONE`, and an optional
`, every N minutes for M minutes`. For FRED, LME and CME a parseable config
schedule is honoured. For the two release-window sources, EIA and CFTC, the
code-owned window wins, because the config currently says 10:35 ET/45 minutes
(EIA) and 16:00 ET (COT), both narrower or later than the published release
window. `--list` prints the mismatch and recommends the config edit; this build
does **not** apply it (config.yaml is owned by another task).

## Recommended config changes (not applied)

| Poller | Current config | Recommendation |
| --- | --- | --- |
| `eia_weekly_petroleum` | `Wednesday 10:35 America/New_York, every 2 minutes for 45 minutes`; series includes gasoline and distillate | `Wednesday 10:30 America/New_York, every 2 minutes for 90 minutes`; series `[weekly_us_crude_stocks]` (only WCESTUS1 is implemented); enable after a live 200 |
| `cftc_cot` | `Friday 16:00 America/New_York`; series lists net only | `Friday 15:30 America/New_York, every 10 minutes for 90 minutes`; optionally add the four `cot_*_open_interest` series; enable (no key) |
| `fred_release_calendar` | `daily 06:00 Asia/Kolkata` | Keep, or move to 06:30 IST; add the FRED notice to the email footer; enable after a live 200 |
| `lme_stocks` | `daily 09:15 Europe/London` | Keep disabled until Westmetall permission is confirmed. If added, the config schema needs `fallback: westmetall` and `fallback_enabled: false`; today the fallback is the `LME_WESTMETALL_FALLBACK` env flag |
| `comex_registered_stocks` | `daily 18:30 America/New_York` | Keep `enabled: false` permanently until a licensed channel exists |

A structured schedule field (weekday, time, timezone, window minutes, interval)
would be better than free text. That is a config-schema change for the config
owner, not part of this work.

## Morning live checks — summary

Run these before the 08:30 IST brief. None prints a secret; all either
discard the body or project one field.

```bash
# EIA: expect 200
curl -sg -o /dev/null -w 'eia %{http_code}\n' \
  "https://api.eia.gov/v2/petroleum/stoc/wstk/data/?api_key=$EIA_API_KEY&frequency=weekly&data[0]=value&facets[series][]=WCESTUS1&length=1&sort[0][column]=period&sort[0][direction]=desc"

# FRED: expect 200
curl -s -o /dev/null -w 'fred %{http_code}\n' \
  "https://api.stlouisfed.org/fred/release/dates?release_id=50&api_key=$FRED_API_KEY&file_type=json&include_release_dates_with_no_data=true&sort_order=asc&limit=5"

# CFTC: expect 200 ~432000
curl -s -o /dev/null -w 'cot %{http_code} %{size_download}\n' https://www.cftc.gov/dea/newcot/deafut.txt

# CME: expect 403
curl -s -o /dev/null -w 'cme %{http_code}\n' https://www.cmegroup.com/delivery_reports/Gold_Stocks_Report.xlsx

# LME official: expect 403; Westmetall: expect the words LME Stocks
curl -s -o /dev/null -w 'lme %{http_code}\n' https://www.lme.com/en/Metals/Non-ferrous/LME-Copper
curl -s https://www.westmetall.com/en/markdaten.php | grep -o 'LME Stocks' | head -1

# Local sanity: all five listed, no network
python3 -m commodities.pollers --list

# Fixture sanity: parser and database path work
python3 -m commodities.pollers --poll eia --fixture
```

## Operational notes and UNVERIFIED items

* **EIA revisions** are invisible without diffing; there is no vintage API.
  The poller stores a new row when the value changes.
* **EIA numeric rate limit** is not published; the 2-minute window and the
  client's 1 req/s cap keep the poller far below any plausible limit.
* **CFTC release time** is 15:30 ET per the CFTC release-schedule page, but
  holidays can delay 1–2 days. The 90-minute window covers a normal release;
  a holiday-delayed release waits for the next Friday window or a manual
  `--poll cftc --live` (a daily guard poll is a possible follow-up).
* **FRED release-id stability** is not guaranteed. Ids 10/46/50/53/101 were
  verified on 2026-11-18; re-resolve them yearly via `/fred/releases`.
* **FRED release times** are assumed, not returned by the API.
* **Westmetall automation permission** is unresolved. The fallback is
  probationary and off by default.
* **CME report format, publication time and sheet names** are unknown because
  not a byte was returned. No parser is shipped; a 200 would still be refused.
* **LME official publication time and format** are unverified because
  Cloudflare blocked the documentation pages.
* **Host dependence.** Reachability is this host's network. Re-run the live
  checks on the run host; do not call a source dead because DNS failed locally.
* **No tests use the network, and no test reads a key value.** The fixtures are
  sufficient, and a missing key is tested as a skip.
