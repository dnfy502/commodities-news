# News collector

Phase 3 implementation: robots-aware RSS/RDF/Atom collection, tagging, dedupe
and feed health.  The code lives in `src/commodities/news/` and the provider
contract implementation in `src/commodities/providers/news.py`.

No article page is ever fetched.  The only network targets are the configured
feed URLs and each origin's `robots.txt`.

## 1. Pipeline

`run_news_collector(config, conn, *, now, dry_run=False, logger=None,
fetcher=None)` does one pass over every **enabled** feed:

1. mirror the configured feed list into `feeds` (`db.sync_feeds`, skipped in
   dry-run);
2. determine whether this is the feed's first poll (`items` count == 0);
3. check robots.txt (`news/robots.py`);
4. conditional GET with `If-None-Match` / `If-Modified-Since` from a sidecar
   cache (`var/cache/news/`), then fetch with the browser User-Agent,
   25-second timeout, three attempts with backoff, and `Retry-After` support;
5. parse RSS 2.0, RSS 1.0/RDF or Atom (`news/rss.py`);
6. tag each item (`news/tagging.py`);
7. dedupe by guid, link hash and title window (`news/dedupe.py`);
8. insert accepted items with `db.insert_item` (UNIQUE guid/link_hash);
9. update feed health with `db.update_feed_health` on **every** poll;
10. return a `NewsCollectorResult` with counts, per-feed summaries and errors.

A single feed failure is caught, recorded and does not stop the others.  Feed
fetches run in a thread pool of at most four workers; database writes happen
on the calling thread.  Same-host requests are serialised by a one-second
politeness gate, including robots.txt requests.

### Backlog rule

On a feed's first poll (no prior items), an item is stored with
`is_backlog=1` when:

* it has no parseable date (freshness cannot be proven), or
* its `pub_utc` is older than `limits.backlog_max_age_hours` (default 3h).

Items within the window are stored normally.  Every item on later polls is
stored with `is_backlog=0`, even if it is old.  Context assembly must filter
`is_backlog = 0`; lag metrics must do the same.

### Idempotence and dry-run

Re-running with the same `now` inserts nothing new: GUID/link uniqueness and
the title window catch both database and same-run duplicates.  `dry_run=True`
performs fetch/parse/tag/dedupe but writes no items, no health and no
conditional-GET cache; the result reports would-be counts.

## 2. Robots policy (RFC 9309)

`news/robots.py`:

* supports `*` wildcards and a trailing `$` anchor;
* the longest matching pattern wins; `Allow` beats `Disallow` on a tie;
* selects the most specific matching `User-agent` group, merges groups with
  the same specificity, and falls back to `*`;
* `2xx` parses rules; `4xx` means *unavailable* and allows;
* `5xx` and network failure mean *unreachable* and temporarily disallow
  (RFC 9309 §2.3.1.3); those decisions are **not** cached;
* follows up to five robots.txt redirects, same authority or cross-authority;
* fetches with the browser User-Agent and a 10-second timeout;
* caches one decision per host for 24 hours as JSON under
  `var/cache/robots/` (configurable through the collector's `cache_dir`).

`RobotsCache.check_allowed(url)` returns `(allowed, reason, robots_url)`.
`RobotsCache.check(url)` returns a `RobotsDecision` with the HTTP status and a
`cached` flag.  An invalid/non-http URL is a disallow with an explanatory
reason.

The robots cache is written by live collection; dry-run keeps it in memory for
the duration of the run only, and ``--check`` deliberately writes nothing.

## 3. Parsing

`parse_feed(data, max_items=200)` returns a `ParsedFeed`:

* formats: `rss` (RSS 2.0), `rdf` (RSS 1.0/RDF), `atom`;
* fields: `guid`/`id` (plus `rdf:about`), link (Atom prefers
  `rel="alternate"`), title, description/summary/content and
  `content:encoded`, `pubDate`/`published`/`updated`/`dc:date`, author;
* HTML tags and `script`/`style` are stripped; entities are unescaped twice
  for double-encoded bodies; whitespace is collapsed; **full text is kept**
  (no storage truncation);
* dates use RFC 822 (`email.utils`), ISO 8601 with `Z`/offsets, then common
  `strftime` fallbacks; a missing/unparseable date is `None` and counted as
  undated;
* malformed items (for example, no title) are skipped individually and listed
  in diagnostics; the rest of the feed still parses;
* at most 200 items are returned; `diagnostics.capped` records truncation.

A non-XML body, an empty body, or a non-RSS/RDF/Atom root raises
`FeedParseError`, which the collector maps to `dead`.

## 4. Tagging

`Tagger(instruments).tag(title, description)` returns:

```python
TagResult(
    commodities=("gold", "silver"),
    themes=("fed", "dollar"),
    matches=(("gold", "gold"), ("silver", "silver"), ("dollar", "dollar*")),
)
```

* Word-boundary, case-insensitive matching; trailing `*` in a seed term means a
  prefix stem (`inventor*` matches inventory/inventories).
* Seed lists are adapted from phase 1 (`COMMODITY_KEYWORDS`,
  `THEME_KEYWORDS`), with configured instrument names, display names and
  aliases added.
* Commodity order is config order (then the seed order); theme order is fixed:
  `fed`, `dollar`, `china`, `opec`, `geopolitics`, `inventories`.
* Known exclusions: `palm oil`, `olive oil`, `essential oil`, `hair oil`,
  `cooking oil`, `mustard oil`, `edible oil`, `oilseed` do not tag crude;
  bare `build` was removed from inventories (only phrases such as
  `crude build` match); `draw` is suppressed in `draw attention`, `draw up`,
  `draw on`, `draw from`; `refinery` in a tungsten/alumina/nickel/etc. context
  is not crude.
* Incidental geography: Russia/Ukraine/Israel/Iran/Middle East tag geopolitics
  only with a conflict/disruption cue; China/Chinese/Beijing tag `china` only
  in the title (PBOC/yuan/stimulus/property crisis may match the body); Saudi
  tags OPEC only in an oil context.
* `matches` is the debugging view of exactly which keywords fired, and is
  deterministic.

## 5. Dedupe

`Deduper(conn, window_hours=36.0, jaccard_threshold=0.9)` checks:

1. exact `guid` (global);
2. `models.hash_link(link)` (global, ignores scheme/host case, fragments and a
   trailing slash);
3. exact normalised title (`models.normalise_title`) inside the window;
4. token-set Jaccard >= 0.9 inside the window as a near-duplicate fallback.

The window is measured against the item's `pub_utc`; undated items use
`first_seen_utc`.  A `DedupeDecision` carries `reason` (`"guid"`, `"link"` or
`"title"`) plus the existing row id where known.  Accepted items are
remembered for the rest of the run so a duplicate inside one feed's batch is
also skipped.

The 0.9 threshold is intentionally high: headlines sharing only a generic word
(`Gold gains ...` vs `Silver gains ...`) stay separate.  This is documented
behaviour, not a fuzzy clustering model.

## 6. Health semantics

`classify_verdict` returns exactly one of:

| verdict | meaning |
|---|---|
| `alive` | parsed, >= 1 item, newest dated item <= 7 days old (or undated) |
| `stale` | parsed, but newest dated item > 7 days old |
| `blocked` | robots.txt disallowed, or HTTP 401/403/429/451 |
| `dead` | HTTP 404/410, non-XML/non-feed body, or parsed with 0 usable items |
| `unreachable` | no HTTP response (DNS/timeout/TLS/connection), or 5xx after retries |

`unreachable` is never collapsed into `dead`: a local DNS failure says nothing
about the feed.  A 5xx is temporary and therefore `unreachable`, not `dead`.
`update_feed_health` records the verdict, HTTP status, checked time, newest
item and error on every poll; `newest_item_utc` is the max of the new feed and
the stored archive so a failed poll does not erase freshness.

`feeds_stale_since(conn, hours=24)` is the heartbeat query.  It returns enabled
feeds whose newest signal (health mirror, `items.pub_utc`, or
`items.first_seen_utc`) is older than the cutoff, plus feeds with no items at
all.  It does not send email.

## 7. Failure modes and responses

| failure | stored verdict | collector response |
|---|---|---|
| robots disallows the feed path | `blocked` | no feed request; error records the pattern |
| robots 5xx / network failure | `blocked` | temporary disallow; not cached |
| HTTP 401/403/429/451 | `blocked` | no parse; `Retry-After` honoured on 429 |
| HTTP 404/410 | `dead` | no retry |
| HTTP 5xx | `unreachable` | three attempts, then temporary failure |
| DNS/timeout/TLS/connection | `unreachable` | three attempts with backoff |
| non-XML HTML/WAF page | `dead` | parse error recorded |
| valid XML with 0 items | `dead` | error recorded |
| newest item > 7 days | `stale` | item still stored; heartbeat alert candidate |
| one feed raises unexpectedly | `unreachable` | exception recorded; other feeds continue |

A 429/503 whose `Retry-After` exceeds 30 seconds is not retried inside the
cycle; it is recorded and the next cycle tries again.

## 8. Commands

```bash
# Live-poll one configured feed. Prints JSON and never writes a database.
python3 -m commodities.news --check --feed fed_monetary

# Offline end-to-end over every fixtures/news/*.xml file.
python3 -m commodities.news --replay fixtures/news --write /tmp/newscheck.db

# Same, pinned clock and machine-readable output.
python3 -m commodities.news --replay fixtures/news --write /tmp/newscheck.db \
  --now 2026-11-18T04:00:00Z --json

# Per-feed last status, HTTP status, newest-item age and the stale list.
python3 -m commodities.news --health --db /tmp/newscheck.db
python3 -m commodities.news --health --db /tmp/newscheck.db --json
```

`--check` exits 0 for `alive`/`stale`, 1 for `blocked`/`dead`/`unreachable`,
and 2 for a bad config/arguments.  `--replay` is fully offline: fixture hosts
are `fixturesN.invalid` and a local fake fetcher serves the XML; robots.txt is
a synthetic 404 (which means allow).  `--health` needs an initialized database
and exits 2 if it is missing.

## 9. Public API

```python
# src/commodities/news/collector.py
def run_news_collector(
    config: AppConfig,
    conn: sqlite3.Connection,
    *,
    now: datetime | str,
    dry_run: bool = False,
    logger: object | None = None,
    fetcher: Callable[..., HttpResponse] | None = None,
    cache_dir: str | Path | None = None,
    limiter: HostRateLimiter | None = None,
    retry_sleep: Callable[[float], None] | None = None,
) -> NewsCollectorResult: ...
```

`NewsCollectorResult` fields: `started_utc`, `finished_utc`, `dry_run`,
`feeds_enabled`, `feeds_polled`, `items_parsed`, `items_new`,
`items_duplicate`, `items_backlog`, `items_undated`, `health` (dict with all
five verdict keys), `duplicates_by_reason` (`guid`/`link`/`title`), `feeds`
(tuple of `FeedPollSummary`) and `errors`.  Helpers: `counts()`, `to_dict()`,
`summary()`.

`FeedPollSummary` fields: `feed_name`, `status`, `http_status`, `items_parsed`,
`items_new`, `items_duplicate`, `items_backlog`, `items_undated`,
`newest_item_utc`, `robots_allowed`, `robots_reason`, `error`, `notes`,
`first_poll`, `not_modified`.

```python
# src/commodities/providers/news.py
class RssNewsProvider:
    name = "rss"
    def __init__(self, *, cache_dir=..., fetcher=None, limiter=None,
                 robots=None, user_agent=..., retry_sleep=None): ...
    def fetch_feed(self, feed: FeedConfig, *, now=None,
                   timeout_seconds=25.0) -> FeedPollResult: ...
```

`FeedPollResult` is unchanged: `feed_name`, `status`, `fetched_at`,
`http_status`, `items`, `robots_allowed`, `error`, `newest_item_utc`, `notes`.
The provider does no database access and does not tag.

## 10. Integration notes

* **Cycle hook.** Replace the phase-3 body of
  `jobs/cycle.py::hook_news_collector` with a call to
  `run_news_collector(ctx.config, ctx.conn, now=ctx.now,
  dry_run=ctx.dry_run, logger=ctx.logger)` and map `result.counts()` into
  `StepResult.completed(...)`.  No other cycle change is needed.
* **Schema.** No schema migration is required.  The collector uses the existing
  `feeds` health columns and `items` (`guid`, `link_hash`, `title_norm`,
  `is_backlog`).  Conditional-GET state has no columns, so it lives in
  `var/cache/news/*.json`; robots state lives in `var/cache/robots/*.json`.
* **Config.** No new required keys.  Existing keys used:
  `limits.backlog_max_age_hours`, `limits.feed_stale_alert_hours`,
  `instruments.*.aliases`.  The title window (36h), retry policy and robots
  TTL (24h) are documented constants in `news/dedupe.py` / `news/robots.py`.
* **Context assembly.** Read only `items.is_backlog = 0`.  Backlog items are
  retained for audit and re-tagging but must not enter context packs or lag
  metrics.
* **Heartbeat.** Call `feeds_stale_since(conn, config.limits.feed_stale_alert_hours,
  now=now)`; rendering/sending belongs to the heartbeat component.

## 11. Deliberate decisions and ambiguities

* **5xx verdict.** The spec lists `dead` only for 404/410/non-XML/0 items and
  `unreachable` for local network failure.  A persistent 5xx is neither proof
  of death nor a local network failure, so it is recorded as `unreachable`
  (temporary) rather than `dead`.
* **Undated first-poll items** are marked backlog because freshness cannot be
  proven; later polls store undated items normally.
* **Robots network failure** is a temporary disallow per RFC 9309, so the feed
  verdict is `blocked`, not `unreachable`.  This is the RFC-required behaviour
  even though the underlying cause is a network failure.
* **Title dedupe** uses the item's publish time, not "now", so replay of a
  historical batch behaves like the original poll.  The 36h window and 0.9
  Jaccard threshold are code constants; making them config keys would require a
  config change owned by another agent.
* **Feed-level `commodities` hints** are parsed by the foundation config but
  are not used as overrides; tagging is always content-based.  A feed-level
  hint would cause every item from a specialised feed to carry the tag.
* **Description precedence** is `content:encoded` first, then (Atom)
  `content`/`summary`, (RSS/RDF) `description`/`summary`/`content`.  This keeps
  the fullest text the feed offers.
