# Context assembler (phase 4)

Plain code, no LLM, no network, no writes. One call builds one bounded,
citable context pack from the SQLite store. The analyst and verifier receive
only that pack.

```
src/commodities/context/
  ranking.py     headlines: window, backlog, Fed override, ranking
  data.py        observations: relevance map, latest value + change
  events.py      calendar rows: window + six-hour recall, just-passed/upcoming
  prices.py      other-instrument returns from price_ticks
  assembler.py   build_context_pack, ids, token cap, AssembledContext
  __main__.py    offline CLI and fixture seeder
```

## Public API

```python
from commodities.context import build_context_pack, AssembledContext

assembled = build_context_pack(conn, trigger, config=config, now=now, logger=None)
assembled.pack                 # models.ContextPack
assembled.tokens_estimated     # int, conservative estimate of pack.to_json()
assembled.headlines_considered # headlines selected by ranking, before token cap
assembled.headlines_included   # headlines left in the pack
assembled.items_dropped        # considered - included
assembled.warnings             # tuple of actionable warnings
assembled.to_dict()            # {"pack": ..., "tokens_estimated": ..., ...}
```

`trigger` may be:

- `commodities.models.Trigger`;
- `commodities.models.ContextTrigger`;
- a mapping with `instrument`, `return_pct` (or `move_pct`) and a window in
  one of these shapes:
  - `window_utc: ["2026-...Z", "2026-...Z"]`
  - `window: {"start": "...", "end": "..."}` (or `start_utc`/`end_utc`)
  - `window_start_utc` + `window_end_utc`

`now` pins event classification and the observation cut-off. It accepts a UTC
ISO string, an aware datetime or `None` (real clock). Replays should always
pass the analysis time explicitly.

The assembler only runs `SELECT`s. It does not touch `triggers`, `analyses`,
`run_log`, feeds, files or the network.

## Inputs

| Table | Used for |
|---|---|
| `items` + `feeds` | headlines, tag match, feed role/name, backlog flag |
| `observations` | latest structured value, previous value, unit, source |
| `events` | scheduled and just-passed calendar events |
| `price_ticks` | other instruments' returns |
| `config.limits` | lookback, lookahead, headline cap, token cap |
| `config.instruments` | instrument universe and trading sessions |

## Headline selection (`ranking.py`)

**Window.** The news window is inclusive:

```
window_start = move_start - limits.news_lookback_hours hours      (default 3)
window_end   = move_end   + limits.context_lookahead_minutes min  (default 30)
```

The move's own window is inside that range, so the pack can contain items
published after the move started; the analyst is told to treat those as
possible consequences, not causes.

**Time source.** An item is timed by `pub_utc` when present. If `pub_utc` is
NULL, `first_seen_utc` is used and the item is flagged undated. The assembler
puts this marker at the start of the item text:

```
[undated: no publish time; using first-seen time 2026-11-10T05:22:00Z]
```

`ContextItem.pub_utc` must be a datetime, so it carries the first-seen time in
that case.

**Backlog.** `items.is_backlog = 1` is always excluded, including official
feeds.

**Ranking.** Ascending sort key:

1. commodity tag match for the trigger instrument (`0` before `1`);
2. newer effective time first;
3. lower item id;
4. feed name.

Tags come from `items.commodities`, a JSON list written by the phase-1 tagger.
Only the trigger instrument slug is an exact match; other commodity tags do
not count for this pack.

**Cap and the Fed override.** At most `limits.max_headlines` (default 25)
items are selected. Every item from an **official Fed feed** (feed `role =
official` and feed name beginning `fed_`) inside the window is always included.
If that pushes the selection over the cap, the lowest-ranked non-Fed items are
removed. If Fed items alone exceed the cap, the pack contains all of them and
`warnings` says the headline cap was exceeded; it is impossible to satisfy
both rules otherwise.

## Structured data (`data.py`)

For each relevant **series** that has rows, the newest observation by
`as_of_utc` (ties: published time, then row id) is returned, plus the
arithmetic change from the previous observation with an earlier `as_of_utc`.
A series with one row has `change = null`. Rows with `as_of_utc > now` are
ignored. A configured series with no rows is omitted; the assembler never
invents one.

Relevance map (case/punctuation normalised):

| Series or source | Instruments |
|---|---|
| source `eia`, series `eia_*`, or a series containing crude/WTI/Brent | `crude` |
| `comex_gold*`, `comex_silver*`, `comex_copper*` | the named metal |
| source `cme`/`comex` with exactly one metal token in the series | that metal |
| `lme_copper*`, or source `lme` with `copper` in the series | `copper` |
| `cot_<instrument>*` | that instrument (configured instruments plus gold, silver, copper, crude) |
| source `fred`/`fomc`/`fed`, or series `fred*`/`fomc*` | `gold` and `silver` directly, every instrument indirectly |
| `usd_inr*` | every instrument (MCX prices are quoted in rupees) |
| anything else | excluded |

Direct matches sort before indirect (`*`) matches; ties sort by series name.
`source` is copied from the observation, or `"unknown"` when empty.

## Events (`events.py`)

The assembler does not fetch a calendar. It reads rows already written by the
FRED/event poller.

Included when relevant to the instrument and either:

- scheduled inside the same lookback/lookahead news window; or
- scheduled in the **last six hours before `now`** (late analyses still see a
  driver that has just gone by).

Relevance: `events.instruments` contains the instrument or `all`. An empty
list is treated as market-wide context (FOMC-style); a cancelled event is
excluded. Events are ordered by scheduled time then row id.

`ContextEvent` has no status field, so the phase is encoded in `kind`:

```
"fomc:just_passed"   scheduled_utc <= now
"release:upcoming"   scheduled_utc >  now
```

`select_events(...)` also exposes the same classification as
`SelectedEvent.phase`.

## Other-instrument prices (`prices.py`)

For each configured/enabled instrument other than the trigger, the return uses
the trigger's own window and is computed from `price_ticks` only.

- Ticks are grouped by `(instrument, source)`. A source such as
  `kite:GOLD25DECFUT` identifies one contract; different sources are never
  mixed, so a roll produces no return rather than a false jump.
- A baseline tick must be at or before the window start and within
  `boundary_tolerance_seconds` (default 300, i.e. five minutes). A later
  endpoint tick must be at or before the window end and within the same
  tolerance of the end. Both must fall in one trading session from the
  instrument's configured session (overnight sessions supported).
- If no single source/session can form both ends, the instrument is omitted.
  This covers a roll, a gap, a stale quote, a weekend and a session break.
- If several sources are valid, the one with the smallest boundary gap wins;
  ties break on source name. Output is sorted by instrument.
- The trigger instrument is never recomputed here. Its move is passed through
  from the trigger, even if the database has ticks from another source.

If the config has no other enabled instrument, the selector falls back to the
four product commodities found in `price_ticks` (gold, silver, copper, crude)
so small replays still get peer context. `usd_inr` and unknown slugs are not
treated as commodities.

## Token cap (`assembler.py`)

The estimator is tokenizer-free and conservative:

```python
tokens = ceil(len(pack.to_json()) / 3.5)
```

`pack.to_json()` is the exact JSON sent to the analyst/verifier. No model
tokenizer is imported, so there is no network call and no model dependency.

Order of operations:

1. Build the pack with trigger, prices, data, events and all selected
   headlines.
2. If the estimate is above `limits.context_token_cap` (default 24000), drop
   headlines from the lowest rank upward.
3. Official Fed headlines are protected until no non-Fed headline remains.
   If the cap still cannot be met, Fed headlines are dropped as the last
   resort and a warning is recorded.
4. Trigger, prices, data and events are never truncated. If structured
   content alone exceeds the cap, the pack is returned over budget with a
   warning rather than hiding evidence.
5. Remaining headlines are renumbered `H1..Hn`, so ids stay contiguous and
   unique.

`items_dropped` counts headlines removed by this step:
`headlines_considered - headlines_included`.

## Ids and validity

| Prefix | Contents |
|---|---|
| `H1..Hn` | headlines, ranking order |
| `D1..Dn` | structured data points, direct relevance first |
| `E1..En` | events, scheduled time order |

Prefixes make ids unique across all three groups, and every pack is constructed
through `ContextPack`, so the model's `__post_init__` uniqueness check always
runs. All datetimes are timezone-aware UTC. The pack round-trips through
`ContextPack.to_json()` / `ContextPack.from_json()`.

## Determinism

Given the same DB rows, config and `now`, the pack is byte-stable: every
selection has an explicit ordering and every final tie breaks on a row id or
source name. There are no clock reads when `now` is supplied, no random values
and no network. `ContextPack.to_json()` sorts keys.

## Failure modes

| Situation | Behaviour |
|---|---|
| No headlines in window | empty `items`, valid pack |
| No relevant observations | empty `data`; a configured series without rows is not invented |
| No events in range | empty `events` |
| No usable price source | that instrument is omitted; no `0.00%` placeholder |
| Multiple contracts in the window | each source is considered alone; only a complete source produces a return |
| `pub_utc` NULL | `first_seen_utc` drives the window and text is marked undated |
| Backlog item | always excluded |
| Fed count above headline cap | all Fed included, non-Fed dropped, warning |
| Token cap unreachable without touching structured data | all evidence kept, warning, over-budget estimate reported |
| Invalid trigger/window | `ValueError`/`TypeError`; no partial pack |
| Corrupt timestamp or missing schema | the SQLite/time parsing exception propagates; the caller's run log records the cycle failure |

## Config needs for integration

No new config keys. The assembler reads:

```yaml
limits:
  context_token_cap: 24000
  news_lookback_hours: 3
  context_lookahead_minutes: 30
  max_headlines: 25
instruments:
  gold: { session: { start: "09:00", end: "23:30", timezone: Asia/Kolkata }, ... }
feeds:        # role/name come from the DB mirror written by sync_feeds
```

The cycle hook can be wired without changing the assembler signature:

```python
from commodities.context import build_context_pack

def hook_context_assembler(ctx):
    assembled = build_context_pack(ctx.conn, trigger, config=ctx.config, now=ctx.now, logger=ctx.logger)
    ctx.state.setdefault("context_packs", []).append(assembled)
    return StepResult.completed(
        "context_assembler",
        f"built context ~{assembled.tokens_estimated} tokens",
        {"headlines": assembled.headlines_included, "dropped": assembled.items_dropped},
    )
```

The cycle file itself is owned by another agent and was not edited here.

## Commands

From `/home/dnfy/Desktop/commodities-news`:

```bash
# Offline end-to-end check: seeds a temporary DB from fixtures/context/seed.json
python3 -m commodities.context --fixture

# Build a pack from an existing database
python3 -m commodities.context \
  --db var/commodities.db \
  --instrument gold \
  --move-pct -1.4 \
  --start 2026-11-10T05:00:00Z \
  --end 2026-11-10T05:30:00Z

# Optional pins/overrides
python3 -m commodities.context --db var/commodities.db --instrument gold \
  --move-pct -1.4 --start 2026-11-10T05:00:00Z --end 2026-11-10T05:30:00Z \
  --kind price --now 2026-11-10T05:36:00Z --config config/config.yaml

# Tests (stdlib unittest, no network)
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s tests -p 'test_context_*.py' -v
```

The pack JSON goes to stdout and the one-line statistics summary goes to
stderr, so stdout can be piped into `json.tool` or stored in `analyses`.

`fixtures/context/seed.json` is synthetic; see `fixtures/context/README.md`.
It is never market data and must not be emailed or cited.
