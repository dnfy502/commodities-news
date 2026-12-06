# Commodity RSS feeds — Phase 1 smoke test

Run at **2026-11-16T11:33:48.241612+00:00** (UTC) from `dnfyHome`. 68 feeds polled once each, 1106 items captured, 621 items carry at least one tag. (2 complete polls are stored; item counts are from the latest.)

> Scope: Phase 1 only. Phases 2–5 need 7–14 days of 5-minute polling, which has not happened, so every lag/coverage/reaction metric below is reported as **inconclusive (n=0)** rather than estimated.

## 1. Summary

1. **36 of 68 feeds are alive** (53%) — 8 dead, 18 blocked, 5 stale, 1 unreachable. Just under half this list is waste. [Certain]
2. **Zombie feeds parse perfectly and deliver nothing.** `moneycontrol_commodities` serves 15 items whose newest is 6.2 years old (2257 days). `marketwatch_pulse` is close behind at 501 days. A liveness check that only tests HTTP 200 would pass them. [Certain]
3. **Reuters and all five Google News URLs are robots-blocked**: `reuters.com` is `Disallow: /` except `/plus/`, `news.google.com` likewise, and `search.cnbc.com` too. The obvious 'just use Google News search' route is closed. [Certain]
4. **The crude-inventory trigger source is unreachable**: `www.eia.gov` disallows `/rss`, killing `eia_todayinenergy` and `eia_press` — the weekly inventory release has no official feed available to this system. [Certain]
5. **Only the Fed's press feeds work among official sources** (3/3 alive). BLS, IEA, OPEC, CME and S&P Global return HTTP 403; spot retests of BLS, IEA, OPEC and S&P Global gave 403 for both a Chrome and a curl User-Agent, so the block is server-side, not client-side. Scheduled macro releases are effectively untappable. [Certain]
6. Tagging precision is **25/30 = 83%** on a hand-checked stratified sample (n=30); `inventories` is the weakest label and the failures are predictable (generic verbs, incidental geography). [Certain]
7. **Six `investing_*` feeds and `ecb_press` carry no description text at all** (100% empty, median length undefined), so they are headline-only: no dedupe signal, no body for tagging, nothing to summarise. [Certain]
8. **Every item link observed was direct** — zero redirect wrappers across 1106 items. Link resolution is not a problem for this feed set. [Certain]
9. **No feed can be called fast yet**: freshness lag, uniqueness and event coverage need ≥7 days of polling; 2 polls minutes apart is not a time series. n=0. [Certain]
10. Nothing here justifies an alerting decision. Role assignment and poll interval are **inconclusive** pending Phase 2. [Certain]

## 2. Full metrics table

One row per feed, from the latest smoke run. `newest age` is (poll time − newest pubDate) in UTC; negative means the feed published a future-dated item.

| feed | verdict | HTTP | redir | items | newest pubDate (UTC) | age | desc empty | med desc chars | src | author | item links |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `aljazeera_all` | **ALIVE** | 200 | 0 | 25 | 2026-11-16 11:05 | 0.5h | 0.0% | 110 | no | no | 25 direct |
| `bbc_business` | **ALIVE** | 200 | 0 | 57 | 2026-11-16 10:51 | 0.7h | 0.0% | 101 | no | no | 57 direct |
| `bbc_world` | **ALIVE** | 200 | 0 | 23 | 2026-11-16 11:17 | 0.3h | 0.0% | 114 | no | no | 23 direct |
| `businessstandard_commodities` | **ALIVE** | 200 | 0 | 35 | 2026-11-16 03:32 | 8.0h | 0.0% | 160 | yes | no | 35 direct |
| `cnbc_energy` | **ALIVE** | 200 | 0 | 30 | 2026-11-14 14:30 | 45.1h | 0.0% | 133 | no | no | 30 direct |
| `cnbc_oil_gas` | **ALIVE** | 200 | 0 | 30 | 2026-11-13 12:05 | 3.0d | 0.0% | 137 | no | no | 30 direct |
| `cnbc_top` | **ALIVE** | 200 | 0 | 30 | 2026-11-16 10:44 | 0.8h | 0.0% | 148 | no | no | 30 direct |
| `ecb_press` | **ALIVE** | 200 | 0 | 15 | 2026-11-16 08:30 | 3.1h | 100.0% | — | no | no | 15 direct |
| `eia_gasdiesel` | **ALIVE** | 200 | 0 | 1 | 2026-11-10 12:34 | 6.0d | 0.0% | 1014 | no | no | 1 direct |
| `et_commodities` | **ALIVE** | 200 | 0 | 50 | 2026-11-14 09:05 | 2.1d | 0.0% | 383 | no | no | 50 direct |
| `et_markets` | **ALIVE** | 200 | 0 | 50 | 2026-11-16 10:21 | 1.2h | 92.0% | 424 | no | no | 50 direct |
| `fed_all` | **ALIVE** | 200 | 0 | 20 | 2026-11-13 21:15 | 2.6d | 0.0% | 95 | no | no | 20 direct |
| `fed_monetary` | **ALIVE** | 200 | 0 | 15 | 2026-11-12 17:45 | 3.7d | 0.0% | 69 | no | no | 15 direct |
| `fed_other` | **ALIVE** | 200 | 0 | 15 | 2026-11-12 18:30 | 3.7d | 0.0% | 155 | no | no | 15 direct |
| `ft_commodities` | **ALIVE** | 200 | 0 | 25 | 2026-11-16 06:00 | 5.6h | 0.0% | 91 | no | no | 25 direct |
| `fxempire` | **ALIVE** | 200 | 0 | 20 | 2026-11-16 09:25 | 2.1h | 0.0% | 149 | no | yes | 20 direct |
| `fxstreet` | **ALIVE** | 200 | 0 | 30 | 2026-11-16 11:23 | 0.2h | 0.0% | 219 | no | no | 30 direct |
| `goldseek` | **ALIVE** | 200 | 0 | 10 | 2026-11-15 19:45 | 15.8h | 0.0% | 338 | no | yes | 10 direct |
| `guardian_business` | **ALIVE** | 200 | 1 | 39 | 2026-11-16 11:09 | 0.4h | 0.0% | 624 | no | yes | 39 direct |
| `guardian_world` | **ALIVE** | 200 | 0 | 45 | 2026-11-16 11:12 | 0.4h | 0.0% | 651 | no | yes | 45 direct |
| `investing_all` | **ALIVE** | 200 | 0 | 10 | 2026-11-16 11:23 | 0.2h | 100.0% | — | no | yes | 10 direct |
| `investing_commodities` | **ALIVE** | 200 | 0 | 10 | 2026-11-16 11:15 | 0.3h | 100.0% | — | no | yes | 10 direct |
| `investing_econ_indicators` | **ALIVE** | 200 | 0 | 10 | 2026-11-16 10:54 | 0.7h | 100.0% | — | no | yes | 10 direct |
| `investing_economy` | **ALIVE** | 200 | 0 | 10 | 2026-11-16 10:48 | 0.8h | 100.0% | — | no | yes | 10 direct |
| `investing_forex` | **ALIVE** | 200 | 0 | 10 | 2026-11-16 10:41 | 0.9h | 100.0% | — | no | yes | 10 direct |
| `investing_stock_market` | **ALIVE** | 200 | 0 | 10 | 2026-11-16 11:17 | 0.3h | 100.0% | — | no | yes | 10 direct |
| `mining_com_main` | **ALIVE** | 200 | 0 | 36 | 2026-11-13 23:00 | 2.5d | 0.0% | 124 | no | yes | 36 direct |
| `miningweekly_latest` | **ALIVE** | 200 | 0 | 36 | 2026-11-16 10:06 | 1.5h | 0.0% | 412 | no | yes | 36 direct |
| `miningweekly_popular` | **ALIVE** | 200 | 0 | 33 | 2026-11-11 06:30 | 5.2d | 0.0% | 439 | no | yes | 33 direct |
| `mint_markets` | **ALIVE** | 200 | 0 | 35 | 2026-11-16 11:21 | 0.2h | 0.0% | 224 | no | no | 35 direct |
| `nasdaq_commodities` | **ALIVE** | 200 | 0 | 15 | 2026-11-16 10:09 | 1.4h | 0.0% | 277 | no | yes | 15 direct |
| `oilprice_main` | **ALIVE** | 200 | 0 | 15 | 2026-11-16 11:15 | 0.3h | 0.0% | 546 | no | yes | 15 direct |
| `rbi_press` | **ALIVE** | 200 | 0 | 10 | 2026-11-16 14:55 | -3.4 ⚠future | 0.0% | 3271 | no | no | 10 direct |
| `rigzone` | **ALIVE** | 200 | 0 | 20 | 2026-11-16 10:02 | 1.5h | 0.0% | 145 | no | no | 20 direct |
| `silver_institute` | **ALIVE** | 200 | 1 | 10 | 2026-11-12 23:51 | 3.5d | 0.0% | 36 | no | yes | 10 direct |
| `wsj_markets` | **ALIVE** | 200 | 0 | 61 | 2026-11-16 11:25 | 0.1h | 0.0% | 106 | no | yes | 61 direct |
| `jodi_all` | **STALE** | 200 | 0 | 150 | 2026-09-28 00:00 | 49.5d | 0.0% | 219 | no | no | 150 direct |
| `marketwatch_pulse` | **STALE** | 200 | 0 | 30 | 2025-07-03 12:36 | 501.0d | 100.0% | — | no | yes | 30 direct |
| `miningweekly_copper` | **STALE** | 200 | 0 | 5 | 2026-06-04 04:20 | 165.3d | 0.0% | 222 | no | yes | 5 direct |
| `moneycontrol_commodities` | **STALE** | 200 | 0 | 15 | 2020-09-11 04:04 | 2257.3d | 0.0% | 163 | no | no | 15 direct |
| `wgc_gold_org` | **STALE** | 200 | 0 | 10 | 2026-10-14 13:06 | 32.9d | 0.0% | 3796 | no | yes | 10 direct |
| `bls_cpi` | **BLOCKED** | 403 | 0 | 0 | — | — | — | — | no | no | — |
| `bls_latest` | **BLOCKED** | 403 | 0 | 0 | — | — | — | — | no | no | — |
| `cme_press` | **BLOCKED** | 403 | 0 | 0 | — | — | — | — | no | no | — |
| `cnbc_market_insider` | **BLOCKED** | — | 0 | 0 | — | — | — | — | no | no | — |
| `cnbc_markets` | **BLOCKED** | — | 0 | 0 | — | — | — | — | no | no | — |
| `dailyfx` | **BLOCKED** | 403 | 0 | 0 | — | — | — | — | no | no | — |
| `eia_press` | **BLOCKED** | — | 0 | 0 | — | — | — | — | no | no | — |
| `eia_todayinenergy` | **BLOCKED** | — | 0 | 0 | — | — | — | — | no | no | — |
| `googlenews_copper` | **BLOCKED** | — | 0 | 0 | — | — | — | — | no | no | — |
| `googlenews_crude` | **BLOCKED** | — | 0 | 0 | — | — | — | — | no | no | — |
| `googlenews_gold` | **BLOCKED** | — | 0 | 0 | — | — | — | — | no | no | — |
| `googlenews_macro` | **BLOCKED** | — | 0 | 0 | — | — | — | — | no | no | — |
| `googlenews_silver` | **BLOCKED** | — | 0 | 0 | — | — | — | — | no | no | — |
| `iea_news` | **BLOCKED** | 403 | 0 | 0 | — | — | — | — | no | no | — |
| `opec_pressreleases` | **BLOCKED** | 403 | 0 | 0 | — | — | — | — | no | no | — |
| `reuters` | **BLOCKED** | — | 0 | 0 | — | — | — | — | no | no | — |
| `spglobal_energy_blog` | **BLOCKED** | 403 | 0 | 0 | — | — | — | — | no | no | — |
| `usgs_news` | **BLOCKED** | 202 | 0 | 0 | — | — | — | — | no | no | — |
| `businessrecorder_commodities` | **UNREACHABLE** | — | 0 | 0 | — | — | — | — | no | no | — |
| `bullionvault` | **DEAD** | 404 | 0 | 0 | — | — | — | — | no | no | — |
| `kitco_news` | **DEAD** | 404 | 0 | 0 | — | — | — | — | no | no | — |
| `kitco_rss` | **DEAD** | 404 | 1 | 0 | — | — | — | — | no | no | — |
| `mining_com_copper` | **DEAD** | 404 | 0 | 0 | — | — | — | — | no | no | — |
| `mining_com_gold` | **DEAD** | 404 | 0 | 0 | — | — | — | — | no | no | — |
| `mining_com_silver` | **DEAD** | 404 | 0 | 0 | — | — | — | — | no | no | — |
| `us_treasury` | **DEAD** | 404 | 0 | 0 | — | — | — | — | no | no | — |
| `yahoo_finance` | **DEAD** | 404 | 0 | 0 | — | — | — | — | no | no | — |

## 3. Snapshot tagging (single poll — not the Phase 3 relevance rate)

Tags come from the keyword lists in §5.2. This is **one poll of each feed**, so it measures what a feed carries, not how often. Percentages are `tagged items / items in this snapshot` and would move on a longer window.

| feed | items (n) | gold | silver | copper | crude | macro | relevant | relevant % |
|---|---|---|---|---|---|---|---|---|
| `aljazeera_all` | 25 | 0 | 0 | 0 | 1 | 14 | 14 | 56% |
| `bbc_business` | 57 | 0 | 0 | 0 | 0 | 6 | 6 | 11% |
| `bbc_world` | 23 | 0 | 0 | 0 | 0 | 7 | 7 | 30% |
| `businessstandard_commodities` | 35 | 19 | 13 | 0 | 19 | 28 | 35 | 100% |
| `cnbc_energy` | 30 | 0 | 0 | 0 | 12 | 20 | 23 | 77% |
| `cnbc_oil_gas` | 30 | 0 | 0 | 0 | 16 | 25 | 28 | 93% |
| `cnbc_top` | 30 | 0 | 0 | 0 | 1 | 6 | 7 | 23% |
| `ecb_press` | 15 | 0 | 0 | 0 | 0 | 3 | 3 | 20% |
| `eia_gasdiesel` | 1 | 0 | 0 | 0 | 1 | 0 | 1 | 100% |
| `et_commodities` | 50 | 27 | 15 | 3 | 25 | 43 | 49 | 98% |
| `et_markets` | 50 | 0 | 0 | 1 | 0 | 1 | 2 | 4% |
| `fed_all` | 20 | 0 | 0 | 0 | 0 | 16 | 16 | 80% |
| `fed_monetary` | 15 | 0 | 0 | 0 | 0 | 8 | 8 | 53% |
| `fed_other` | 15 | 0 | 0 | 0 | 0 | 15 | 15 | 100% |
| `ft_commodities` | 25 | 1 | 0 | 0 | 17 | 13 | 21 | 84% |
| `fxempire` | 20 | 1 | 0 | 0 | 1 | 9 | 10 | 50% |
| `fxstreet` | 30 | 4 | 3 | 0 | 3 | 23 | 25 | 83% |
| `goldseek` | 10 | 5 | 3 | 0 | 0 | 2 | 7 | 70% |
| `guardian_business` | 39 | 0 | 0 | 0 | 0 | 6 | 6 | 15% |
| `guardian_world` | 45 | 0 | 0 | 0 | 3 | 18 | 20 | 44% |
| `investing_all` | 10 | 1 | 0 | 0 | 0 | 1 | 1 | 10% |
| `investing_commodities` | 10 | 1 | 1 | 0 | 4 | 4 | 9 | 90% |
| `investing_econ_indicators` | 10 | 0 | 0 | 0 | 0 | 3 | 3 | 30% |
| `investing_economy` | 10 | 0 | 0 | 0 | 0 | 4 | 4 | 40% |
| `investing_forex` | 10 | 0 | 0 | 1 | 0 | 7 | 8 | 80% |
| `investing_stock_market` | 10 | 0 | 0 | 0 | 0 | 0 | 0 | 0% |
| `mining_com_main` | 36 | 10 | 0 | 8 | 0 | 4 | 18 | 50% |
| `miningweekly_latest` | 36 | 7 | 3 | 6 | 5 | 9 | 24 | 67% |
| `miningweekly_popular` | 33 | 5 | 2 | 7 | 0 | 5 | 16 | 48% |
| `mint_markets` | 35 | 2 | 1 | 2 | 2 | 6 | 10 | 29% |
| `nasdaq_commodities` | 15 | 6 | 0 | 2 | 4 | 6 | 10 | 67% |
| `oilprice_main` | 15 | 1 | 0 | 1 | 8 | 10 | 12 | 80% |
| `rbi_press` | 10 | 0 | 0 | 0 | 0 | 0 | 0 | 0% |
| `rigzone` | 20 | 0 | 0 | 0 | 10 | 7 | 12 | 60% |
| `silver_institute` | 10 | 1 | 6 | 0 | 0 | 0 | 6 | 60% |
| `wsj_markets` | 61 | 2 | 0 | 0 | 3 | 11 | 15 | 25% |
| `jodi_all` | 150 | 0 | 0 | 0 | 136 | 116 | 144 | 96% |
| `marketwatch_pulse` | 30 | 0 | 0 | 0 | 0 | 0 | 0 | 0% |
| `miningweekly_copper` | 5 | 1 | 0 | 5 | 0 | 1 | 5 | 100% |
| `moneycontrol_commodities` | 15 | 4 | 0 | 0 | 7 | 8 | 12 | 80% |
| `wgc_gold_org` | 10 | 9 | 0 | 1 | 0 | 4 | 9 | 90% |
| `bls_cpi` | 0 | — | — | — | — | — | — | — |
| `bls_latest` | 0 | — | — | — | — | — | — | — |
| `cme_press` | 0 | — | — | — | — | — | — | — |
| `cnbc_market_insider` | 0 | — | — | — | — | — | — | — |
| `cnbc_markets` | 0 | — | — | — | — | — | — | — |
| `dailyfx` | 0 | — | — | — | — | — | — | — |
| `eia_press` | 0 | — | — | — | — | — | — | — |
| `eia_todayinenergy` | 0 | — | — | — | — | — | — | — |
| `googlenews_copper` | 0 | — | — | — | — | — | — | — |
| `googlenews_crude` | 0 | — | — | — | — | — | — | — |
| `googlenews_gold` | 0 | — | — | — | — | — | — | — |
| `googlenews_macro` | 0 | — | — | — | — | — | — | — |
| `googlenews_silver` | 0 | — | — | — | — | — | — | — |
| `iea_news` | 0 | — | — | — | — | — | — | — |
| `opec_pressreleases` | 0 | — | — | — | — | — | — | — |
| `reuters` | 0 | — | — | — | — | — | — | — |
| `spglobal_energy_blog` | 0 | — | — | — | — | — | — | — |
| `usgs_news` | 0 | — | — | — | — | — | — | — |
| `businessrecorder_commodities` | 0 | — | — | — | — | — | — | — |
| `bullionvault` | 0 | — | — | — | — | — | — | — |
| `kitco_news` | 0 | — | — | — | — | — | — | — |
| `kitco_rss` | 0 | — | — | — | — | — | — | — |
| `mining_com_copper` | 0 | — | — | — | — | — | — | — |
| `mining_com_gold` | 0 | — | — | — | — | — | — | — |
| `mining_com_silver` | 0 | — | — | — | — | — | — | — |
| `us_treasury` | 0 | — | — | — | — | — | — | — |
| `yahoo_finance` | 0 | — | — | — | — | — | — | — |

## 4. How the input's own status column held up

| declared | feeds | ALIVE | STALE | BLOCKED | DEAD | UNREACHABLE |
|---|---|---|---|---|---|---|
| GUESS | 43 | 18 | 3 | 14 | 8 | 0 |
| SEEN | 17 | 11 | 2 | 3 | 0 | 1 |
| VERIFIED | 5 | 5 | 0 | 0 | 0 | 0 |
| FAILED-TOOL | 3 | 2 | 0 | 1 | 0 | 0 |

`VERIFIED` was right 5/5. `GUESS` was right 18/43 — a coin flip worth not repeating.

## 5. Method notes and limitations

### 5.1 Retrieval

- One poll per feed, 2026-11-16T11:33:48.241612+00:00, from `dnfyHome` (system DNS on the primary workstation silently fails for `reuters.com`, `mining.com`, `bbc`, `eia.gov` and `marketwatch`). The same script run on the primary workstation returned 36 DEAD instead of 9 — 27 verdicts were the machine, not the feeds. [Certain]
- Browser User-Agent, `Accept-Encoding: gzip`, 25 s timeout, ≤1 request/second per host, 3 attempts with backoff on network errors.
- `robots.txt` fetched and obeyed per host with RFC 9309 semantics (wildcards, `$` anchor, longest-match, Allow beats Disallow, 4xx = unavailable = allow).
- Only the RSS URLs in `feeds_to_test.txt` were requested. No article page was fetched, ever.
- Verdicts: ALIVE = parsed ≥1 item, newest ≤7 days. STALE = parsed, newest >7 days. BLOCKED = robots disallow or HTTP 401/403/429/451. DEAD = 404/410, non-XML, or 0 items. **UNREACHABLE** = the machine's own network failed (DNS/route/timeout) — added as a fifth bucket because calling those DEAD would assert something about the feed that wasn't measured. **UNDATED** would flag items with no parseable date (none occurred).
- A `robots.txt` 403 is treated as allow (RFC 9309), not disallow-all.
- **Reproducibility:** 2 complete polls are stored. Between them, the verdict changed for exactly 1 of 68 feeds (`usgs_news`, after the WAF rule was added — a code fix, not a change in the feed). The verdicts are not coin flips. [Certain]

### 5.2 Tagging

Case-insensitive, word-boundary matching over title + HTML-stripped description. Exclusion rules suppress known false positives (`palm oil`, `olive oil` → not crude).

| group | label | keywords |
|---|---|---|
| Commodity | **gold** | `gold`, `bullion`, `xau`, `sovereign gold bond`, `gold etf`, `gold rate`, `gold price`, `precious metal` |
| Commodity | **silver** | `silver`, `xag`, `silver price`, `silver etf`, `silver institute` |
| Commodity | **copper** | `copper`, `lme copper`, `comex copper`, `copper cathode`, `copper concentrate`, `copper mine`, `copper smelter`, `hindalco`, `vedanta`, `freeport` |
| Commodity | **crude** | `crude`, `brent`, `wti`, `oil`, `opec`, `petroleum`, `barrel`, `diesel`, `gasoline`, `petrol`, `refinery`, `aramco`, `sour crude` |
| Macro | **fed** | `fed`, `federal reserve`, `fomc`, `powell`, `rate cut`, `rate hike`, `interest rate`, `monetary policy`, `central bank` |
| Macro | **dollar** | `dollar`, `dxy`, `greenback`, `usd`, `rupee`, `currency`, `forex`, `exchange rate` |
| Macro | **china** | `china`, `chinese`, `beijing`, `pboc`, `yuan`, `renminbi`, `stimulus`, `property crisis` |
| Macro | **opec** | `opec`, `opec+`, `aramco`, `saudi`, `oil ministers` |
| Macro | **geopolitics** | `war`, `sanction`, `tariff`, `conflict`, `geopolitical`, `red sea`, `houthi`, `russia`, `ukraine`, `israel`, `iran`, `middle east`, `election`, `coup`, `embargo` |
| Macro | **inventories** | `inventor`, `stockpile`, `crude stocks`, `eia report`, `api report`, `warehouse`, `lme stocks`, `comex stocks`, `draw`, `build`, `supply glut`, `stock data` |

**Hand check:** 25/30 correct (83%), stratified by label, seed `20261116`, drawn with `spotcheck.py` and judged individually.

| # | label | matched | item | verdict | note |
|---|---|---|---|---|---|
| 1 | inventories | `build` | The race is on to build the first fusion power plant — and | ✗ | generic verb: fusion-power plant 'build', no inventory content |
| 2 | copper | `copper` | Gunnison hits rich copper and zinc in Arizona | ✓ | copper-zinc drill result; copper supply news |
| 3 | silver | `silver` | Bipartisan SILVER Act Gains Strong Momentum in Congress as | ✓ | SILVER Act, critical-mineral stockpiling context |
| 4 | china | `china` | Arabian Business: Global oil demand rises to the highest l | ✗ | China mentioned incidentally among 5 producers; subject is global demand |
| 5 | dollar | `dollar` | Base Metals Weekly Report: Motilal Oswal | ✓ | 'volatility in the dollar' is a stated driver of base metals |
| 6 | opec | `saudi` | Reuters: Saudi crude exports rise to 7.60 mln bpd in Augus | ✓ | Saudi crude exports = OPEC supply data |
| 7 | gold | `gold` | Gold set for weekly gain as markets await US payrolls data | ✓ | gold price move |
| 8 | fed | `fed,federal reserve` | Gold slips as strong US inflation data bolsters dollar, Fe | ✓ | Fed hike expectations driving gold |
| 9 | geopolitics | `iran,war` | Gulf Times: Saudi Arabia's April crude exports extend fall | ✓ | Iran war disrupts Gulf shipments |
| 10 | crude | `barrel,brent,crude,oil` | Goldman Sachs Warns of Massive Oil Glut in 2027 | ✓ | oil glut forecast |
| 11 | crude | `oil` | The Ghana Report: Global Oil Demand Dropped By Over 1 Mill | ✓ | global oil demand |
| 12 | fed | `monetary policy` | Gold, silver extend losses as US inflation concerns weigh  | ✓ | rate-cut hopes / inflation |
| 13 | crude | `refinery` | American Tungsten secures first third-party tungsten feeds | ✗ | tungsten refinery, not petroleum |
| 14 | geopolitics | `geopolitical` | Gold rises after biggest daily gain since August, with US  | ✓ | 'should geopolitical tensions reduce' is a stated driver |
| 15 | geopolitics | `iran,israel,war` | China Turns to Iraqi Oil as U.S. Blockade Chokes Iranian S | ✓ | Iran supply blockade |
| 16 | geopolitics | `iran,war` | Global oil markets swing to surplus as Gulf shipments rebo | ✓ | US-Iran war effect on oil |
| 17 | dollar | `dollar,usd` | Canadian Dollar: Downside risks build against US Dollar -  | ✓ | USD/CAD, dollar strength |
| 18 | crude | `crude,oil,petroleum` | USA Crude Oil Stocks Rise Almost 5MM Barrels Week on Week | ✓ | EIA crude stocks |
| 19 | fed | `federal reserve` | Bullion may remain under pressure as markets track US-Iran | ✓ | Fed speeches and rate outlook |
| 20 | china | `chinese` | Trade Market News: Oil Prices Surged Amid Rising Chinese D | ✓ | Chinese demand |
| 21 | gold | `gold` | Gold firms on softer oil prices, US midterm results awaite | ✓ | gold price move |
| 22 | crude | `oil` | OilPrice.com: How Saudi Arabia Is Freeing a Million Barrel | ✓ | Saudi oil exports |
| 23 | geopolitics | `iran,war` | Americans have said 'NO TO WAR,' Iran speaker says as Demo | ✓ | Iran / war rhetoric |
| 24 | gold | `gold` | Canada's Barrick Mining files for IPO of North American bu | ✓ | gold miner IPO - correct label, low alerting value |
| 25 | geopolitics | `russia` | Russian crude production rebounds after Trump diesel deal, | ✗ | Russian output statistic; supply story labelled geopolitics |
| 26 | geopolitics | `houthi` | Saudi Aramco office in Riyadh damaged in latest Houthi str | ✓ | Houthi strike on Aramco |
| 27 | geopolitics | `iran` | Hegseth reportedly fires U.S. top military planner as Trum | ✓ | Iran peace talks |
| 28 | geopolitics | `middle east` | Ivanhoe Atlantic targets Pakistan copper with Mari Mineral | ✗ | 'Middle East' is incidental geography in a copper-deal story |
| 29 | crude | `crude,oil` | Arab News: Saudi crude oil shipments hit highest level in  | ✓ | Saudi crude shipments |
| 30 | fed | `fed,federal reserve,interest rate` | Gold edges higher ahead of Fed policy decision | ✓ | Fed policy decision moving gold |

Failure modes seen: (a) generic verbs — `build` matched a fusion-power article via inventories; (b) `refinery` matched a tungsten refinery; (c) incidental country geometry — `middle east` / `china` matched when the article was about something else; (d) a country keyword standing in for a supply story (Russia production data tagged geopolitics). Consequence: `inventories` is the least trustworthy label and should not drive alerts on its own. [Certain]

### 5.3 Things Phase 1 cannot answer

| metric | requires | status |
|---|---|---|
| availability % of polls | many polls | **inconclusive, n=0** |
| freshness lag (median, p90) | first_seen vs pubDate across polls | **inconclusive, n=0** — one poll gives a single sample per feed, and the poll interval caps resolution at the interval |
| volume items/day | ≥7 days | **inconclusive, n=0** |
| relevance rate | ≥7 days of items | snapshot proxy only (§3) |
| uniqueness / first-to-publish | cross-feed near-duplicate matching | not computed — needs a multi-day window to be meaningful |
| event coverage vs 10 largest moves | 5-min prices + 14 days of items | **inconclusive, n=0** |
| price reaction (+15m/+1h/+24h) | price series + first_seen | **inconclusive, n=0** |

**Alive is not the same as useful.** 10 ALIVE feeds have a newest item older than a day: `cnbc_energy` (1.9d), `cnbc_oil_gas` (3.0d), `eia_gasdiesel` (6.0d), `et_commodities` (2.1d), `fed_all` (2.6d), `fed_monetary` (3.7d), `fed_other` (3.7d), `mining_com_main` (2.5d), `miningweekly_popular` (5.2d), `silver_institute` (3.5d). For the Fed feeds and `eia_gasdiesel` that is expected (event-driven, sparse). For `cnbc_energy`, `cnbc_oil_gas` and `mining_com_main` — general news feeds — a 2–3 day gap means either low volume or a gappy feed, and only multi-day polling separates the two. [Likely]

Similarity method for uniqueness is specified but **not run**: cosine similarity over TF-IDF of title+description with a 6-hour window, plus a token-set Jaccard ≥0.6 fallback for headline-only feeds where descriptions are empty. Thresholds need calibration against a real week of data before any duplicate claim is made. [Certain that it is uncalibrated]

### 5.4 Price data

No prices were collected, so nothing in this report depends on them. Planned source is Yahoo (`GC=F SI=F HG=F CL=F BZ=F`, 5-minute bars). Known limits to carry into Phase 2: Yahoo 5-minute history is capped at ~60 days; the chart API returns HTTP 429 without a cookie/crumb; futures have a daily settlement break (~22:00–23:00 UTC for metals, ~21:00–22:00 for energy) and a weekend gap, which must be forward-filled explicitly or +15m/+24h returns will silently span non-trading hours. Copper `HG=F` is COMEX, not LME — an LME-only move will not appear.[Certain]

### 5.5 Verdict on Phase 4/5

Role classification (TRIGGER / HEADLINE WIRE / ANALYSIS / NOISE) and the keep-drop ranking **cannot be settled from one poll**. The dead/stale/blocked half of the list can be cut now with certainty; every claim about speed, uniqueness or coverage is deferred. [Certain]

What *is* settled, from measured data only:

- Cut now [Certain]: all DEAD, STALE, BLOCKED and UNREACHABLE feeds in §2.
- TRIGGER candidates are thin: the only reachable official release feed is `fed_monetary` / `fed_all` / `fed_other`; EIA (inventories) is robots-blocked, so crude inventory triggers have **no** official feed. [Certain]
- `investing_*` cannot be an ANALYSIS feed: every item has an empty description, so the median is undefined, not zero. [Certain]
- Alert-worthiness [Guessing]: candidates worth testing as triggers are `oilprice_main`, `mining_com_main`, `cnbc_energy`, `et_commodities`, `businessstandard_commodities`, `wsj_markets`, `ft_commodities`. Everything else is a digest candidate at best until lag is measured.

## 6. Raw data and re-running

- SQLite: `/home/dnfy/Desktop/Projects/commodities-news/data/commodities_news.db` (on dnfyHome: `~/Desktop/commodities-news/data/commodities_news.db`)
- Tables: `feeds`, `robots`, `smoke_runs` (one row per poll), `smoke_items` (one row per item, with `desc_text`), `item_tags`.
- Scripts:

  | script | purpose |
  |---|---|
  | `smoke_test.py` | Phase 1: poll every feed once, store, verdict |
  | `tagger.py` | keyword tagging (importable, used by report) |
  | `spotcheck.py` | reproducible stratified sample for hand checking |
  | `report_phase1.py` | regenerates this file from SQLite |
  | `db.py` | schema + connection |
  | `keywords.py` | the keyword lists printed in §5.2 |

Re-run:
```bash
ssh dnfyhome 'cd ~/Desktop/commodities-news && python3 smoke_test.py feeds_to_test.txt'
python3 report_phase1.py
```

Not built (Phase 2+): 5-minute collector loop, backlog exclusion, cross-feed duplicate matcher, price collector, event-coverage and price-reaction analysis. Those need the 7–14 day window you deferred.
