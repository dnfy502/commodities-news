# Commodities Briefing Tool — Spec & Design

Nov 18, 2026 · @Shishir Agarwal

## Purpose and scope

The tool emails a short, verified explanation of why gold, silver, copper or crude moved, built from live prices, free headlines and official data releases. It explains moves after they happen. It does not predict prices or issue trade signals.

**In scope**

- Four instruments: gold, silver, copper, crude (WTI and Brent). Adding an instrument or a data source is a config change, not a rewrite.
- Two kinds of email: a move alert when price crosses a threshold, and two scheduled briefs a day.
- Plain-English bullets. Every claim carries its source and time.

**Out of scope**

- Trade signals, position sizing, anything that touches execution.
- Speed. Free news arrives minutes to hours after the market has moved, so this is a time-saver, not an edge.
- Paid data (full-text wires, consensus forecasts, market depth) until the free version proves useful.

**Why this shape.** The original idea was a 10-minute news alert. A feed test showed free feeds are headline-level and late, so a news-triggered alert mostly repeats what a phone already shows. Triggering on price and then pulling the news that explains it plays to what free feeds do well.

## Architecture

Inputs land in one SQLite store. A price move or scheduled event builds a context pack, the analyst drafts an explanation, the verifier checks it against the pack, and only a pass is emailed.

&#91;embedded content: architecture · 3 inputs, 5 steps, 1 retry loop\]

A draft the verifier rejects gets one retry; a second failure sends a plain move alert that says the driver is unclear.

## Data inputs

Free data covers prices, headlines, central-bank events and weekly or daily supply data. It does not cover consensus forecasts or full-text wire stories. Lateness figures are estimates, not measured.

**Available**

| Data | Covers | How recent |
| --- | --- | --- |
| Live prices | All four | Live |
| Central bank decisions (Fed) | Gold, silver, all indirectly | At release |
| Headline wire | All four | Minutes behind |
| Crude oil news | Crude | Up to hours behind |
| India commodity news | Gold, silver | Hours behind |
| Mining news | Copper, gold | Hours to a day behind |
| US crude inventories | Crude | Weekly, Wednesdays |
| COMEX warehouse stocks | Gold, silver, copper | Daily, one day behind |
| LME copper stocks | Copper | Daily, one day behind |
| Speculator positioning | All four | Weekly |
| Economic release calendar and data | All four, indirectly | Schedule ahead, data at release |

**Not available, and why**

| Missing | Why we can't get it | Affects |
| --- | --- | --- |
| Full-text Reuters / Bloomberg stories | Paywalled, no free feed | All four |
| Economist consensus forecasts | Paid; free calendars lack released values or restrict copying | Gold, silver, copper |
| Real-time release numbers | Only on paid terminals; free sources lag | All four |
| Market depth and order flow | Paid exchange data | All four |
| Price assessments and physical premiums | Paid (Platts, Fastmarkets and similar) | Crude, copper |
| OPEC decisions as data | Press releases only, no feed | Crude |
| Tanker and shipping tracking | Mostly paid | Crude |
| Broker and analyst research | Paid | All four |
| Some official releases (US jobs and inflation data, IEA) | Block automated access | All four |

**Findings from the feed smoke test (68 candidate RSS feeds, one pass)**

- 36 were alive. Five were zombies: HTTP 200 but no recent items, one 2,257 days stale.
- Google News and Reuters disallow automated access in robots.txt, so all five Google News feeds in the first draft are unusable.
- Only the three Fed press feeds worked from the official side. BLS, IEA, OPEC, CME and S&P Global returned 403.
- The six Investing.com feeds and the ECB feed carry headlines only, with no description text.
- Copper has no dedicated working feed. Crude inventories have no RSS feed; use the EIA data API instead.
- Results depend on the host's DNS and network. A feed that fails on one machine must be recorded as unreachable, not dead.

**Price source: Zerodha Kite Connect (paid).** It supplies live and minute-bar prices for MCX commodity futures. Consequences for the design:

- Prices are in rupees on MCX contracts, not global dollar prices. A move can come from USD/INR as well as from the commodity, so the context pack must include USD/INR and say so when the currency explains part of a move.
- MCX trades roughly 09:00 to 23:30 IST. Overnight global moves show up as a gap at the open, which the trigger rule already ignores. Triggers only fire in session.
- Futures contracts expire. Build a continuous front-month series and handle the rollover day explicitly, or returns will show a false jump.
- No global benchmarks (COMEX, Brent) come from Zerodha. If those are wanted for context, they need a separate source.
- The daily access-token login is an operational dependency. If it fails, price data stops, and the heartbeat must say so.
- Check Kite's data terms: use is for the account holder's own purposes, so recipients get summaries, not redistributed price data.

## Components

Eight components. Only the analyst and verifier call an LLM; everything else is plain code, so it is cheap, testable and repeatable. Each component talks to the others only through the SQLite store.

| Component | Job | LLM? |
| --- | --- | --- |
| Price monitor | Each cycle, pull prices and the 5-minute bars since the last run, compute returns, write triggers when a move crosses its threshold | No |
| News collector | Each cycle, poll vetted RSS feeds, dedupe, tag by commodity and theme, store with first-seen time | No |
| Data pollers | One poller per structured source (EIA, COMEX, LME, COT, FRED calendar), each on its own schedule, writing time-stamped observations | No |
| Scheduler | Fire the morning and evening briefs, and watch the calendar for scheduled events (FOMC, EIA Wednesday release) | No |
| Context assembler | On a trigger, gather the move, nearby headlines, latest supply and positioning data, upcoming or just-passed events, and other instruments' moves into one bounded context pack | No |
| Analyst | Read the context pack, rank likely drivers, cite item ids, state confidence, and say so when no driver is clear | Yes |
| Verifier | Check every cited claim against the context pack only, and reject unsupported ones | Yes |
| Mailer | Render bullets, send, log, and enforce rate limits | No |

**Collector rules**

- Fetch only the RSS URLs in config. Never scrape article pages.
- Obey robots.txt per host (RFC 9309 semantics: wildcards, longest match, Allow beats Disallow; a 4xx on robots.txt means allow). Browser user agent, at least 1 second between requests to one host.
- Dedupe on link hash and on a normalised title, so the same story from two outlets counts once.
- On the first poll of a feed, items older than a configurable age (default 3 hours) are stored but marked as backlog and left out of context packs and lag metrics.
- Record feed health on every poll: HTTP status, item count, newest item age. A feed with no new items for 24 hours raises a health alert.
- Record three verdicts, never collapsing them: alive, dead, unreachable. Unreachable means the host's own network failed.

**Context assembler rules**

- Look back 3 hours and forward 30 minutes from the move's start (both configurable).
- Include at most 25 headlines, ranked by commodity tag match and recency. Always include items from the official Fed feed in the window.
- Include the latest value and change for each structured series relevant to the instrument, with its as-of time and source.
- Every item in the pack gets a short id (H1, D3, E2) that the analyst must cite.

**Analyst and verifier rules**

- Both receive only the context pack. Neither may use outside knowledge for factual claims.
- Run the verifier on a different model from the analyst where the account allows it.
- If the verifier fails the draft, the analyst gets the failures and one retry. A second failure sends a plain move alert that says the driver is unclear, rather than a guess.

**Mailer rules**

- At most one move alert per instrument per cooldown (default 60 minutes). Later moves inside the cooldown are folded into the next brief.
- A global cap of emails per day (default 12) with a notice when the cap is hit.
- Send failures are retried three times, then logged and surfaced in the next heartbeat.

## Data model

One SQLite file, standard library only. All timestamps are stored in UTC and shown to readers in IST. Every table has an integer primary key and a created\_at.

| Table | Key fields | Purpose |
| --- | --- | --- |
| feeds | name, url, role, enabled, last\_status, last\_checked\_utc, newest\_item\_utc | Config mirror and health of each RSS feed |
| items | feed\_id, guid, link, title, description, pub\_utc, first\_seen\_utc, commodities, themes, is\_backlog | Every news item collected; unique on guid or link hash |
| price\_ticks | instrument, ts\_utc, price, source | Price history at the polling interval |
| observations | series, as\_of\_utc, published\_utc, value, unit, source | Structured data: inventories, stocks, COT, release values |
| events | name, scheduled\_utc, kind, status, instruments | Calendar: FOMC, EIA release, data releases |
| triggers | instrument, kind (price, event, scheduled), window\_start\_utc, window\_end\_utc, return\_pct, threshold\_used, status | Why an analysis ran |
| analyses | trigger\_id, context\_json, analyst\_json, verifier\_json, model\_analyst, model\_verifier, verdict, retries, tokens\_in, tokens\_out | Full audit trail of each LLM run |
| emails | analysis\_id, kind, subject, body, html\_body, recipients, sent\_utc, status | What was sent; `body` is the plain-text fallback and audit copy, `html_body` the presentation copy |
| run\_log | component, started\_utc, finished\_utc, ok, detail | Every scheduled run, for debugging and the heartbeat |

**Rules**

- Raw inputs are never overwritten. Corrections are new rows.
- Prices and observations keep their publish time and the time we first saw them, because lateness is a core metric.
- The analyses table stores the exact context pack sent to the LLM, so any email can be replayed and audited.
- Descriptions are stored as full text, not just length, so tagging and dedupe can be re-run later.

## Triggers and scheduling

An analysis runs when price moves unusually far, when a scheduled event lands, or when a brief is due. Thresholds below are starting values, not validated; calibrate them on two weeks of price history before trusting them.

**Price trigger**

- Move = return over a rolling 30-minute window, computed only between ticks in the same session.
- Trigger when the absolute move is at least the larger of a per-instrument floor and 3 times the standard deviation of 30-minute returns over the trailing 20 trading days.
- Starting floors: gold 0.6%, silver 1.2%, copper 1.0%, crude 1.5%.
- Cooldown of 60 minutes per instrument after an alert.
- No trigger when the market is closed, ticks are stale (older than 15 minutes), or the move is a gap across a session break.

**Event trigger**

- A new FOMC statement in the Fed feed schedules an analysis for gold and silver 15 minutes later, so the price reaction is visible.
- The weekly EIA release schedules one for crude after the data lands.
- An event analysis is emailed only if price also crossed half the normal threshold. Otherwise it goes into the next brief.

**Schedule**

**Cycle.** One run every 30 minutes does everything in order: pull prices and the 5-minute bars since the last run, poll the feeds, poll any structured source that is due, then build a context pack and call the LLM only if a trigger fired or relevant new items arrived. Nothing new means no LLM call and no email, so a quiet cycle costs almost nothing. The trade-off: an alert can trail a move by up to 30 minutes on top of the news lag. The FOMC and EIA release windows keep their tighter polling.

| Job | When |
| --- | --- |
| Price monitor | Every 30 minutes (one cycle, see below) |
| News collector | Every 30 minutes (same cycle) |
| EIA poller | Wednesdays, every 2 minutes in the window after the 10:30 ET release |
| COMEX stocks poller | Hourly in the evening US window after the CME daily report |
| LME stocks poller | Daily after the 09:00 London publication |
| COT poller | Fridays after the CFTC release |
| FRED release calendar | Daily |
| Morning brief | 08:30 IST (assumption) |
| Evening brief | 22:00 IST (assumption) |
| Heartbeat | Daily, 09:00 IST: feed health, last price tick, last send, errors |

**Briefs**

- Each brief covers the period since the previous brief: a move table for the four instruments, drivers found, events ahead in the next 24 hours, and supply or positioning changes since last time.
- Briefs are sent even on quiet days, with a one-line "nothing unusual" summary, so silence never means a broken pipeline.

## LLM prompts and schemas

Both calls use the Anthropic API with `ANTHROPIC_API_KEY`, one request each, JSON out, no tools, no web access. Model names live in config (`MODEL_ANALYST`, `MODEL_VERIFIER`). Wrap the call in one function so the provider can be swapped. Store the full request and response in the analyses table.

**Context pack (input to both)**

```json
{
  "trigger": {"instrument": "gold", "move_pct": -1.4, "window_utc": ["...", "..."]},
  "prices": [{"instrument": "silver", "move_pct": -2.1}],
  "items": [{"id": "H1", "source": "...", "pub_utc": "...", "seen_utc": "...", "title": "...", "text": "..."}],
  "data": [{"id": "D1", "series": "COMEX gold registered stocks", "value": "...", "change": "...", "as_of_utc": "..."}],
  "events": [{"id": "E1", "name": "FOMC statement", "time_utc": "..."}]
}
```

**Analyst system prompt**

```text
You explain why a commodity price moved, using ONLY the context pack provided.
Rules:
- Every factual claim must cite one or more item ids (H1, D2, E1). No outside knowledge for facts.
- Rank candidate drivers by how well the evidence fits the move's timing and direction.
- Match the sign of trigger.move_pct: if the move is positive, never say the trigger instrument fell or slipped; if it is negative, never say it rose or gained.
- Note timing honestly: if a headline was published AFTER the move started, say it may be a consequence, not a cause.
- If no driver is supported, set no_clear_driver=true. Do not invent one.
- Never predict future prices. Describe what happened and what is known to be scheduled.
- Plain English, short sentences, no jargon.
Return JSON only, matching the schema.
```

**Analyst output schema**

```json
{
  "no_clear_driver": false,
  "summary": "2-3 plain sentences",
  "drivers": [
    {"rank": 1, "claim": "...", "cites": ["H1", "E1"], "timing": "before|after|unclear", "confidence": "high|medium|low"}
  ],
  "other_instruments": "one line on whether other commodities moved in sympathy",
  "unknowns": ["what the pack cannot tell us"]
}
```

**Verifier system prompt**

```text
You are a strict fact-checker. You get the CONTEXT PACK and an analyst DRAFT.
For every claim in the draft, check it against the cited items only.
Fail the draft if any claim: is not supported by its cited items; misstates a number, name, date or direction; treats an item published after the move started as a cause without saying timing is unclear; or contains a prediction.
DIRECTION RULE: compare every direction word near the trigger instrument in the draft and in your bullets with trigger.move_pct. Fail if the instrument is said to have fallen when the move is positive, or to have risen when the move is negative. A bullet that mentions both directions is judged by the word nearest the instrument.
BULLET RULES: every bullet must be purely qualitative. Never write digits, percentages, prices, times, dates, spelled-out number words, Roman numerals or fractions in a bullet; code adds all numbers and times. If a supported claim needs a number to be correct, paraphrase the direction without the number.
Return JSON only:
{"verdict": "pass|fail", "issues": [{"claim": "...", "problem": "..."}], "bullets": ["3-6 concise qualitative bullets, supported claims only, each ending with its cite ids"]}
```

**Rules**

- Temperature 0 or the lowest the API allows. Parse JSON strictly; a parse failure counts as a failed attempt.
- The email body is built from the verifier's `bullets` plus fields computed in code (move, times, sources). The LLM never writes headers, numbers pulled from prices, or timestamps.
- Impact scores are not part of v1. They were an uncalibrated opinion in the first design; add them only after the evaluation shows they track real moves.
- Cap context at about 6,000 tokens. Truncate headlines first, never the trigger or the structured data.

## Email format

Emails go from sender@example.com to recipient@example.com and second-reader@example.com. Each message is sent as `multipart/alternative`: a fixed phone-first HTML card (inline CSS, 640 px max width) and a complete plain-text fallback. Times are in IST with UTC in brackets for the source lines. Headings and moves are computed in code; model text never supplies a number or a timestamp.

**Move alert**

```text
Subject: [Commodities] Gold -1.4% in 30 min | driver: Fed statement

MOVE
- Gold -1.4% (30 min to 21:35 IST). Silver -2.1%, Copper -0.4%, Crude flat.

LIKELY DRIVER
- <verified bullet> [H1: Source, published 21:22 IST, seen 21:31 IST]
- <verified bullet> [E1: FOMC statement, 21:00 IST]

BACKGROUND DATA
- COMEX gold registered stocks: <value>, as of <date>, source.
- Speculator positioning: <value>, week of <date>, source.

NOT KNOWN
- <unknowns from analyst>

Automated summary of public sources; not advice. Free sources are minutes to hours behind the market.
```

**Variants**

- No clear driver: the MOVE block, then one line saying no supported driver was found, and the headlines seen in the window, titles only.
- Brief: subject `[Brief] Morning 17 Nov`, a four-row move table, drivers found since the last brief, events in the next 24 hours, supply and positioning changes.
- Health: subject `[Health]`, sent when a feed is stale for 24 hours, prices stop arriving, or sending fails.

The HTML part uses a fixed phone-first card: a `COMMODITIES BRIEFING` label, the instrument and signed move, a four-cell move strip, numbered `WHY IT MOVED` cards with sources below each claim, compact `BACKGROUND` rows, muted `NOT KNOWN` bullets and the fixed footer. Briefs use the same card with a four-row signed move table, `DRIVERS` cards, `EVENTS NEXT 24H` and `SUPPLY & POSITIONING`; health uses `HEALTH CHECK`, problem rows first, then notes. All model/user strings are HTML-escaped and citations come from structured source objects.

**Rules**

- Every bullet ends with its source, publish time and the time we first saw it, so the reader can judge lateness.
- Headline-only sources are labelled "headline only".
- The footer is fixed text, not model output.
- Subjects are built in code from the trigger and the top driver's short label.

## Config, secrets and deployment

It runs on one always-on machine with Python 3.11 or later and no framework. Secrets live in environment variables; everything else lives in one config file that can be changed without touching code.

**Secrets (environment variables, never in git)**

| Variable | Used for |
| --- | --- |
| ANTHROPIC\_API\_KEY | Analyst and verifier calls |
| GMAIL\_APP\_PASSWORD | SMTP login for sender@example.com (needs 2-step verification on, then an App Password) |
| EIA\_API\_KEY | EIA open data API (free key) |
| FRED\_API\_KEY | FRED release calendar and data (free key) |
| KITE\_API\_KEY, KITE\_API\_SECRET, KITE\_ACCESS\_TOKEN | Zerodha Kite Connect prices. The access token expires daily, so a login job must refresh it before the first cycle |

**Config file (YAML), sections**

- instruments: name, price symbol, floor threshold, cooldown
- feeds: name, url, role (wire, official, context), enabled
- pollers: one block per structured source with schedule and series ids
- schedule: brief times, heartbeat time, timezone
- limits: context token cap, emails per day, LLM spend cap per day
- recipients and sender
- models: analyst and verifier

**Deployment**

- Scheduling: systemd timers or cron, each job wrapped in `flock` so runs never overlap. Each job is a short-lived command, not a daemon.
- Logging: one run\_log row per run plus a rotating text log.
- Network: the run host's own DNS and network decide which feeds are reachable. Run the smoke test on the target host, not a different machine.
- Backups: copy the SQLite file daily. It is the audit trail.

**Operating rules**

- Provide a dry-run mode that does everything except send, writing the email to disk.
- Provide a replay command that re-runs an analysis from its stored context pack.
- Provide a daily LLM spend cap that stops analysis and sends a health email when hit.
- Respect each site's terms and robots.txt. Do not scrape article pages. Do not use Google News, Reuters, or any source that disallows automated access.

## Evaluation and kill criteria

Run the tool in dry-run for 14 days before any email is sent to anyone else, then decide whether it earns its keep. The thresholds below are starting proposals; set your own before the run starts, so the result cannot be argued after the fact.

**What to measure**

| Metric | How |
| --- | --- |
| Move coverage | Of the 10 largest 30-minute moves in the window, how many had a plausible driver found and verified |
| Timing | For each driver, was the source published before the move started, or after (a consequence, not a cause) |
| Lateness | Median and 90th percentile of first-seen minus publish time, per feed |
| False triggers | Share of price triggers with no news and no event (noise, not a story) |
| Verifier rejections | Share of drafts that failed and why; a very low rate suggests the verifier is too lenient |
| Reader value | Each recipient marks each email useful, not useful, or already knew it |
| Cost | LLM spend per email and per day |

**Proposed kill criteria (starting values, adjust before the run)**

- Fewer than 6 of the 10 largest moves have a verified driver.
- More than 30% of emails are marked not useful or already known.
- The median first-seen lag of the headline feeds is longer than the typical move-to-news gap, so the news is always after the fact.

If any of these hits, the next step is a decision, not more tuning: pay for a better feed or stop.

**Feed bake-off (carried over)**

The 14-day run also settles which feeds are worth keeping. Per feed, record availability, lag, items per day, relevance rate, first-to-publish share against the other feeds, and coverage of the big moves. Mark feeds as trigger, headline wire, context, or noise, and drop the noise.

## Build order

Build in this order. Each step ends in something that runs and can be checked before the next starts, and the LLM comes in only at step 5, after the plain-code parts are proven.

1. **Skeleton.** Config loader, SQLite schema, run\_log, dry-run mode, logging. Done when an empty run writes a run\_log row.
2. **Price monitor and triggers.** Price provider interface, tick storage, the trigger rule, cooldown. Done when a replay of historical ticks produces sensible triggers and a plain "gold moved X%" email in dry-run.
3. **News collector.** Port the robots-aware RSS fetcher and feed health from the smoke test. Start with the feeds that survived it. Done when new items are stored, deduped and tagged, and health shows alive, dead and unreachable correctly.
4. **Context assembler.** Build the context pack for a trigger. Done when a pack for a past move contains the right headlines, events and prices and stays under the token cap.
5. **Analyst and verifier.** The two prompts, strict JSON parsing, one retry, the fallback to a plain alert. Done when replayed past moves give verified drafts and rejected ones are rejected for the right reasons.
6. **Mailer and templates.** Alert, brief and health emails; rate limits and cooldowns; Gmail send. Done when a dry-run email reads well on a phone, then one real send.
7. **Structured data pollers, one at a time.** EIA first, then COMEX stocks, COT, LME stocks, the FRED calendar. Each must pass a fetch test from the target host before it is added to the context pack.
8. **Briefs and heartbeat.** Scheduled jobs, quiet-day summaries, health emails.
9. **Evaluation harness.** The metrics in the evaluation section, then the 14-day dry run.

**After the evaluation: market state.** A small memory layer is planned but not built in v1, because it would sit on top of explanations that have not been validated yet. Constraints for when it is built: the logs stay the source of truth; the state is rebuilt from recent verified analyses and data, not edited from its own previous version; numbers in it are computed in code; each theme carries evidence ids, a first-seen date, a last-confirmed date and an expiry, and drops out unless reconfirmed; the analyst sees it as dated background and may not cite it as evidence.

**Extension points (the tool is meant to grow)**

- A new instrument is a config block plus a price symbol.
- A new feed is one config line; a new structured source is one poller that writes observations.
- A new output channel (Telegram, for example) is a second mailer that reads the same analyses.
- Paid sources later plug in as pollers or feeds with the same interface.

## Open decisions and risks

Seven decisions are still open and block or shape the build. The risks below are the ones most likely to make the output less useful than it looks.

**Decisions needed**

- [ ] **Price provider.** Decided: Zerodha Kite Connect (paid). Still to confirm: the exact MCX contract symbols and the continuous front-month rollover rule, and how session breaks and weekends appear in the minute bars.
- [ ] **Run host.** Which always-on machine runs it. The smoke test result depends on that host's network.
- [ ] **LLM models and budget.** Which analyst and verifier models, and the daily spend cap.
- [ ] **Brief times and recipients' preferences.** The 08:30 and 22:00 IST defaults are assumptions.
- [ ] **Trigger thresholds.** Accept the starting floors or calibrate on price history first.
- [ ] **Crude inventory route.** EIA's open data API with a free key, rather than the blocked RSS path. Confirm it before building the poller.
- [ ] **Feedback capture.** How recipients mark an email useful or not (reply keyword, a link, or a weekly review).

**Risks**

- **Free news is late.** Most headlines arrive after the market has moved, so many analyses will say the news may be a consequence. That is honest, but it limits how useful the explanations are.
- **Copper and silver are thinly covered.** No dedicated copper feed survived the smoke test. Expect more "no clear driver" results for copper.
- **No consensus forecasts.** The market moves on surprise against expectations, and free sources do not carry the expectation. The tool can say a release happened but not whether it surprised.
- **Exchange files may not be scriptable.** CME and LME stock reports are published daily, but automated fetching from the target host is untested. CME returned 403 to the RSS requests in the smoke test.
- **Verifier leniency.** An LLM checking an LLM can wave through plausible claims. Spot-check passed drafts by hand during the dry run.
- **Deliverability.** A new Gmail sender writing to Yahoo can land in spam. Mark the first emails as not spam and check the folder.
- **Source terms.** Some sources disallow automated access in robots.txt or restrict redistribution. Treat robots.txt as binding and re-check it periodically.
- **Unvalidated thresholds and lateness figures.** Both are estimates until the dry run produces data.
