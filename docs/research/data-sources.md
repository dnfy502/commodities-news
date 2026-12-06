# Data sources — verified endpoint reference

Research note for the structured-data pollers (spec build-order step 7, project "Phase 5").
Compiled 2026-11-18 IST from unauthenticated requests plus official documentation.
No account credentials were used. EIA requests used the public `DEMO_KEY`; Kite requests were
unauthenticated except for the public instrument dump.

**Read this first:** the host used for this research resolves every host in scope, so
`UNREACHABLE` does not appear below. Two sources are hard-blocked by the publisher
(CME, LME) and one is reachable but legally constrained (FRED). Those are the three
that can change the build plan.

## Evidence tags

| Tag | Meaning |
| --- | --- |
| `[VERIFIED]` | I fetched it from this host on 2026-11-18 and the status/shape is recorded in the evidence log (§9) |
| `[DOC]` | Stated in the publisher's own documentation, quoted or paraphrased |
| `[UNVERIFIED]` | Not confirmed. Either the publisher blocks automated access, or no authoritative statement exists. Treat as a guess until tested with a real key/session |

---

## 1. Zerodha Kite Connect v3

Docs: <https://kite.trade/docs/connect/v3/> · Instruments: <https://kite.trade/docs/connect/v3/market-quotes/>
Historical: <https://kite.trade/docs/connect/v3/historical/> · User/session: <https://kite.trade/docs/connect/v3/user/>
Terms: <https://kite.trade/terms/>

### 1.1 Instrument dump

| | |
| --- | --- |
| Endpoints | `GET https://api.kite.trade/instruments` (all exchanges)<br>`GET https://api.kite.trade/instruments/MCX` (MCX only, 1.5 MB) |
| Auth | Docs show an `Authorization` header, but **the endpoint answers 200 without one** `[VERIFIED]`. Env: none needed for the dump. Quotes/history need `KITE_API_KEY` + `KITE_ACCESS_TOKEN`. |
| Headers | `X-Kite-Version: 3` |
| Params | none |
| Format | CSV, 13 columns, 10.4 MB raw / 1.75 MB gzipped. Supports `If-None-Match` → **304** `[VERIFIED]` |
| Freshness | Regenerated once a day `[DOC]`. `Last-Modified` on 2026-11-18 was 08:06 UTC (13:36 IST) `[VERIFIED]`, so the "08:30 AM" advice in the docs is a recommendation, not the generation time. |
| Rate limit | Falls under "all other endpoints" → 10 req/s `[DOC]` |

Header and one real MCX row `[VERIFIED]`:

```csv
instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange
126774535,321285,GOLD26DECFUT,"GOLD",0,2026-12-04,0,1,1,FUT,MCX-FUT,MCX
```

Column meaning `[DOC]`: `instrument_token` (numeric id used by historical/websocket), `exchange_token`,
`tradingsymbol`, `name` (underlying, e.g. `GOLD`), `last_price` (not realtime), `expiry` (`YYYY-MM-DD`,
empty for non-derivatives), `strike`, `tick_size`, `lot_size`, `instrument_type` (`EQ|FUT|CE|PE`),
`segment` (`MCX-FUT`, `MCX-OPT`, `CDS-FUT`, …), `exchange`.

**How to identify the four instruments.** Filter `exchange == "MCX" AND instrument_type == "FUT"`,
then match on `name`, never on a symbol prefix, because four different gold contracts exist:

| Underlying `name` | Front contract on 2026-11-18 `[VERIFIED]` | token | expiry | tick |
| --- | --- | --- | --- | --- |
| `GOLD` | `GOLD26DECFUT` | 126774535 | 2026-12-04 | 1 |
| `SILVER` | `SILVER26DECFUT` | 126774791 | 2026-12-04 | 1 |
| `COPPER` | `COPPER26NOVFUT` | 148130311 | 2026-11-30 | 0.05 |
| `CRUDEOIL` | `CRUDEOIL26NOVFUT` | 146796039 | 2026-11-19 | 1 |

Do **not** match `startswith("GOLD")`: that also selects `GOLDM`, `GOLDGUINEA`, `GOLDPETAL`.
Same for `SILVER` vs `SILVERM`/`SILVERMIC`, and `CRUDEOIL` vs `CRUDEOILM`. Use exact `name`.
`tradingsymbol` format is `<NAME><YY><MON><FUT>` (e.g. `GOLD26DECFUT`); weekly/monthly currency
contracts use day codes (`USDINR26D18FUT`). Treat the symbol as opaque and drive everything from
`instrument_token` + `expiry`.

`lot_size` is `1` for all four MCX commodity futures in the dump `[VERIFIED]`. MCX's own contract
sizes (gold 1 kg, silver 30 kg, copper 2.5 t, crude 100 bbl) are `[UNVERIFIED]` — mcxindia.com
returns 403 `Access Denied` to this host, including `robots.txt`. So the dump gives **no usable
contract-size field**; store prices as quoted (₹ per 10 g for gold, ₹/kg for silver and copper,
₹/bbl for crude — also `[UNVERIFIED]`) and put the unit in config, not in code.

### 1.2 Quotes

| | |
| --- | --- |
| Endpoints | `GET /quote` (≤500 instruments), `GET /quote/ohlc` (≤1000), `GET /quote/ltp` (≤1000) |
| Auth | `Authorization: token $KITE_API_KEY:$KITE_ACCESS_TOKEN`, `X-Kite-Version: 3` |
| Params | `i=EXCHANGE:TRADINGSYMBOL`, repeated: `?i=MCX:GOLD26DECFUT&i=MCX:SILVER26DECFUT&i=MCX:COPPER26NOVFUT&i=MCX:CRUDEOIL26NOVFUT`. URL-encode a space as `+` if a symbol has one. |
| Rate limit | **1 request/second** for `Quote` `[DOC]` — this covers `/quote`, `/quote/ohlc`, `/quote/ltp` |
| Failure detail | A missing/expired instrument key is simply **absent** from `data`; the call still returns `status: success` `[DOC]`. Never index blindly. |

Documented shape `[DOC]`, values illustrative:

```json
{"status":"success","data":{
  "MCX:GOLD26DECFUT":{
    "instrument_token":126774535,"timestamp":"2026-11-18 14:05:12",
    "last_trade_time":"2026-11-18 14:05:10","last_price":128450.0,
    "volume":18234,"oi":14872,"oi_day_high":15110,"oi_day_low":14620,
    "net_change":-890.0,
    "ohlc":{"open":129300.0,"high":129480.0,"low":128220.0,"close":129340.0},
    "depth":{"buy":[...],"sell":[...]}}}}
```

Use `/quote/ltp` for the 30-minute trigger ticks (small payload, 1000 keys), and `/quote` only when
you need `volume`/`oi` for the rollover rule. `timestamp` is the **exchange** time, no offset in the
string — treat it as IST.

### 1.3 Historical 5-minute candles

| | |
| --- | --- |
| Endpoint | `GET https://api.kite.trade/instruments/historical/:instrument_token/:interval` |
| Intervals | `minute, 3minute, 5minute, 10minute, 15minute, 30minute, 60minute, day` `[DOC]` |
| Params | `from`, `to` as `YYYY-MM-DD HH:MM:SS` (URL-encoded space), `continuous=0|1`, `oi=0|1` |
| Auth | same token header |
| Rate limit | **3 requests/second** `[DOC]` |
| Lookback | Day interval errors beyond "about 1900 days" per request `[DOC]` (sandbox page). **Max range for `5minute` is not documented anywhere in the v3 docs — `[UNVERIFIED]`.** Assume a 30–60 day per-request cap until measured; 30-day chunks are safe and cost 6 requests for a 6-month backfill per contract. |

Example:

```
GET https://api.kite.trade/instruments/historical/126774535/5minute
    ?from=2026-11-17+09:00:00&to=2026-11-18+15:30:00&oi=1
```

Response `[DOC]` — note the `+0530` offset in the timestamp, and that `oi` adds a 7th element:

```json
{"status":"success","data":{"candles":[
  ["2026-11-18T14:05:00+0530", 128400.0, 128520.0, 128380.0, 128450.0, 212, 14872]
]}}
```

Without `oi=1` each candle is `[ts, open, high, low, close, volume]` `[DOC]`.

**Retention / expired tokens:** the instrument master only returns live contracts, and expired
contract tokens are unrecoverable unless you cached them `[DOC]`. Consequence: **start saving the
daily dump now**, from day one, or historical backfill will have holes at every rollover.

### 1.4 Continuous contracts and rollover

Kite does **not** publish continuous contracts in the sense needed here:

- `continuous=1` works for NFO and MCX futures, but the docs say it returns **day** candles for the
  expired contracts behind a live token `[DOC]`. Whether it silently ignores `continuous=1` for
  `5minute`, and whether the day series is back-adjusted or raw-spliced, is `[UNVERIFIED]`.
- Therefore the 5-minute front-month series is **ours to build**. This is the single highest-risk
  price-code item in the project.

Recommended rule (deterministic, testable):

1. Rebuild the candidate list from the daily dump: `name` in the four config names, `instrument_type=FUT`,
   `expiry >= today`, sort by `expiry`.
2. Front = nearest expiry. Next = second nearest.
3. **Roll when EITHER** `next.expiry - today <= 3 calendar days`, **OR** `next.volume > front.volume`
   for two consecutive cycles (quote `volume`, 30-minute polling). Cap the OI/volume rule so it cannot
   fire more than 7 days before expiry.
4. Record the switch as a row (`roll_events`: instrument, from_token, to_token, at_utc, reason).
5. **Compute returns per token, never across tokens.** Keep 5-minute bars keyed by
   `(instrument_token, bar_start_utc)`. A 30-minute return is `close(t) / close(t-30m)` on the **same**
   token. If the active contract has fewer than 6 bars of history, skip the trigger for that window.
   This removes roll jumps by construction, with no adjustment factor to get wrong.
6. The stitched series exists only for display and for the 20-day volatility estimate. For that series,
   splice with a multiplicative adjustment at the roll bar, and label the seam in the brief.

Guard rails: MCX front months are not always the nearest by expiry for gold and silver (the exchange
keeps only a few active months), so step 1's "nearest non-expired" is the rule — don't hardcode a
month. Trigger evaluation must also skip the first 5 minutes of a session (`09:00–09:05` IST) and any
window containing a session break, per the spec's gap rule.

### 1.5 USD/INR for the context pack

Kite's CDS segment carries NSE currency derivatives `[VERIFIED]` — e.g. `USDINR26NOVFUT` (token
405507, expiry 2026-11-26), `USDINR26DECFUT` (321283, 2026-12-29), plus weekly `USDINR26D18FUT`
(446467). Quote with `i=CDS:USDINR26DECFUT`, 5-minute history from the same token. There is no FX
**spot** on Kite; the futures price is the series. The front USDINR future rolls monthly on the last
business day before the last business day of the month — same per-token return rule applies.

Practical use: compute `gold_return_inr - usdinr_return` and put that derived number in the pack as
"move not explained by the rupee". Do not include a dollar gold price; we don't have one.

### 1.6 Daily login flow and the 06:00 IST expiry

`[DOC]`, quoted from the user page: the access token "will expire at 6 AM on the next day (regulatory
requirement)" unless invalidated. `refresh_token` exists in the token-exchange response but is "only
available to certain approved platforms" — **assume it is not available to this project**.

Flow:

1. Open `https://kite.zerodha.com/connect/login?v=3&api_key=$KITE_API_KEY` in a browser.
2. After login/2FA, Zerodha redirects to the registered redirect URL with `?request_token=...&action=login&status=success`.
3. `POST https://api.kite.trade/session/token` with form fields `api_key`, `request_token`,
   `checksum = SHA256(api_key + request_token + api_secret)`.
4. Response `data.access_token` is valid until 06:00 IST tomorrow.

Headless options, in order of preference:

- **A. Interactive once a day, no stored password (recommended for a 2-recipient tool).**
  `jobs/kite_login.py` binds `127.0.0.1:8765`, prints the login URL, receives the redirect, exchanges
  the token, and writes only `KITE_ACCESS_TOKEN` to a `0600` env file that systemd reads
  (`EnvironmentFile=`). The password never touches the host. Costs one browser click per day; run it
  at 08:40 IST, before MCX opens at 09:00.
- **B. Fully automated with credentials in a secret store.** Store the Zerodha password and TOTP seed
  in `systemd-creds`/`pass`/`gpg`, never in the repo or an env var in `git`. A script performs the two
  login POSTs. Fragile: breaks on captcha, device approval, or a 2FA policy change; every break is a
  silent price outage unless the heartbeat catches it.
- **C. Playwright/headless browser.** Same secret requirement as B, more moving parts. Only if B fails.

Whichever is chosen: assert the token with `GET /user/profile` at the start of every cycle. HTTP 403
means "Session expired. Must relogin" `[DOC]` — write that to `run_log` with `ok=0` and let the
heartbeat say "prices stopped", rather than retrying forever with a dead token.

`[UNVERIFIED]` whether a request_token can be reused after a failed exchange (docs say lifetime is
"only a few minutes"), and whether Zerodha enforces a per-day login cap on the API console.

### 1.7 Terms and redistribution

From <https://kite.trade/terms/> `[VERIFIED]`, verbatim:

- "live market data obtained via Kite Connect cannot be displayed to the public at large, and you
  cannot attempt to reverse engineer, derive the composition or underlying information, structure or
  ideas of the market data."
- "Any such redistribution or attempt, if found, may result in the immediate termination of your
  access to Kite Connect."
- Prohibited: "Scrape, build databases, or otherwise create permanent copies of such content, or keep
  cached copies with the intent of redistributing." and "Copy, translate, modify, create a derivative
  work of, sell, lease, lend, convey, distribute, publicly display, or sublicense to any third party."

Reading for this product: storing ticks and bars locally for your own analysis is the documented
purpose; emailing two named recipients a **derived summary** (move %, direction, a short "gold fell
1.4%" line) is consistent with the spec's "recipients get summaries, not redistributed price data".
What must not happen: a public archive, a forwardable price table, an API resale, or raw OHLC blocks
in the email. Add one line to the footer — "MCX prices via Zerodha Kite Connect; personal use" — and
keep the recipient list fixed in config. This is an owner decision, not a code decision; record it in
the risk register.

### 1.8 Failure modes

| Symptom | Cause | Handling |
| --- | --- | --- |
| 403 + `{"status":"error","message":"Invalid api_key or access_token"}` | token expired at 06:00 IST, or wrong key | stop the cycle, log, heartbeat "prices stopped", run login |
| key absent from `data` | contract expired / no trade | re-read the dump, verify expiry, roll |
| 429 | >1 req/s on quote or >3 req/s on history | exponential backoff; the 30-min cycle needs 1 quote call |
| `status: error` on historical with empty candles | range too wide, or non-trading day | chunk smaller; empty is legitimate on holidays |
| instrument dump 304 | unchanged since last ETag | reuse the cached dump |
| dump has no `GOLD` `FUT` | exchange holiday / contract gap | log, keep previous contract list, alert if >2 days |

### 1.9 Recommended polling (IST)

| Job | When | Call |
| --- | --- | --- |
| Instrument dump | daily 08:00, conditional GET | `/instruments/MCX` with `If-None-Match`; store the full CSV, not just the four rows |
| Prices | every 30 min, 09:05–23:35 | one `/quote/ltp` with 4 keys (+ USDINR); one `/quote` per cycle if the roll rule needs volume/OI |
| 5-min bars | every 30 min (pull the last 60 min) | 1 historical call per instrument, `5minute`, chunk ≤30 days |
| Token check | 08:15 and 08:40 | `/user/profile`, expect 200 |

Four instruments + USDINR = 5 keys, one quote call. That is 2% of the 1 req/s allowance.

---

## 2. EIA API v2 — weekly US crude stocks

Docs: <https://www.eia.gov/opendata/documentation.php> · Browser: <https://www.eia.gov/opendata/browser/petroleum/stoc/wstk>
Report page: <https://www.eia.gov/petroleum/supply/weekly/>

| | |
| --- | --- |
| Route | `GET https://api.eia.gov/v2/petroleum/stoc/wstk/data/` |
| Series | `WCESTUS1` = "U.S. Ending Stocks excluding SPR of Crude Oil (Thousand Barrels)" `[VERIFIED]` |
| Auth | Query param `api_key=$EIA_API_KEY` (free, emailed on registration). `DEMO_KEY` also works for tiny test calls `[VERIFIED]` — do not ship it. |
| Params | `frequency=weekly`, `data[0]=value`, `facets[series][]=WCESTUS1`, `start=YYYY-MM-DD`, `length=N`, `sort[0][column]=period`, `sort[0][direction]=desc`, `offset` |
| Units | `units: "MBBL"` = thousand barrels `[VERIFIED]` |
| Row cap | 5000 rows per JSON response; exceeding it returns a `warnings[]` "incomplete return" entry but HTTP 200 `[DOC]` — always constrain with `start`/`length` and check `warnings` |

Real response, 2026-11-18 `[VERIFIED]`:

```json
{"warnings":[{"warning":"incomplete return","description":"The API can only return 5000 rows in JSON format..."}],
 "response":{"total":"2302","frequency":"weekly","data":[
   {"period":"2026-11-06","series":"WCESTUS1",
    "series-description":"U.S. Ending Stocks excluding SPR of Crude Oil (Thousand Barrels)",
    "value":"414417","units":"MBBL",
    "duoarea":"NUS","area-name":"U.S.","product":"EPC0","process":"SAX"}]}}
```

Note `value` is a **string**, `period` is the week-ending Friday. Latest available was 2026-11-06 on
2026-11-18 (the 11-13 week was not yet in the API), and `total` was 2302 weeks back to 1982-08-20 —
this is a history-bearing route, not a single-week feed.

**Schedule** `[VERIFIED]`: the WPSR page says "Released at 10:30 a.m." Eastern, Wednesdays. It also
shows a second 1:00 p.m. slot (full tables). Holiday rule `[VERIFIED]`: a closure moved the release to
Thursday 12:00/14:00 ET. Convert: 10:30 ET = **20:00 IST** in EDT, **21:00 IST** in EST. On 2026-11-18
(EST) that is 21:00 IST.

**Revisions** `[UNVERIFIED]`: the route returns the current value per period, with no vintage or
`last_updated` field per row, so a revision is invisible unless you diff. EIA does revise weekly
estimates. Implementation: never update a stored row; insert a new `observations` row when `value`
differs for the same `period`, with `published_utc = now`. The brief then says "revised from X to Y".
There is no ALFRED-style API for EIA.

**Rate limits** `[DOC]`: no numeric limit published. "these programs must throttle the number of
requests they make per second and per hour. If you exceed these tolerances, your API key will be
automatically but temporarily suspended". Treat as `[UNVERIFIED]` numbers; stay at ≤1 req/s and
≤60/hour, which the 2-minute release window satisfies.

**robots.txt**: `www.eia.gov` allows `/` except `/reports/`, `/dailyrpt`, `/rss`, `/survey`, `/archive`.
`/petroleum/supply/weekly/` and `/opendata/` are allowed `[VERIFIED]`. `api.eia.gov/robots.txt`
returns **403 JSON** `[VERIFIED]`; a 4xx robots means "allow" under RFC 9309, and robots does not
govern API endpoints anyway.

**Terms**: US Government work, public domain, no redistribution restriction. Attribution "Source: EIA"
is still good practice.

**Failure modes**: 403/`API_KEY_MISSING` → config error, not retryable; `warnings: incomplete return`
→ narrow the query; `value: null` in a week → holiday-shortened week, skip; old `period` at the
expected release time → release late, keep polling inside the window and stop after 90 min.

**Recommended polling**: Wednesdays 20:55–21:45 IST every 2 minutes during EDT, 20:55–22:15 during EST
(spec says 2-minute polling after the release); plus a daily 06:00 IST guard poll that catches a
holiday-shifted Thursday release and fills gaps. Persist the raw JSON body per fetch.

---

## 3. FRED API — release calendar and release ids

Docs: <https://fred.stlouisfed.org/docs/api/fred/releases_dates.html> · <https://fred.stlouisfed.org/docs/api/fred/release_dates.html>
Keys: <https://fred.stlouisfed.org/docs/api/api_key.html> · Terms: <https://fred.stlouisfed.org/legal/>

| | |
| --- | --- |
| Endpoints | `GET https://api.stlouisfed.org/fred/release/dates` (one release)<br>`GET https://api.stlouisfed.org/fred/releases/dates` (all releases)<br>`GET https://api.stlouisfed.org/fred/series/observations` (actual values) |
| Auth | `api_key=$FRED_API_KEY`, 32 lowercase alnum `[DOC]` |
| Params (`release/dates`) | `release_id` (required), `file_type=json`, `realtime_start`, `realtime_end`, `limit` (≤1000), `offset`, `sort_order=asc|desc`, `include_release_dates_with_no_data=true` |
| Params (`releases/dates`) | same minus `release_id`, plus `order_by=release_date|release_id|release_name` |
| Rate limit | **Up to 120 requests/minute**, then HTTP 429 `[DOC]`; ignoring it can get a temporary block |
| Shape | `{"realtime_start":"2013-01-01","count":1129,"release_dates":[{"release_id":50,"release_name":"Employment Situation","date":"2026-12-04"}]}` `[DOC]` |

**Release ids** — all five confirmed against FRED's own release pages `[VERIFIED]`:

| Event | `release_id` | FRED release name |
| --- | --- | --- |
| CPI | **10** | Consumer Price Index |
| PPI | **46** | Producer Price Index |
| Payrolls | **50** | Employment Situation |
| GDP | **53** | Gross Domestic Product |
| FOMC | **101** | FOMC Press Release |

Release 101 is the Board of Governors release and its series are `DFEDTARU` / `DFEDTARL` (fed funds
target range upper/lower) `[VERIFIED]` — i.e. FRED gives you the **decision outcome as a number**, not
the statement text. The statement text is a Fed RSS item, which the project already has.

**Future dates require the flag.** Without `include_release_dates_with_no_data=true`, future dates are
excluded — the default is `false` and "excludes future release dates" `[DOC]`. This is the single most
common way to build a calendar that is always empty.

**Actual values are available**, but late: `series/observations?series_id=CPIAUCSL` etc. `[DOC]`.
FRED's own caveat: "release dates are published by data sources and do not necessarily represent when
data will be available on FRED" `[DOC]`. For a move explanation, a value that appears 10–60 minutes
after the release is too late for a 30-minute-cycle alert; use the calendar for *scheduling* and treat
the value as background for the next brief.

**Terms — this is the constraint that matters.** From <https://fred.stlouisfed.org/legal/> `[VERIFIED]`:

- Personal, non-commercial use; "other uses (e.g., commercial) are subject to additional restrictions".
- Required notice on any application: "This product uses the FRED® API but is not endorsed or
  certified by the Federal Reserve Bank of St. Louis."
- Prohibited: storing/caching/archiving FRED content, or "incorporating any FRED Content in any
  database, compilation, archive, cache, or other medium" — which is literally what the `observations`
  table does.
- Prohibited: using FRED in connection with training ML/LLMs. (Passing a number into a prompt is not
  training; do not treat FRED data as model-training input.)

Two defensible readings, for the owner to pick:

1. **Narrow**: use FRED only for release *dates*, cache nothing but the date + `release_id`, and drop
   the required notice into the email footer. Dates are facts, not the copyrighted series.
2. **Full**: also store values, accept the cache restriction as a documented internal-use risk, and
   display the notice. If the tool ever becomes commercial, switch to primary sources (BLS, BEA, Fed).

Recommended: option 1 in v1. The calendar is what the scheduler needs; the values are a bonus the
spec already says we can't get fast enough to matter.

**Failure modes**: missing `api_key` → 400 with `"Variable api_key is not set"` `[VERIFIED]`; bad key →
400 "not registered"; 429 → back off 20 s and cap at 1 req/2 s; empty `release_dates` → you forgot
`include_release_dates_with_no_data=true`; `fred.stlouisfed.org` HTML pages timed out on this host
(`curl --http1.1`, 25 s, 0 bytes) while `api.stlouisfed.org` answered immediately `[VERIFIED]` — so
never build the poller against the website, only the API host.

**Recommended polling**: daily 06:30 IST, one call per release id (5 calls), 60-day horizon. Store as
`events` rows keyed `(release_id, date)`, idempotent upsert by that key.

---

## 4. CFTC Commitments of Traders — legacy, futures only

Docs: <https://www.cftc.gov/MarketReports/CommitmentsofTraders/index.htm> · Schedule: <https://www.cftc.gov/MarketReports/CommitmentsofTraders/ReleaseSchedule/index.htm>
Historical: <https://www.cftc.gov/MarketReports/CommitmentsofTraders/HistoricalCompressed/index.htm>
PRE/API: <https://publicreporting.cftc.gov/>

Three routes, all free, all `[VERIFIED]` reachable from this host:

| Route | URL | Size | Use |
| --- | --- | --- | --- |
| Current week, fixed-width-ish CSV | `https://www.cftc.gov/dea/newcot/deafut.txt` | 432 KB | cheapest weekly poll |
| Annual archive (zip → `annual.txt`) | `https://www.cftc.gov/files/dea/history/deacot2026.zip` | 2.2 MB → 18.6 MB | backfill, 2026 = 16,312 rows, 442 markets |
| Socrata JSON API | `https://publicreporting.cftc.gov/resource/6dca-aqww.json` | paged | filtered queries, no token |

Socrata dataset `6dca-aqww` = "Legacy - Futures Only", **1986-01-15 → 2026-11-10, 292,287 rows**
`[VERIFIED]`. The CFTC FAQ says: "Currently, we are not providing tokens to use the Public Reporting
APIs… As long as you are not overusing the API, you should be able to use the API without a token."
`[DOC]`. Use it for filtered reads; use the zip for bulk backfill.

**Contract market names and codes** — do not key on names, they get renamed. In 2026 the WTI row is
`WTI-PHYSICAL - NEW YORK MERCANTILE EXCHANGE`, not the older "CRUDE OIL, LIGHT SWEET" `[VERIFIED]`.
Key on `cftc_contract_market_code` (Socrata) / `CFTC Contract Market Code` (CSV):

| Instrument | Name (2026-11-10) | Code | OI | NC long | NC short | NC spread |
| --- | --- | --- | --- | --- | --- | --- |
| Gold | `GOLD - COMMODITY EXCHANGE INC.` | `088691` | 404,725 | 226,234 | 36,127 | 61,730 |
| Silver | `SILVER - COMMODITY EXCHANGE INC.` | `084691` | 115,652 | 36,151 | 16,787 | 20,514 |
| Copper | `COPPER- #1 - COMMODITY EXCHANGE INC.` | `085692` | 314,115 | 83,735 | 54,831 | 82,855 |
| Crude (WTI) | `WTI-PHYSICAL - NEW YORK MERCANTILE EXCHANGE` | `067651` | 1,917,473 | 316,374 | 242,392 | 591,853 |

Beware near-misses with the same prefix: `MICRO GOLD`, `MICRO SILVER`, `MICRO COPPER`, `WTI FINANCIAL
CRUDE OIL` (06765A), `CRUDE OIL, LIGHT SWEET-WTI - ICE FUTURES EUROPE` (067411). Exact code match only.

**Field meanings** `[DOC]`: `Open Interest (All)` = total contracts outstanding; `Noncommercial
Positions-Long/Short (All)` = speculator longs/shorts, outright (spreads are separate);
`Noncommercial Positions-Spreading (All)` = offsetting calendar spreads, counted on neither side;
`Commercial Positions-Long/Short` = hedgers; `Nonreportable` = small traders; `Total Reportable` =
commercial + noncommercial. Identity: OI = NC long + NC spread + Comm long + NonRep long
(= the short side). Verified numerically on the gold row: 226,234 + 61,730 + 70,463 + 46,298 = 404,725.

CSV header uses spaced names (`"Market and Exchange Names"`, `"As of Date in Form YYYY-MM-DD"`,
`"Noncommercial Positions-Long (All)"`), Socrata uses snake_case (`market_and_exchange_names`,
`report_date_as_yyyy_mm_dd`, `noncomm_positions_long_all`), and yes, Socrata misspells it
`noncomm_postions_spread_all` `[VERIFIED]`. Two parsers, or normalize once.

**Schedule** `[DOC]`, quoted: "The Commitments of Traders reports are released at 3:30 p.m. Eastern
time… usually released on Friday… data from the previous Tuesday." Holidays can delay 1–2 days; the
page publishes a tentative annual table. 15:30 ET = **01:00 IST Saturday** (EDT) / **02:00 IST
Saturday** (EST). 2026-11-13 was a Friday release for data as of 2026-11-10.

**Corrections** `[DOC]`: "historical data is not updated once published" — so if a number changes, it
appears as a new week, not a revised row. One less revision case than EIA.

**robots.txt** `[VERIFIED]`: CFTC serves `User-agent: * / Allow: /`, then blocks AI-training crawlers
(GPTBot, ClaudeBot, CCBot, …) by name. `/dea/`, `/files/dea/`, `/MarketReports/` are **not** disallowed.
A normal application user agent is fine; do not pretend to be a blocked training crawler.

**Terms**: US Government work, public domain. Attribution "Source: CFTC" required by good practice.

**Failure modes**: the current-week file is replaced weekly, so a missed Friday poll loses nothing if
you also read the annual zip; contract renamed (2026 WTI case) → the code lookup still works, the
label drifts; holiday shift → poll schedule says "tentative"; `deacotYYYY.zip` 404 in January before
the new year's file exists → fall back to the previous year's zip plus `deafut.txt`.

**Recommended polling**: Friday 01:30–03:30 IST every 10 minutes (covers both DST offsets and a late
release), then a daily 09:00 IST check. Fetch `deafut.txt` (432 KB) weekly; fetch the annual zip once
per week after the release and store it; use Socrata only for ad-hoc filtered queries.

---

## 5. COMEX warehouse stocks (CME Group) — BLOCKED

Docs / report URLs (these are the canonical published files):

- <https://www.cmegroup.com/delivery_reports/Gold_Stocks_Report.xlsx>
- <https://www.cmegroup.com/delivery_reports/Silver_Stocks_Report.xlsx>
- <https://www.cmegroup.com/delivery_reports/Copper_Stocks_Report.xlsx>

**Result from this host `[VERIFIED]`: HTTP 403 on all three, and on `/robots.txt`, with this body:**

```json
{"message":"This IP address is blocked due to suspected web scraping activity associated with it on
this CMEgroup.com page. Use of scripts, software, spiders, robots, avatars, agents, tools or other
scraping mechanisms is strictly prohibited by CME Group's website Data Terms of Use. If you are
attempting to access data or content from the website via automated means or for commercial purposes,
CME has numerous other methods to deliver the content you require. Please contact CME Group's Global
Command Center (GCC) at gcc@cmegroup.com ..."}
```

This is an **IP-level block with an explicit anti-automation notice**, not a transient 403 and not a
DNS problem. It is also the same class of block the Phase 1 smoke test hit. Consequences:

- Format (XLSX), publication time, and per-report sheet layout are `[UNVERIFIED]` — I could not
  retrieve a single byte. The spec's "daily, one day behind" is the only description available.
- Do **not** rotate user agents, spoof referrers, or proxy around this. The notice names those methods
  and CME's Data Terms prohibit them; that is exactly the "bypass blocks" the project rules forbid.
- Treat the block as host-dependent: another host may not be on the blocklist, but the *terms* still
  prohibit scripts, so a working curl elsewhere is not permission.

**Allowed alternatives, in order:**

1. **Defer COMEX out of v1.** Ship the poller as `enabled: false` with a health row that reports
   "blocked by publisher (CME 403)". The brief then omits COMEX rows instead of silently showing
   stale numbers. This matches the spec's rule that each poller must pass a fetch test before joining
   the context pack.
2. **Ask for access.** `gcc@cmegroup.com` is the address CME itself gives for exactly this case; CME
   DataMine / DataSphere is the licensed path. This is a commercial decision, not a coding one.
3. **Use the subscriber channel.** CME's Daily Bulletin / delivery reports are available by email
   subscription. Reading them from the project mailbox is an authorized delivery channel, but it needs
   Gmail read scope, which v1 does not have. Only after the mailer phase.
4. Free aggregators: none verified. I did not find a free mirror of COMEX *warehouse* stocks with an
   explicit automation permission. Do not assume one exists; any candidate must pass both a robots
   check and a terms read before use.

**Failure modes if it is ever enabled**: 403 (blocked, permanent until IP changes), HTML error page
saved as `.xlsx` (check magic bytes `PK\x03\x04`), sheet rename (parse by header text, not column
letter), holiday with no report (reuse last value, do not write a zero).

---

## 6. LME copper stocks — official site blocked, one usable mirror

Official: <https://www.lme.com/en/Metals/Non-ferrous/LME-Copper> ·
Warehouse data: <https://www.lme.com/en/market-data/warehouse-stocks> (both `[VERIFIED]` 403)

**Result `[VERIFIED]`:** every LME path I tried — the copper page, `/en/market-data/warehouse-stocks`,
`/api/warehouse-stocks`, `/api/metals`, even `/en/Company/Contact-us` — returned **403 with a
Cloudflare interstitial** (`<title>Just a moment...</title>`). So:

- `robots.txt` is permissive: `User-agent: * / Allow: /` plus a sitemap `[VERIFIED]`. Robots is not the
  obstacle; the bot challenge is.
- There is **no verified free official LME API**. The `/api/*` guesses are `[UNVERIFIED]` and unreachable.
- Publication time (spec says 09:00 London) and file format are `[UNVERIFIED]` — I could not read the
  source page. 09:00 London = **14:30 IST** (GMT) / **13:30 IST** (BST).
- A headless browser would defeat a challenge that exists to stop automation; don't.

**Usable mirror: Westmetall** `[VERIFIED]`

| | |
| --- | --- |
| URL | `https://www.westmetall.com/en/markdaten.php` |
| robots | `Sitemap:` line only, no `Disallow` `[VERIFIED]` → all paths allowed |
| Content | HTML page with an "LME Stocks" table: metal, value in tons, change in tons, plus official LME cash/3-month prices |
| Real value | `LME Stocks 16. November 2026 … Copper 327,475 −1,625` `[VERIFIED]` (page fetched 2026-11-18) |
| Lag | One business day behind (16 Nov on 18 Nov) |
| Per-metal endpoint | None found; the table is on the homepage and the "Table" links point back to the price series (`field=LME_Cu_cash`), not to stocks |
| Terms | No website data-use terms found; `/en/agb.html` is metal trading T&Cs only `[VERIFIED]`. Automation permission is `[UNVERIFIED]` |

So the mirror is *reachable and robots-clean*, but redistribution/automation permission is unproven and
the parse is a table scrape of a marketing page — brittle by construction.

**Recommended**: build the LME poller against Westmetall behind `source: westmetall` in config, parse the
`LME Stocks` table by header text, and mark every observation `source=westmetall (mirror of LME)`. Send
one short email to Westmetall asking whether daily automated reads are acceptable; until they answer,
treat it as a probationary source and keep the official LME numbers as a manual monthly spot-check. If
the answer is no, LME drops to "unavailable" exactly like COMEX, and copper keeps COT + price only.

**Failure modes**: Cloudflare/HTML change → header text not found, fail loudly rather than writing NaN;
value in tons with thousands separators and a Unicode minus (`−1,625`, U+2212) — normalize both; page
shows the *previous* business day, so compare dates, not fetch time; holiday → same date as yesterday,
which must not be written as a new observation.

---

## 7. Master table

| Source | Endpoint | Auth env | Cadence (IST) | Parser difficulty | Risk |
| --- | --- | --- | --- | --- | --- |
| Kite instruments | `GET api.kite.trade/instruments/MCX` | none (public) | daily 08:00, `If-None-Match` | easy (csv) | low |
| Kite LTP/quotes | `GET api.kite.trade/quote/ltp?i=…` | `KITE_API_KEY`, `KITE_ACCESS_TOKEN` | every 30 min 09:05–23:35 | easy (json) | **high** — daily token |
| Kite 5-min history | `GET api.kite.trade/instruments/historical/{token}/5minute` | same | every 30 min, 60-min lookback | easy (json) | medium — chunk limit unknown |
| Kite USD/INR | `GET /quote/ltp?i=CDS:USDINR26DECFUT` | same | every 30 min | easy | low |
| EIA crude stocks | `GET api.eia.gov/v2/petroleum/stoc/wstk/data/` `WCESTUS1` | `EIA_API_KEY` | Wed 20:55–22:15 every 2 min + daily 06:00 | easy (json) | low |
| FRED calendar | `GET api.stlouisfed.org/fred/release/dates?release_id=…` | `FRED_API_KEY` | daily 06:30 | easy (json) | medium — terms (no caching) |
| CFTC COT | `GET cftc.gov/dea/newcot/deafut.txt` (+ annual zip, Socrata `6dca-aqww`) | none | Fri 01:30–03:30 every 10 min + daily 09:00 | medium (two schemas) | low |
| COMEX stocks | `cmegroup.com/delivery_reports/*_Stocks_Report.xlsx` | none | **disabled** | n/a | **blocked** (403 + terms) |
| LME copper | `westmetall.com/en/markdaten.php` (mirror) | none | daily 15:00 | medium (HTML table) | **high** — permission unknown |
| LME copper (official) | `lme.com/en/market-data/warehouse-stocks` | none | — | n/a | **blocked** (Cloudflare) |

---

## 8. Phase 5 implementation order (structured pollers = spec step 7)

Build in this order; each step ends with a passing offline test and one live fetch from the run host.

0. **Fixture harness first.** `pollers/_raw/` stores the exact response bytes plus
   `{source, url, fetched_utc, status, sha256}` in `observations_raw`. Every parser takes bytes and
   returns rows. This is what makes the rest testable without network, and it is the only defence
   against silent schema drift.
1. **EIA** (do this first). JSON, stable, public domain, one series, one route. Land a real 2026-11-06
   fixture, assert `414417`/`MBBL`, then wire the Wednesday window. Lowest risk, highest spec value
   (crude is the instrument with a genuine weekly catalyst).
2. **CFTC**. Two parsers over one normalizer: CSV (spaced headers) and Socrata (snake_case, plus the
   `noncomm_postions_spread_all` typo). Look up by contract code `088691/084691/085692/067651`. Test
   with the 2026-11-10 gold row above. This is the only source that gives all four instruments.
3. **FRED calendar**. Dates only, 5 release ids, 60-day horizon, `include_release_dates_with_no_data=true`.
   Write `events` rows. Add the required FRED notice string to config now, not later, so it can't be
   forgotten at mailer time.
4. **LME via Westmetall**, feature-flagged. HTML table parse with an explicit "header not found" error.
   Keep copper-only. If the permission email comes back negative, flip the flag and the brief degrades
   to "LME unavailable".
5. **COMEX**. Do not write a parser. Ship a disabled poller whose only job is to record
   `blocked_by_publisher` in `run_log` on each scheduled run, so the heartbeat tells the truth instead
   of the brief quietly omitting warehouse stocks.

Ordering rationale: 1 and 2 are pure JSON/CSV over permitted hosts, so they can be finished and trusted
before any legal or anti-bot question is answered. 4 and 5 are the two that can disappear; build them
last and make their absence visible.

**Offline test recipe** (no key, no network):

```
tests/fixtures/eia_wstk_WCESTUS1_2026-11-06.json     # real body, asserted value 414417
tests/fixtures/cftc_deafut_2026-11-10.txt            # real body, gold row 088691
tests/fixtures/cftc_deacot2026_annual_head.csv       # header + 4 code rows
tests/fixtures/fred_release_dates_50_2026.json       # documented shape
tests/fixtures/westmetall_2026-11-16.html            # real body, copper 327475
tests/fixtures/cmegroup_403.json                     # the block body, asserted as-is
```

Each poller test: `parse(fixture) -> rows`, `assert row.value == expected`, `assert row.as_of_utc`
derived from the payload (not from `now()`), and one negative fixture (empty body, 403 body, HTML
error page) that must raise rather than write a zero.

---

## 9. Morning live checks

Run these from the run host before the 08:30 brief. Nothing below prints a secret; all use `-o /dev/null`
or a projection of one field.

**Kite — public dump (no auth)**

```bash
curl -s -o /dev/null -w 'instruments %{http_code} %{size_download}\n' https://api.kite.trade/instruments/MCX
# expect: instruments 200 ~1520000
```

**Kite — session still valid (exit 200 = fine, 403 = token expired at 06:00 IST)**

```bash
curl -s -o /dev/null -w 'profile %{http_code}\n' -H 'X-Kite-Version: 3' \
  -H "Authorization: token $KITE_API_KEY:$KITE_ACCESS_TOKEN" https://api.kite.trade/user/profile
# expect: profile 200      (403 => run the login job, do not retry)
```

**Kite — the four contracts still exist in the dump**

```bash
curl -s https://api.kite.trade/instruments/MCX | python3 -c "
import csv,sys
rows=[r for r in csv.DictReader(sys.stdin) if r['exchange']=='MCX' and r['instrument_type']=='FUT']
for n in ('GOLD','SILVER','COPPER','CRUDEOIL'):
    c=sorted((r for r in rows if r['name']==n), key=lambda r:r['expiry'])[:1]
    print(n, c[0]['tradingsymbol'] if c else 'MISSING', c[0]['expiry'] if c else '')"
# expect: four lines, no MISSING, expiry >= today
```

**EIA**

```bash
curl -sg -o /dev/null -w 'eia %{http_code}\n' \
 "https://api.eia.gov/v2/petroleum/stoc/wstk/data/?api_key=$EIA_API_KEY&frequency=weekly&data[0]=value&facets[series][]=WCESTUS1&length=1&sort[0][column]=period&sort[0][direction]=desc"
# expect: eia 200    (403/400 => key missing or unregistered)
```

```bash
curl -sg "https://api.eia.gov/v2/petroleum/stoc/wstk/data/?api_key=$EIA_API_KEY&frequency=weekly&data[0]=value&facets[series][]=WCESTUS1&length=1&sort[0][column]=period&sort[0][direction]=desc" \
 | python3 -c "import json,sys;d=json.load(sys.stdin)['response']['data'][0];print(d['period'],d['value'],d['units'])"
# expect: 2026-11-06 414417 MBBL   (period within ~8 days of today; older => poller stalled)
```

**FRED**

```bash
curl -s -o /dev/null -w 'fred %{http_code}\n' \
 "https://api.stlouisfed.org/fred/release/dates?release_id=50&api_key=$FRED_API_KEY&file_type=json&include_release_dates_with_no_data=true&sort_order=asc&limit=5"
# expect: fred 200    (400 => key problem)
```

```bash
curl -s "https://api.stlouisfed.org/fred/release/dates?release_id=50&api_key=$FRED_API_KEY&file_type=json&include_release_dates_with_no_data=true&sort_order=asc&limit=2" \
 | python3 -c "import json,sys;[print(r['release_id'],r['date']) for r in json.load(sys.stdin)['release_dates']]"
# expect: 50 <a future date>; an empty list => the include_release_dates flag was dropped
```

**CFTC**

```bash
curl -s -o /dev/null -w 'cot %{http_code} %{size_download}\n' https://www.cftc.gov/dea/newcot/deafut.txt
# expect: cot 200 ~432000
```

```bash
curl -s https://www.cftc.gov/dea/newcot/deafut.txt | python3 -c "
import csv,sys
rows=list(csv.reader(sys.stdin))
print('rows',len(rows))
print('gold', [r[2] for r in rows if r[3]=='088691'][:1])"
# expect: rows ~378, gold ['2026-11-10']   (date must match the latest Tuesday)
```

**COMEX (expected to fail — this is the check, not a bug)**

```bash
curl -s -o /dev/null -w 'cme %{http_code}\n' https://www.cmegroup.com/delivery_reports/Gold_Stocks_Report.xlsx
# expect: cme 403. Any 200 means the host is not blocklisted -- but terms still forbid scripts.
```

**LME official (expected to fail) and mirror**

```bash
curl -s -o /dev/null -w 'lme %{http_code}\n' https://www.lme.com/en/Metals/Non-ferrous/LME-Copper
# expect: lme 403 (Cloudflare challenge)

curl -s https://www.westmetall.com/en/markdaten.php | grep -o 'LME Stocks' | head -1
# expect: LME Stocks ; absence => table moved, disable the poller
```

---

## 10. UNVERIFIED items and open decisions

Consolidated, so nobody mistakes a guess for a fact:

1. **Kite 5-minute max range per request** — undocumented. Measure once with a real token, then chunk.
2. **Kite intraday retention** — how far back 5-minute data goes. Mitigation: cache from day one.
3. **`continuous=1` behaviour for `5minute` on MCX** — documented for `day` only; whether it is
   back-adjusted even at day resolution is unknown. Do not depend on it.
4. **MCX contract sizes and quote units** — mcxindia.com returns 403 to this host. `lot_size` in the
   dump is 1 for all four. Put units in config and confirm before the first email says "per 10 g".
5. **MCX session times** — using the spec's 09:00–23:30 IST. Derive the real session from tick gaps
   during the dry run; the energy segment may run to 23:55 in some months.
6. **EIA numeric rate limit** — docs only say "throttle per second and per hour".
7. **EIA revision history** — no vintage field; revision detection is diff-only.
8. **FRED release-id stability** — ids 10/46/50/53/101 are verified today; they are publisher
   identifiers with no stability guarantee. Re-resolve by name yearly via `/fred/releases`.
9. **COMEX report format, publication time, sheet names** — zero bytes retrieved. Entirely unknown.
10. **LME official publication time (09:00 London) and file format** — Cloudflare blocked the docs.
11. **Westmetall automation/redistribution permission** — robots allows, terms silent. Unresolved.
12. **Kite `request_token` semantics on retry, and per-day API login caps** — undocumented.
13. **Whether the FRED "no caching" clause is acceptable** for a private 2-recipient tool. Owner call;
    the narrow "dates only" reading sidesteps it.
14. **Kite redistribution** — derived summaries to a fixed private list is the intended reading of the
    terms; publishing or forwarding raw series is not. Owner call, recorded in the risk register.

---

## 11. Evidence log (2026-11-18 IST, from this host)

| Host / URL | Result |
| --- | --- |
| `kite.trade/robots.txt` | 404 (allow) |
| `api.kite.trade/instruments` | 200, 10,438,462 B, `etag W/"da22…"`, `last-modified` 2026-11-18 08:06 UTC; gzip 1,747,509 B; `If-None-Match` → **304** |
| `api.kite.trade/instruments/MCX` | 200, 1,520,141 B |
| `api.kite.trade/quote/ltp` (no auth) | 400 `Invalid api_key or access_token` |
| `kite.trade/docs/connect/v3/{,market-quotes,historical,user,exceptions,changelog}` | 200 (docs read) |
| `kite.trade/terms/` | 200 (redistribution clauses quoted) |
| `api.eia.gov/v2/petroleum/stoc/wstk/?api_key=DEMO_KEY` | 200, metadata, `endPeriod 2026-11-06`, start 1982-08-20 |
| `api.eia.gov/v2/petroleum/stoc/wstk/data/…WCESTUS1` | 200, 2026-11-06 = 414417 MBBL, `total 2302` |
| `api.eia.gov/robots.txt` | 403 JSON |
| `www.eia.gov/robots.txt` | 200, disallows `/reports/`, `/dailyrpt`, `/rss`, `/survey` |
| `www.eia.gov/petroleum/supply/weekly/` | 200, "Released at 10:30 a.m.", holiday note (Thu 12 Nov 2026, 12:00/14:00 ET) |
| `api.stlouisfed.org/fred/releases/dates` (no key) | 400 `Variable api_key is not set` |
| `fred.stlouisfed.org/docs/api/…` | 200 via HTTP fetch tool; `curl --http1.1` on the HTML pages timed out (25 s, 0 B) |
| `fred.stlouisfed.org/release?rid=101` | 200, title "FOMC Press Release", series `DFEDTARU/DFEDTARL` |
| `fred.stlouisfed.org/legal/` | 200 (caching + notice clauses quoted) |
| `www.cftc.gov/robots.txt` | 200, `Allow: /`, AI crawlers blocked by name |
| `www.cftc.gov/dea/newcot/deafut.txt` | 200, 432,304 B, data as of 2026-11-10 |
| `www.cftc.gov/files/dea/history/deacot2026.zip` | 200, 2,234,988 B → `annual.txt` 18,651,963 B, 16,312 rows, 442 markets |
| `publicreporting.cftc.gov/resource/6dca-aqww.json` | 200, no token; 1986-01-15 → 2026-11-10, 292,287 rows |
| `www.cftc.gov/MarketReports/CommitmentsofTraders/ReleaseSchedule/index.htm` | 200, "released at 3:30 p.m. Eastern time" |
| `www.cmegroup.com/robots.txt` and the three `.xlsx` reports | 403, IP-block JSON notice (quoted in §5) |
| `www.lme.com/robots.txt` | 200, `Allow: /` |
| `www.lme.com/en/Metals/Non-ferrous/LME-Copper` and `/api/*`, `/en/Company/Contact-us` | 403 Cloudflare "Just a moment..." |
| `www.westmetall.com/robots.txt` | 200, sitemap only, no disallow |
| `www.westmetall.com/en/markdaten.php` | 200, 39,566 B, LME Stocks 2026-11-16: Cu 327,475 t, −1,625 |
| `www.mcxindia.com/` and `/robots.txt` | 403 Akamai "Access Denied" |

---

## 12. IMPLEMENTER SUMMARY

1. Kite's instrument dump is public and ETag-conditional; poll `/instruments/MCX` daily at 08:00 IST and store the whole file, because expired tokens can never be re-fetched.
2. Select MCX futures by exact `name` (`GOLD`, `SILVER`, `COPPER`, `CRUDEOIL`), never by prefix — `GOLDM`, `SILVERMIC`, `CRUDEOILM` will otherwise pollute the series.
3. Build the 5-minute front month yourself; Kite's `continuous=1` is documented for day candles only and its adjustment behaviour is unverified.
4. Roll on 3 days before expiry or two consecutive cycles of next-month volume exceeding front-month, and compute every return inside one `instrument_token` so a roll can never create a false move.
5. Treat the 06:00 IST token death as a scheduled outage: interactive localhost login at 08:40, token written to a 0600 env file, `/user/profile` checked at 08:15 and 08:40, 403 means heartbeat "prices stopped".
6. EIA is the cleanest source: one route, `WCESTUS1`, values as strings in MBBL, 10:30 ET Wednesday = 20:00 IST (EDT) / 21:00 IST (EST), poll every 2 minutes for 90 minutes and diff for revisions.
7. FRED gives release ids 10 (CPI), 46 (PPI), 50 (payrolls), 53 (GDP), 101 (FOMC); you must pass `include_release_dates_with_no_data=true` or future dates vanish.
8. FRED's terms forbid caching its content in a database and require a fixed notice string; v1 should keep dates only and put the notice in the footer.
9. CFTC is public domain and has three working routes; key on contract codes `088691/084691/085692/067651` because the WTI row was renamed to `WTI-PHYSICAL` in 2026.
10. CME hard-blocks this host with an explicit anti-scraping notice; ship the COMEX poller disabled and let the heartbeat report the block rather than omitting warehouse stocks silently.
11. LME's official site is behind a Cloudflare challenge on every path; the only reachable substitute is Westmetall's homepage table, robots-clean but with unproven automation permission — flag it probationary.
12. Build in the order EIA, CFTC, FRED, LME-mirror, COMEX-disabled, each behind a fixtures-first parser test with one negative fixture, so a schema change fails loudly instead of writing a zero.
