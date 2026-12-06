# Fixtures

Everything here is **synthetic** and exists only for offline tests and replays.
It is not market data and must never be emailed, cited as evidence or used to
calibrate thresholds.

- `prices/*.csv` — 500 five-minute OHLCV rows per instrument, UTC timestamps in
  `...Z` form. `gold_5m.csv` contains one intentional +1.5% move over 30
  minutes starting at `2026-11-10T01:00:00Z`; the other series are noise. The
  first lines of each file state this label.
- `news/sample_feed.xml` — a synthetic RSS 2.0 feed with 10 dated items and
  descriptions. Links point at `example.com`; no article page is real.
