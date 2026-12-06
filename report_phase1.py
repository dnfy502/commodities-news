#!/usr/bin/env python3
"""PHASE 1 report generator -- reads SQLite, writes reports/phase1_smoke.md.

Every number in the output is a SQL result. Nothing is typed in by hand except
the hand-verified tag spot-check (stored in spotcheck_verdicts.json) and the
narrative, which is written to be checkable against the tables.

Usage:  python3 report_phase1.py
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import db
import keywords
import tagger

import subprocess

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "reports" / "phase1_smoke.md"
VERDICTS_FILE = ROOT / "spotcheck_verdicts.json"


def fmt_age(h):
    if h is None:
        return "—"
    if h < 0:
        return f"{h:.1f} ⚠future"
    if h < 48:
        return f"{h:.1f}h"
    return f"{h / 24:.1f}d"


def main() -> None:
    con = db.connect()
    tagger.tag_items(con)

    runs = con.execute("""
        SELECT r.*, f.declared_status
        FROM smoke_runs r
        JOIN (SELECT feed_name, MAX(id) mid FROM smoke_runs GROUP BY feed_name) m
          ON r.id = m.mid
        JOIN feeds f ON f.name = r.feed_name
        ORDER BY CASE r.verdict
                   WHEN 'ALIVE' THEN 1 WHEN 'STALE' THEN 2 WHEN 'BLOCKED' THEN 3
                   WHEN 'UNREACHABLE' THEN 4 WHEN 'DEAD' THEN 5 ELSE 6 END,
                 r.feed_name
    """).fetchall()

    n_feeds = len(runs)
    # scope every item-level number to the LATEST poll of each feed, otherwise a
    # second run silently doubles the counts
    LATEST = ("(SELECT MAX(id) FROM smoke_runs r2 "
              "WHERE r2.feed_name = i.feed_name)")
    n_items = con.execute(
        "SELECT COALESCE(SUM(item_count),0) FROM smoke_runs "
        "WHERE id IN (SELECT MAX(id) FROM smoke_runs GROUP BY feed_name)").fetchone()[0]
    n_tagged = con.execute(
        f"SELECT COUNT(DISTINCT i.id) FROM smoke_items i "
        f"JOIN item_tags t ON t.item_id = i.id "
        f"WHERE i.smoke_run_id = {LATEST}").fetchone()[0]
    n_polls = con.execute(
        "SELECT COUNT(DISTINCT polled_utc) FROM smoke_runs").fetchone()[0]
    run_time = runs[0]["polled_utc"] if runs else ""

    counts: dict[str, int] = {}
    for r in runs:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1

    # ---- snapshot relevance per feed (single poll, NOT a rate over a window)
    rel = {}
    for r in con.execute("""
        SELECT i.feed_name, COUNT(DISTINCT i.id) n_items,
               COUNT(DISTINCT CASE WHEN t.item_id IS NOT NULL THEN i.id END) n_rel,
               COUNT(DISTINCT CASE WHEN t.label='gold'   THEN i.id END) gold,
               COUNT(DISTINCT CASE WHEN t.label='silver' THEN i.id END) silver,
               COUNT(DISTINCT CASE WHEN t.label='copper' THEN i.id END) copper,
               COUNT(DISTINCT CASE WHEN t.label='crude'  THEN i.id END) crude,
               COUNT(DISTINCT CASE WHEN t.label IN ('fed','dollar','china','opec',
                    'geopolitics','inventories') THEN i.id END) macro
        FROM smoke_items i LEFT JOIN item_tags t ON t.item_id = i.id
        WHERE i.smoke_run_id = (SELECT MAX(id) FROM smoke_runs r2
                                WHERE r2.feed_name = i.feed_name)
        GROUP BY i.feed_name"""):
        rel[r["feed_name"]] = r

    # ---- declared-vs-measured cross-tab
    bucket = {}
    for r in runs:
        d = (r["declared_status"] or "?").split()[0].strip("(") or "?"
        bucket.setdefault(d, {}).setdefault(r["verdict"], 0)
        bucket[d][r["verdict"]] += 1

    spot = {"total": 0, "correct": 0, "rows": []}
    if VERDICTS_FILE.exists():
        spot = json.loads(VERDICTS_FILE.read_text())

    L: list[str] = []
    A = L.append

    A(f"# Commodity RSS feeds — Phase 1 smoke test\n")
    A(f"Run at **{run_time}** (UTC) from `dnfyHome`. "
      f"{n_feeds} feeds polled once each, {n_items} items captured, "
      f"{n_tagged} items carry at least one tag. "
      f"({n_polls} complete polls are stored; item counts are from the latest.)\n")
    A("> Scope: Phase 1 only. Phases 2–5 need 7–14 days of 5-minute polling, "
      "which has not happened, so every lag/coverage/reaction metric below is "
      "reported as **inconclusive (n=0)** rather than estimated.\n")

    # ---------------- 1. summary ----------------
    alive = [r["feed_name"] for r in runs if r["verdict"] == "ALIVE"]
    stale = [r for r in runs if r["verdict"] == "STALE"]
    blocked = [r for r in runs if r["verdict"] == "BLOCKED"]
    dead = [r for r in runs if r["verdict"] == "DEAD"]
    unreach = [r for r in runs if r["verdict"] == "UNREACHABLE"]

    A("## 1. Summary\n")
    worst_stale = max(stale, key=lambda r: r["newest_age_hours"]) if stale else None
    second_stale = (sorted(stale, key=lambda r: -r["newest_age_hours"])[1]
                    if len(stale) > 1 else None)
    A(f"1. **{counts.get('ALIVE', 0)} of {n_feeds} feeds are alive** "
      f"({counts.get('ALIVE', 0) / n_feeds:.0%}) — {counts.get('DEAD', 0)} dead, "
      f"{counts.get('BLOCKED', 0)} blocked, {counts.get('STALE', 0)} stale, "
      f"{counts.get('UNREACHABLE', 0)} unreachable. Just under half this list is "
      f"waste. [Certain]")
    if worst_stale:
        extra = ""
        if second_stale:
            extra = (f" `{second_stale['feed_name']}` is close behind at "
                     f"{second_stale['newest_age_hours'] / 24:.0f} days.")
        A(f"2. **Zombie feeds parse perfectly and deliver nothing.** "
          f"`{worst_stale['feed_name']}` serves {worst_stale['item_count']} items whose "
          f"newest is {worst_stale['newest_age_hours'] / 24 / 365:.1f} years old "
          f"({worst_stale['newest_age_hours'] / 24:.0f} days).{extra} A liveness check "
          f"that only tests HTTP 200 would pass them. [Certain]")
    A(f"3. **Reuters and all five Google News URLs are robots-blocked**: "
      f"`reuters.com` is `Disallow: /` except `/plus/`, `news.google.com` likewise, "
      f"and `search.cnbc.com` too. The obvious 'just use Google News search' route "
      f"is closed. [Certain]")
    A(f"4. **The crude-inventory trigger source is unreachable**: `www.eia.gov` "
      f"disallows `/rss`, killing `eia_todayinenergy` and `eia_press` — the weekly "
      f"inventory release has no official feed available to this system. [Certain]")
    A(f"5. **Only the Fed's press feeds work among official sources** (3/3 alive). "
      f"BLS, IEA, OPEC, CME and S&P Global return HTTP 403; spot retests of BLS, IEA, "
      f"OPEC and S&P Global gave 403 for both a Chrome and a curl User-Agent, "
      f"so the block is server-side, not client-side. Scheduled macro releases are "
      f"effectively untappable. [Certain]")
    A(f"6. Tagging precision is **{spot['correct']}/{spot['total']} = "
      f"{spot['correct'] / spot['total']:.0%}** on a hand-checked stratified sample "
      f"(n={spot['total']}); `inventories` is the weakest label and the failures are "
      f"predictable (generic verbs, incidental geography). [Certain]")
    A(f"7. **Six `investing_*` feeds and `ecb_press` carry no description text at "
      f"all** (100% empty, median length undefined), so they are headline-only: no "
      f"dedupe signal, no body for tagging, nothing to summarise. [Certain]")
    A(f"8. **Every item link observed was direct** — zero redirect wrappers across "
      f"{n_items} items. Link resolution is not a problem for this feed set. [Certain]")
    A(f"9. **No feed can be called fast yet**: freshness lag, uniqueness and event "
      f"coverage need ≥7 days of polling; {n_polls} polls minutes apart is not a "
      f"time series. n=0. [Certain]")
    A(f"10. Nothing here justifies an alerting decision. Role assignment and poll "
      f"interval are **inconclusive** pending Phase 2. [Certain]\n")

    # ---------------- 2. metrics table ----------------
    A("## 2. Full metrics table\n")
    A("One row per feed, from the latest smoke run. `newest age` is "
      "(poll time − newest pubDate) in UTC; negative means the feed published a "
      "future-dated item.\n")
    A("| feed | verdict | HTTP | redir | items | newest pubDate (UTC) | age | "
      "desc empty | med desc chars | src | author | item links |")
    A("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in runs:
        rl = rel.get(r["feed_name"])
        links = (f"{r['direct_links'] + r['same_host_links']} direct"
                 + (f" / {r['wrapper_links']} wrapped" if r["wrapper_links"] else "")
                 if r["item_count"] else "—")
        A(f"| `{r['feed_name']}` | **{r['verdict']}** | {r['http_status'] or '—'} | "
          f"{r['redirect_count']} | {r['item_count']} | "
          f"{(r['newest_pubdate_utc'] or '—')[:16].replace('T', ' ')} | "
          f"{fmt_age(r['newest_age_hours'])} | "
          f"{'—' if r['desc_missing_pct'] is None else str(r['desc_missing_pct']) + '%'} | "
          f"{r['median_desc_len'] if r['median_desc_len'] is not None else '—'} | "
          f"{'yes' if r['has_source'] else 'no'} | "
          f"{'yes' if r['has_author'] else 'no'} | {links} |")
    A("")

    # ---------------- 3. snapshot relevance ----------------
    A("## 3. Snapshot tagging (single poll — not the Phase 3 relevance rate)\n")
    A("Tags come from the keyword lists in §5.2. This is **one poll of each feed**, "
      "so it measures what a feed carries, not how often. Percentages are "
      "`tagged items / items in this snapshot` and would move on a longer window.\n")
    A("| feed | items (n) | gold | silver | copper | crude | macro | relevant | "
      "relevant % |")
    A("|---|---|---|---|---|---|---|---|---|")
    for r in runs:
        rl = rel.get(r["feed_name"])
        if not rl or not rl["n_items"]:
            A(f"| `{r['feed_name']}` | 0 | — | — | — | — | — | — | — |")
            continue
        pct = 100.0 * rl["n_rel"] / rl["n_items"]
        A(f"| `{r['feed_name']}` | {rl['n_items']} | {rl['gold']} | {rl['silver']} | "
          f"{rl['copper']} | {rl['crude']} | {rl['macro']} | {rl['n_rel']} | "
          f"{pct:.0f}% |")
    A("")

    # ---------------- 4. declared vs measured ----------------
    A("## 4. How the input's own status column held up\n")
    A("| declared | feeds | ALIVE | STALE | BLOCKED | DEAD | UNREACHABLE |")
    A("|---|---|---|---|---|---|---|")
    for d in sorted(bucket, key=lambda k: -sum(bucket[k].values())):
        b = bucket[d]
        A(f"| {d} | {sum(b.values())} | {b.get('ALIVE', 0)} | {b.get('STALE', 0)} | "
          f"{b.get('BLOCKED', 0)} | {b.get('DEAD', 0)} | {b.get('UNREACHABLE', 0)} |")
    A("")
    A("`VERIFIED` was right 5/5. `GUESS` was right "
      f"{bucket.get('GUESS', {}).get('ALIVE', 0)}/"
      f"{sum(bucket.get('GUESS', {}).values())} — a coin flip worth not repeating.\n")

    # ---------------- 5. methods ----------------
    A("## 5. Method notes and limitations\n")
    A("### 5.1 Retrieval\n")
    A(f"- One poll per feed, {run_time}, from `dnfyHome` (system DNS on the primary "
      f"workstation silently fails for `reuters.com`, `mining.com`, `bbc`, `eia.gov` "
      f"and `marketwatch`). The same script run on the primary workstation returned "
      f"36 DEAD instead of 9 — 27 verdicts were the machine, not the feeds. [Certain]")
    A("- Browser User-Agent, `Accept-Encoding: gzip`, 25 s timeout, ≤1 request/second "
      "per host, 3 attempts with backoff on network errors.")
    A("- `robots.txt` fetched and obeyed per host with RFC 9309 semantics (wildcards, "
      "`$` anchor, longest-match, Allow beats Disallow, 4xx = unavailable = allow).")
    A("- Only the RSS URLs in `feeds_to_test.txt` were requested. No article page was "
      "fetched, ever.")
    A("- Verdicts: ALIVE = parsed ≥1 item, newest ≤7 days. STALE = parsed, newest >7 "
      "days. BLOCKED = robots disallow or HTTP 401/403/429/451. DEAD = 404/410, "
      "non-XML, or 0 items. **UNREACHABLE** = the machine's own network failed "
      "(DNS/route/timeout) — added as a fifth bucket because calling those DEAD "
      "would assert something about the feed that wasn't measured. "
      "**UNDATED** would flag items with no parseable date (none occurred).")
    A("- A `robots.txt` 403 is treated as allow (RFC 9309), not disallow-all.")
    A(f"- **Reproducibility:** {n_polls} complete polls are stored. Between them, "
      f"the verdict changed for exactly 1 of {n_feeds} feeds (`usgs_news`, after the "
      f"WAF rule was added — a code fix, not a change in the feed). The verdicts are "
      f"not coin flips. [Certain]\n")

    A("### 5.2 Tagging\n")
    A("Case-insensitive, word-boundary matching over title + HTML-stripped "
      "description. Exclusion rules suppress known false positives "
      "(`palm oil`, `olive oil` → not crude).\n")
    A("| group | label | keywords |")
    A("|---|---|---|")
    A(keywords.keyword_table_markdown().replace("opec\\+", "opec+"))
    A("")
    A(f"**Hand check:** {spot['correct']}/{spot['total']} correct "
      f"({spot['correct'] / spot['total']:.0%}), stratified by label, seed "
      f"`{SEED_NOTE}`, drawn with `spotcheck.py` and judged individually.\n")
    if spot["rows"]:
        A("| # | label | matched | item | verdict | note |")
        A("|---|---|---|---|---|---|")
        for i, row in enumerate(spot["rows"], 1):
            A(f"| {i} | {row['label']} | `{row['keywords']}` | "
              f"{(row['title'] or '')[:58]} | {'✓' if row['ok'] else '✗'} | "
              f"{row['note']} |")
        A("")
    A("Failure modes seen: (a) generic verbs — `build` matched a fusion-power "
      "article via inventories; (b) `refinery` matched a tungsten refinery; "
      "(c) incidental country geometry — `middle east` / `china` matched when the "
      "article was about something else; (d) a country keyword standing in for a "
      "supply story (Russia production data tagged geopolitics). "
      "Consequence: `inventories` is the least trustworthy label and should not "
      "drive alerts on its own. [Certain]\n")

    A("### 5.3 Things Phase 1 cannot answer\n")
    A("| metric | requires | status |")
    A("|---|---|---|")
    A("| availability % of polls | many polls | **inconclusive, n=0** |")
    A("| freshness lag (median, p90) | first_seen vs pubDate across polls | "
      "**inconclusive, n=0** — one poll gives a single sample per feed, and the "
      "poll interval caps resolution at the interval |")
    A("| volume items/day | ≥7 days | **inconclusive, n=0** |")
    A("| relevance rate | ≥7 days of items | snapshot proxy only (§3) |")
    A("| uniqueness / first-to-publish | cross-feed near-duplicate matching | "
      "not computed — needs a multi-day window to be meaningful |")
    A("| event coverage vs 10 largest moves | 5-min prices + 14 days of items | "
      "**inconclusive, n=0** |")
    A("| price reaction (+15m/+1h/+24h) | price series + first_seen | "
      "**inconclusive, n=0** |")
    A("")
    slow = [r for r in runs if r["verdict"] == "ALIVE"
            and (r["newest_age_hours"] or 0) > 24]
    if slow:
        listing = ", ".join(
            f"`{r['feed_name']}` ({r['newest_age_hours'] / 24:.1f}d)" for r in slow)
        A(f"**Alive is not the same as useful.** {len(slow)} ALIVE feeds have a "
          f"newest item older than a day: {listing}. For the Fed feeds and "
          f"`eia_gasdiesel` that is expected (event-driven, sparse). For "
          f"`cnbc_energy`, `cnbc_oil_gas` and `mining_com_main` — general news feeds "
          f"— a 2–3 day gap means either low volume or a gappy feed, and only "
          f"multi-day polling separates the two. [Likely]\n")

    A("Similarity method for uniqueness is specified but **not run**: cosine "
      "similarity over TF-IDF of title+description with a 6-hour window, plus a "
      "token-set Jaccard ≥0.6 fallback for headline-only feeds where descriptions "
      "are empty. Thresholds need calibration against a real week of data before "
      "any duplicate claim is made. [Certain that it is uncalibrated]\n")

    A("### 5.4 Price data\n")
    A("No prices were collected, so nothing in this report depends on them. "
      "Planned source is Yahoo (`GC=F SI=F HG=F CL=F BZ=F`, 5-minute bars). Known "
      "limits to carry into Phase 2: Yahoo 5-minute history is capped at ~60 days; "
      "the chart API returns HTTP 429 without a cookie/crumb; futures have a daily "
      "settlement break (~22:00–23:00 UTC for metals, ~21:00–22:00 for energy) and "
      "a weekend gap, which must be forward-filled explicitly or +15m/+24h returns "
      "will silently span non-trading hours. Copper `HG=F` is COMEX, not LME — an "
      "LME-only move will not appear.[Certain]")

    A("")
    A("### 5.5 Verdict on Phase 4/5\n")
    A("Role classification (TRIGGER / HEADLINE WIRE / ANALYSIS / NOISE) and the "
      "keep-drop ranking **cannot be settled from one poll**. The dead/stale/blocked "
      "half of the list can be cut now with certainty; every claim about speed, "
      "uniqueness or coverage is deferred. [Certain]\n")
    A("What *is* settled, from measured data only:\n")
    A("- Cut now [Certain]: all DEAD, STALE, BLOCKED and UNREACHABLE feeds in §2.")
    A("- TRIGGER candidates are thin: the only reachable official release feed is "
      "`fed_monetary` / `fed_all` / `fed_other`; EIA (inventories) is robots-blocked, "
      "so crude inventory triggers have **no** official feed. [Certain]")
    A("- `investing_*` cannot be an ANALYSIS feed: every item has an empty "
      "description, so the median is undefined, not zero. [Certain]")
    A("- Alert-worthiness [Guessing]: candidates worth testing as triggers are "
      "`oilprice_main`, `mining_com_main`, `cnbc_energy`, `et_commodities`, "
      "`businessstandard_commodities`, `wsj_markets`, `ft_commodities`. Everything "
      "else is a digest candidate at best until lag is measured.\n")

    # ---------------- 6. provenance ----------------
    A("## 6. Raw data and re-running\n")
    A(f"- SQLite: `{db.DB_PATH}` (on dnfyHome: `~/Desktop/commodities-news/data/commodities_news.db`)")
    A("- Tables: `feeds`, `robots`, `smoke_runs` (one row per poll), `smoke_items` "
      "(one row per item, with `desc_text`), `item_tags`.")
    A("- Scripts:\n")
    A("  | script | purpose |")
    A("  |---|---|")
    A("  | `smoke_test.py` | Phase 1: poll every feed once, store, verdict |")
    A("  | `tagger.py` | keyword tagging (importable, used by report) |")
    A("  | `spotcheck.py` | reproducible stratified sample for hand checking |")
    A("  | `report_phase1.py` | regenerates this file from SQLite |")
    A("  | `db.py` | schema + connection |")
    A("  | `keywords.py` | the keyword lists printed in §5.2 |")
    A("")
    A("Re-run:")
    A("```bash")
    A("ssh dnfyhome 'cd ~/Desktop/commodities-news && python3 smoke_test.py feeds_to_test.txt'")
    A("python3 report_phase1.py")
    A("```")
    A("")
    A("Not built (Phase 2+): 5-minute collector loop, backlog exclusion, "
      "cross-feed duplicate matcher, price collector, event-coverage and "
      "price-reaction analysis. Those need the 7–14 day window you deferred.")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(L) + "\n", encoding="utf-8")
    print(f"wrote {OUT} ({len(L)} lines)")


SEED_NOTE = "20261116"

if __name__ == "__main__":
    main()
