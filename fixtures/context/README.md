# Context fixtures

Everything in this directory is **synthetic**. It is not market data and must
never be emailed, cited as evidence or used to calibrate thresholds.

- `seed.json` seeds a throwaway SQLite database for
  `python -m commodities.context --fixture`. It contains two feeds (one wire,
  one official `fed_` feed), headlines inside and outside the window, a
  backlog row, an undated row, structured observations covering the relevance
  map and the unknown-series exclusion, calendar events (past, recent,
  upcoming, irrelevant) and same-source price ticks for the other instruments.

The `--fixture` command creates a temporary DB under the system temp directory
and deletes it on exit. No repository file and no real database is touched.
