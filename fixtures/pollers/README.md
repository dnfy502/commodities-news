# Poller fixtures

These are fixture bodies for the structured-data pollers. Parsers never touch
the network in tests; every field and every failure path is exercised from
these files.

Provenance:

* `eia_wstk_WCESTUS1_2026-11-06.json` — shape from `docs/research/data-sources.md`
  §2 and §9. The 2026-11-06 value `414417` and unit `MBBL` are the verified
  values; the two earlier weeks are illustrative but use the same unit.
* `cftc_cot_2026-11-10.json` — shape and the four contract codes/values from
  `docs/research/data-sources.md` §4 (gold, silver, copper, WTI-PHYSICAL). The
  prior-week gold row and the near-miss rows (MICRO GOLD, WTI FINANCIAL, ICE
  WTI) are included to prove code filtering.
* `fred_release_dates_*.json` — documented `release/dates` shape from
  `docs/research/data-sources.md` §3. Dates are illustrative future dates.
* `westmetall_2026-11-16.html` — table shape from
  `docs/research/data-sources.md` §6, including the verified copper value
  `327,475` t and the Unicode-minus change `−1,625`.
* `lme_cloudflare_403.html` — representative Cloudflare interstitial.
* `cmegroup_403.json` — the CME block notice quoted in
  `docs/research/data-sources.md` §5.

Negative fixtures are deliberately malformed and must raise `SchemaChanged`;
a poller must never convert a missing field into zero.
