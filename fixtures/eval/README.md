# Evaluation fixtures

The evaluation tests (`tests/test_eval_*.py`) build their databases from
explicit rows in `tests/test_eval_support.py`; they do not read this directory.
Nothing here is production data.

The synthetic layout used by the tests is:

* a 14-day window ending `2026-11-18T18:00:00Z`;
* ten clean 30-minute moves on ten weekdays at `04:00Z` (09:30 IST), each from
  one source and one session;
* three feeds: a fast wire, a slow wire with the same near-duplicate titles,
  and an untagged noise feed;
* synthetic analyses with citable `H1`/`D1`/`E1` ids and verifier issues.

If a fixture file is added later, keep it explicit and dated:

```json
{
  "note": "Synthetic evaluation fixture; no production data.",
  "now": "2026-11-18T18:00:00Z",
  "days": 14
}
```

Do not add credentials, real article text, or real recipient addresses.
