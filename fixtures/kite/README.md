# Synthetic Kite fixtures

These files are **synthetic** and exist only for offline parser and roll-rule
tests. They are not a live Kite download and must not be used to trade or to
calibrate a production threshold.

- `instruments_MCX.csv` — the documented Kite dump column shape with the four
  real underlyings plus deliberate lookalikes (`GOLDM`, `GOLDGUINEA`,
  `GOLDPETAL`, `SILVERM`, `SILVERMIC`, `CRUDEOILM`), an expired contract and an
  option row. Expiries match the 2026-11-18 research snapshot.
- `instruments_all.csv` — a tiny CDS segment with monthly and weekly USD/INR
  futures, used to check that `quote_usdinr()` prefers the monthly contract.

The real client is tested with an injected transport; no test opens a socket.
