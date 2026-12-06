# Proposed changes — commodities-news

_Design changes that are **not** implemented. Each entry records the current behaviour, the
behaviour wanted, and what an implementation would touch. Nothing here is a commitment and no
code has been changed for it._

---

## Proposed change: shared, incrementally-updated news memory (2026-11-20)

**Why.** Today every explanation starts from zero. The analyst sees a ~4-hour slice of the `items`
table, the latest value of a few structured series, events near the move and other instruments'
moves over the same window — and nothing else. News that arrived days or weeks earlier and is still
driving the market (a mine strike, an OPEC decision, a tariff, a drought) is in the database but can
never reach the prompt. The user wants a shared memory, updated article-by-article, organised per
commodity × driver (supply, demand, policy, weather, geopolitics), with dates, used as *dated
background* when explaining a move.

This is also what `docs/SPEC.md:374` already anticipated: "a small memory layer is planned but not
built in v1 … each theme carries evidence ids, a first-seen date, a last-confirmed date and an
expiry, and drops out unless reconfirmed; the analyst sees it as dated background and may not cite
it as evidence."

### Current behaviour

**One closed context pack per analysis, and that is the whole input.**

- `src/commodities/jobs/cycle.py:1185-1194` calls `run_analysis(pack, ...)`; the pack is the only
  analysis input.
- `src/commodities/models.py:499-506` — `ContextPack` has exactly `trigger`, `prices`, `items`,
  `data`, `events`. No history, background or notes field exists.
- `src/commodities/llm/prompts.py:3-4` — "Both calls see only the context pack… Nothing from the
  config, environment, database or wall clock is added, so a prompt can be replayed byte-for-byte
  from the stored pack."
- `src/commodities/llm/prompts.py:21-23` — "using ONLY the context pack provided… No outside
  knowledge for facts."

**The news window is ~4 hours.**

- `src/commodities/context/ranking.py:66-77` — `[move_start - news_lookback_hours,
  move_end + context_lookahead_minutes]`, inclusive.
- `config/config.yaml:460-461` — `news_lookback_hours: 3`, `context_lookahead_minutes: 30`
  (defaults also at `src/commodities/config.py:211-213`).
- The move is a 30-minute return (`src/commodities/prices/triggers.py:346-352`; event window
  `src/commodities/jobs/cycle.py:544`), so the horizon is ~3.5–4 h.
- `src/commodities/context/ranking.py:107-117` loads the whole `items` table with no time predicate
  and filters in Python at `:124`; `:149` keeps the top 25 (`config/config.yaml:462`), Fed items
  force-included at `:152-167`.

**Retrieval is recency + exact commodity slug only.**

- Ranking key `src/commodities/context/ranking.py:80-87`: commodity-tag match, then newest, then
  item id.
- `themes` is read into `HeadlineCandidate` (`ranking.py:140`) but **never used** for filtering or
  ranking.
- No embeddings, no FTS table, no entity index: the whole schema is `src/commodities/schema.sql`
  (11 tables), and the only runtime dependency is PyYAML (`pyproject.toml:8-10`).

**The store persists articles but nothing derived from them.**

- `src/commodities/schema.sql:33-56` — `items` with `commodities` and `themes` JSON columns, indices
  on `pub_utc`, `first_seen_utc`, `is_backlog`, `title_norm`.
- Tagging happens once at insert: `src/commodities/news/collector.py:450`; the vocabulary is 4
  commodities + 6 themes (`src/commodities/news/tagging.py:24-25`): `fed, dollar, china, opec,
  geopolitics, inventories`. No supply/demand/policy/weather split.
- Facts are immutable: `BEFORE UPDATE` / `BEFORE DELETE` triggers abort changes to `items`,
  `price_ticks`, `observations`, `analyses` (`schema.sql:180-228`), so any memory must be a separate
  derived table.
- Backlog rows are always excluded (`ranking.py:114`); backlog is set only on a feed's first poll
  for items older than `backlog_max_age_hours` (3 h) or undated
  (`src/commodities/news/collector.py:422-430`, `:506`, `:603-607`).

**Past analyses are write-only.**

- `src/commodities/jobs/cycle.py:1069-1097` stores the full pack + analyst/verifier JSON in
  `analyses` (`schema.sql:122-147`).
- Nothing reads them back at analysis time. The only readers are the brief over
  `[previous brief, now]` (`src/commodities/jobs/brief.py:720-750`, output-only) and
  eval/replay (`src/commodities/cli.py:845`, `src/commodities/eval/`).

**Observed in production** (`var/commodities.db`, 2026-11-20): 1,957 items spanning 2025-12-16 →
2026-11-20; analysis #17 (crude, move 08:10–08:40Z) received 25 items published 05:19–08:24Z. 82%
of stored items have no commodity tag and 70% no theme tag, so the label set is sparse as well as
coarse.

**Consequence.** A move today cannot be linked to news from days earlier: the window drops it
(`ranking.py:124`), the prompt forbids outside facts (`prompts.py:21-23`), the verifier fails
uncited claims (`prompts.py:33-39`), and there is no pack field to carry it (`models.py:499-506`).

### Desired behaviour

- A **shared, per-(commodity, driver) memory** that is **incrementally updated** by each new article
  as it is collected — no batch rebuild required, no LLM call.
- Drivers at least: `supply`, `demand`, `policy`, `weather`, `geopolitics` (keep `inventories` and
  `positioning` as optional extras; `fed`/`dollar`/`china` remain themes).
- Each memory entry carries: driver, first-seen date, last-confirmed date, an evidence list of
  item ids, a code-computed strength/count, and an expiry that drops entries not reconfirmed.
- When explaining a move, the analyst receives these entries as **dated background** in addition to
  the fresh pack: "Since 2026-11-02, copper: supply — strike at <site> (3 reports, last 2026-11-18)."
  Background may shape the hypothesis but may **not** be cited as evidence; facts still need `H…`
  (headline), `D…` (data) or `E…` (event) ids.
- The memory is shared by all runs and all four commodities through the same SQLite database, and a
  memory snapshot is stored inside the pack so `replay` reproduces the exact prompt.

### Implementation sketch

1. **Driver vocabulary — `src/commodities/news/tagging.py`, `keywords.py`.**
   Add `DRIVER_ORDER = ("supply", "demand", "policy", "weather", "geopolitics")` and a keyword table
   in the same style as `THEME_ORDER` / `COMMODITY_KEYWORDS` (`tagging.py:24-25`, `:390-404`); add a
   `drivers` field to `TagResult`. Keep `THEME_ORDER` unchanged so existing rows, serialisation order
   and tests stay valid.

2. **Schema v5 — `src/commodities/schema.sql`, `src/commodities/db.py`.**
   New tables:
   - `item_drivers(id, item_id REFERENCES items(id), instrument TEXT, driver TEXT, matched_term TEXT, created_at)` with `UNIQUE(item_id, instrument, driver)` and an `(instrument, driver)` index — insert-only, so the append-only rule on `items` holds;
   - `driver_state(id, instrument, driver, first_seen_utc, last_confirmed_utc, last_item_id, item_count, strength, summary, expires_utc, created_at)` with `UNIQUE(instrument, driver)` — the one **mutable** table, documented as derived state like `feeds`/`events` (`schema.sql:19-31`, `:86-97`);
   - `driver_state_evidence(state_id, item_id, added_utc)` — the evidence ids required by `docs/SPEC.md:374`.
   Bump `SCHEMA_VERSION` (`db.py:36`) to 5 and add `_migrate_v4_to_v5` following the
   `_migrate_v3_to_v4` pattern (`db.py:242-267`), chained in `migrate()` (`db.py:291-306`). Note
   `ALTER TABLE … ADD COLUMN` for `items.driver_tags` is unnecessary: a link table is safer because
   existing rows cannot be `UPDATE`d.

3. **Incremental updater — new `src/commodities/memory/store.py`.**
   `update_driver_state(conn, config, *, now)` reads `items.id > cursor` (cursor in `schema_meta`
   via the existing `db.set_meta`, `db.py:136-151`), skips `is_backlog = 1`, maps each item to
   `(instrument, driver)` from the tagger, and per pair upserts `driver_state`:
   `first_seen = min`, `last_confirmed = max`, `item_count += 1`, code-computed `strength`,
   `expires_utc = last_confirmed + limits.memory_expiry_days`, plus one evidence row (keep the last
   N). One transaction, cursor advanced only on success, so a re-run is a no-op. Pure code, no LLM,
   no network — this is the "incrementally updated by each new article" part.

4. **Wire it into the cycle — `src/commodities/jobs/cycle.py`.**
   New `hook_memory_update(ctx)` placed between `hook_news_collector` (`cycle.py:268`) and
   `hook_context_assembler` (`cycle.py:807`), added to the ordered hook list; returns a
   `StepResult` with per-driver counts; no writes under `dry_run`.

5. **Retrieval — new `src/commodities/memory/retrieve.py`.**
   `select_background(conn, *, instrument, window_start_utc, window_end_utc, now, config)` returns
   notes for this instrument whose `[first_seen_utc, expires_utc]` covers the move start (a stale
   driver can still explain today) ordered by `(strength, last_confirmed_utc)`; capped by
   `memory_max_notes` / `memory_token_cap`. No similarity search: deterministic, testable, replayable.

6. **Pack and prompts — `src/commodities/models.py`, `src/commodities/context/assembler.py`,
   `src/commodities/llm/prompts.py`.**
   Add `ContextBackground(id, driver, first_seen_utc, last_confirmed_utc, summary, evidence)` and
   `ContextPack.background: tuple[ContextBackground, ...] = ()` (`models.py:499-506`), keeping the
   id-uniqueness check (`models.py:508-510`) with an `M1…Mn` prefix. Build it in
   `build_context_pack` (`assembler.py:190-274`) and budget it separately: `fit_to_token_cap`
   (`assembler.py:73-138`) currently drops only headlines, so trim background notes first or reserve
   a fixed slice (~800 tokens) of the 6000 (`config/config.yaml:456`). In `prompts.py:117-129` add a
   "BACKGROUND (dated, not evidence)" block with the rule: use for hypotheses and phrase as "since
   <date>", never cite an `M` id in `cites`, facts still need `H/D/E`. Mirror the rule in the
   verifier prompt (`prompts.py:33-39`) so it fails background-as-evidence but not background use.

7. **Config — `src/commodities/config.py` (`Limits`), `config/config.yaml`.**
   `memory_enabled`, `memory_expiry_days` (21), `memory_max_notes` (8), `memory_token_cap` (800),
   `memory_evidence_per_note` (10), `memory_min_items` (2); parse them beside the existing
   `news_lookback_hours` / `max_headlines` calls (`config.py:716-721`) and document them in the
   `limits:` block (`config/config.yaml:455-467`).

8. **Backfill — `src/commodities/cli.py`.**
   `commodities memory rebuild --db … --since 2025-12-16` derives `item_drivers` + `driver_state`
   from the ~1,957 existing rows (11 months) without touching `items`; `commodities memory show
   --instrument gold` prints one commodity's live notes. Add a `memory` check to `doctor`.

9. **Evaluation — `src/commodities/eval/lateness.py`, `src/commodities/eval/quality.py`.**
   Add "lagged-driver coverage": share of verified analyses whose winning driver has
   `first_seen_utc < move_start - news_lookback_hours`. If it stays near zero, the memory is not
   earning its keep and should be dropped. This is the metric that answers the original complaint.

10. **Tests and docs.**
    `tests/test_memory_store.py` (incremental, idempotent, expiry, no raw-row writes),
    `tests/test_memory_retrieval.py` (per-instrument isolation, window overlap, caps),
    `tests/test_db.py` (v4→v5 migration), `tests/test_llm_prompts.py` (background block present, M
    ids not citable), `tests/test_context_assembler.py` (unique ids, token budget). Update
    `docs/CONTEXT.md` (pack contents/window), `docs/NEWS.md` (post-insert memory step) and the data
    model table in `docs/ARCHITECTURE.md:84-102`.

### Constraints this must respect

- `items`, `price_ticks`, `observations`, `analyses` stay append-only (`schema.sql:180-228`):
  memory is a separate mutable derived layer; never edit raw rows.
- Prompts must stay byte-replayable from `analyses.context_json` (`prompts.py:3-4`,
  `src/commodities/cli.py:845`), so the background snapshot must live **inside** the pack, not be
  read live at replay time.
- Token budget is 6000 with 25 headlines (`config/config.yaml:456-462`); background needs its own
  reservation.
- Stdlib + PyYAML only (`pyproject.toml:8-10`); no embeddings, no vector service, no new network.
- Every number in a note (counts, dates) is computed in code, never written by the model
  (`docs/SPEC.md:374`).

### Alternatives considered

- **Vector store / embeddings.** Rejected for now: a new dependency, non-deterministic retrieval,
  and it would break byte-for-byte prompt replay. The store is ~2k items with a handful of labels
  (`tagging.py:24-25`); label + recency retrieval is enough today. Revisit above ~50k items or if
  article bodies are ever stored.
- **LLM-written rolling summaries.** Rejected for v1: cost against the $5/day cap
  (`config/config.yaml:458`) and not reproducible offline. A later phase can add a stored summary
  field written by a background job, under the same evidence-id rule.
- **SQLite FTS5 only.** Useful for "find past items mentioning X", but it cannot express
  first-seen / last-confirmed / expiry, which is the core of the desired memory.

### Acceptance checks

1. A new article produces an `item_drivers` row and an updated `driver_state` row on the next
   cycle, for the right `(instrument, driver)`; `items` is unchanged.
2. Re-running the cycle with the same `now` changes nothing (idempotent, cursor-based).
3. An analysis with no news inside ±4 h still receives background notes, and its `cites` contain
   only `H/D/E` ids.
4. `commodities replay <id>` reproduces the identical pack, background included.
5. A driver not reconfirmed for `memory_expiry_days` disappears from retrieval.
6. `python3 -m unittest discover -s tests` and `./scripts/dev_check.sh` stay green; existing packs
   without background still parse (`background` defaults to `()`).
