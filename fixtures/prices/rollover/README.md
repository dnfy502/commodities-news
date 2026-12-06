# Synthetic rollover fixture

Two 5-minute series for the same synthetic commodity on 2026-11-10,
09:00-11:00 IST:

- `front_5m.csv` is `GOLD26DECFUT` at roughly 60,000.
- `next_5m.csv` is `GOLD27FEBFUT` at roughly 66,000, a **10% higher level**.

A naive continuous series would show a false +10% jump at the roll. The tests
merge the two with `source="kite:GOLD26DECFUT"` and
`source="kite:GOLD27FEBFUT"` and assert that no 30-minute return spans the two
sources and that the price monitor creates zero triggers.

Synthetic data; never email or cite it.
