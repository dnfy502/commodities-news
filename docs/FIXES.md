# Audit fixes — 18 Nov 2026

The audit in [AUDIT.md](AUDIT.md) is left unchanged as the review record. This
file lists what changed, the regression test that holds each fix, and what was
not done.

**Baseline:** 795 tests green. **After the 44c0719 audit fixes:** 824 tests
green. **After the residuals below:** 836 tests green (`python3 -m unittest
discover -s tests`), `./scripts/dev_check.sh` rc=0.

## P0

### P0-1 — brief published verifier-rejected fallback bullets

**Fix.** `jobs/brief.py` now selects only `verdict='pass' AND fallback=0`
analyses, and only reads verifier bullets when the stored verifier verdict is
`pass`. Rejected/fallback rows are counted as `analyses_rejected`; when no
verified driver exists the summary says "No verified driver was found since the
last brief." The rejected claim is never printed.

**Test.** `tests/test_brief_drivers.py::BriefDriverTests::
test_fallback_analysis_is_not_a_verified_driver` is the audit reproduction
(fallback-only row -> 0 drivers, rejected claim absent, honest summary).

## P1

### P1-1 — no-clear subject said `driver: Gold`

**Fix.** `build_alert_subject(..., no_clear_driver=True)` emits `driver:
unclear`; `render_alert` passes the flag. A bare call with no flag and an empty
label also says `unclear` (the audit reproduction), because an empty label
cannot name a driver. The normal path passes an explicit `False` and keeps the
instrument fallback only when a driver exists but its short label is empty.

**Test.** `tests/test_mail_templates.py::AlertTemplateTests::
test_no_clear_subject_says_unclear` and the in-process replay test
`tests/test_integration_cli.py::CliIntegrationTests::
test_replay_labels_a_verifier_rejected_fallback` (subject and body).

### P1-2 — missing/invalid LLM credentials sent a "no driver" alert

**Fix.** `AnalysisOutcome` now carries `failure_kind`:
`verifier_rejected | provider_error | parse_error | budget_blocked |
unknown_error`. Only `verifier_rejected` may produce the spec's plain no-clear
alert. Provider/auth/transport/parse failures mark the trigger `failed`, add a
`health_problems` entry with the reason, and send no email. The same gate is in
replay.

**Test.** `tests/test_integration_cycle.py::CycleIntegrationTests::
test_missing_llm_key_is_an_outage_not_a_no_driver_alert` (zero alert rows,
failed trigger, run-log health problem). The genuine-rejection path is
`test_real_verifier_rejection_still_sends_a_plain_unclear_alert`.

### P1-3 — daily LLM spend cap sent no health email

**Fix.** When the cap is first reached in an IST day, the cycle sends exactly
one `[Health] LLM spend cap reached` email (subject constant
`SPEND_CAP_SUBJECT`), records it in `emails`, appends one run-log health
problem, marks the triggers `blocked_budget`, and makes no LLM call. Later
cycles find the day marker and do not duplicate it. This notice is separate
from the daily-email-cap notice and each can be sent once.

**Test.** `tests/test_integration_cycle.py::CycleIntegrationTests::
test_daily_llm_cap_blocks_the_call_and_marks_the_trigger` (one health email,
zero LLM calls, one run-log note, second cycle no duplicate).

### P1-4 — heartbeat spend accounting

**Fix.** `spent = SUM(cost_usd + allowance_usd)` for the IST day. The cap is
always `limits.llm_spend_cap_usd_per_day`; a Go allowance row is no longer
mistaken for the cap. The body reports `$6.00 of $5.00 CAP REACHED` and a
health problem when `spent >= cap`.

**Test.** `tests/test_heartbeat_health.py::HeartbeatTestCase::
test_allowance_only_row_above_the_configured_cap_reports_cap_reached` (exactly
the audit's `allowance_usd=6.0`, cap 5 reproduction).

### P1-5 — USD/INR never reached the context pack

**Fix.** `context/prices.py` canonicalises `usdinr`/`usd_inr` to `usd_inr`,
computes its same-window move with the normal source/boundary rules but no MCX
session gate, and adds it to every pack where both endpoints exist. A material
move (`>= 0.2%`) produces the code-derived line "USD/INR +0.4% over the same
window; part of the rupee move may be currency." Alerts show it under
BACKGROUND DATA; briefs show it in a CURRENCY section. The four-row move table
is unchanged and is not given a fifth row.

**Test.** `tests/test_context_prices.py::
test_usdinr_reaches_every_commodity_pack`,
`test_currency_line_only_when_material`, and
`tests/test_integration_cycle.py::CycleIntegrationTests::
test_usdinr_reaches_the_alert_background`.

### P1-6 — EIA/CFTC/FOMC release-window polling

**Fix.** Added `deploy/systemd/commodities-pollers.{service,timer}` (every 2
minutes, flock, `commodities pollers --due --live`) and
`commodities-event.{service,timer}` (every 5 minutes, `commodities cycle
--event-only --live`). The new CLI `pollers --due` runs `run_due_pollers`
against the configured DB; each poller checks its own window, so off-window
runs are no-ops. `--event-only` runs price monitor, a Fed-feed watch (only
`federalreserve.gov` feeds), event triggers, context, analyst and mailer, and
skips the full news collector and structured pollers. The FOMC regex now
matches only `FOMC`/`Federal Open Market Committee`, not any "statement".

**Test.** `tests/test_deploy_units.py` verifies the 2-minute and 5-minute
timers, their exact CLI argv, and the cron example. Cycle tests:
`test_event_only_cycle_is_quiet_without_a_due_event`,
`test_fed_watch_inserts_a_fomc_event_and_the_move_creates_a_trigger`, and
`test_non_fomc_fed_statement_does_not_create_an_event`.
`systemd-analyze verify deploy/systemd/*` exits 0.

### P1-7 — replay exited 0 and wrote a fallback `.eml` on LLM outage

**Fix.** Replay reads the stored analyst/verifier models, prints a prominent
`MODEL CHANGED` warning and exits 1 unless `--allow-model-change` is passed.
A provider/auth/parse failure prints the reason, exits 1, and writes no `.eml`.
A genuine verifier-rejection fallback still replays and is labelled in stdout
and in the subject (`driver: unclear`).

**Test.** `tests/test_integration_cli.py::CliIntegrationTests::
test_replay_with_no_key_fails_and_writes_no_email`,
`test_replay_refuses_a_model_change_without_the_override`, and
`test_replay_labels_a_verifier_rejected_fallback`.

### P1-8 — evaluation kill criterion counted fallback as verified

**Fix.** `eval/report.py` uses `moves.pass_only` for the 6-of-10 KILL gate.
`covered` (pass or fallback) remains a diagnostic. EVAL.md now states the
verified-only rule. Six fallback-only moves out of ten is a `KILL`.

**Test.** `tests/test_eval_report.py::KillCriteriaTests::
test_fallback_only_coverage_cannot_pass_the_kill_gate`.

### P1-9 — model-authored numbers/timestamps in bullets

**Fix.** `DriverBullet` is now strictly qualitative: after stripping the
trailing citation ids, any digit, clock time, percentage/currency symbol
rejects the bullet. `build_alert_message` drops rejected bullets; if none
remain it uses the no-clear variant. Provider failures still cannot alert.
`build_alert_message` also raises if handed a non-verifier failure outcome as
defence in depth.

**Test.** `tests/test_mail_templates.py::AlertTemplateTests::
test_model_numbers_and_timestamps_are_rejected_before_rendering` (the audit's
`9.9% at 03:00` bullet is rejected at construction; a clean qualitative bullet
passes) and `test_clean_bullet_cannot_forge_a_move_section`.

### P1-10 — FRED required notice missing

**Fix.** The one constant is still `pollers.fred.FRED_NOTICE`. AlertInput and
BriefInput carry a `fred_notice` flag set by code when the rendered pack/brief
contains a FRED-derived event (kind/name contains `fred`) or data
(series/source contains `fred`). The renderer appends a fixed `NOTICE` line
with the exact unbroken string; the model never writes it. A non-FRED email
does not contain it.

**Test.** `tests/test_mail_templates.py::AlertTemplateTests::
test_fred_notice_is_fixed_and_conditional`,
`tests/test_brief_drivers.py::BriefEventsTests::
test_fred_event_carries_the_required_notice` and
`test_brief_without_fred_material_omits_the_notice`, plus the alert equivalent
in `tests/test_integration_cycle.py`.

## P2 completed

* **P2-2** `ContextItem.to_dict()` now includes `headline_only`; replay keeps
  the label. Test: `test_context_assembler.py::
  test_headline_only_round_trips_through_the_stored_pack`.
* **P2-3** `BEFORE DELETE` abort triggers for `items`, `price_ticks`,
  `observations`, `analyses`; `migrate()` also reapplies the idempotent schema
  script so an older database gains the guards. Test: `test_db.py::
  test_raw_fact_tables_are_append_only` now covers DELETE.
* **P2-6** FOMC regex fixed (part of P1-6).
* **P2-7** A below-half event is marked `status='below_threshold'`; the next
  brief renders it with "below threshold; no alert" and no alert is sent.
  Test: `test_integration_cycle.py::
  test_event_trigger_below_half_threshold_creates_none` (status marker) and
  `test_brief_drivers.py::BriefEventsTests::
  test_below_threshold_event_is_rendered_as_a_note_only`.
* **P2-8** `DEFAULT_SKIP_SESSION_OPEN_MINUTES = 0`; a configured non-zero skip
  is still honoured. Test: `test_prices_triggers.py::
  test_first_thirty_minutes_of_a_session_can_trigger` and
  `test_configured_opening_skip_is_still_honoured`.
* **P2-9** The news collector's `finished_utc` uses the injected clock
  (`started`), not the host wall clock. Test: `test_news_collector.py::
  test_finished_utc_uses_the_injected_clock`.
* **P2-4** Stale docs corrected: OPERATIONS integrity-check command,
  ARCHITECTURE status/provider table/Kite paragraph, BRIEFS schema/fallback/
  spend sections, README historical "not built" section, and PRICES session-
  open text. History is marked rather than deleted.
* **P2-5** Each P0/P1 above has a regression test; the tests that encoded the
  old defects were replaced (brief fallback, no-clear subject, cap emails,
  heartbeat spend, empty-label subject, bullet numbers).

## Remaining P2

None from the original list. Request auditability is now closed (below).

### Re-audit residuals (N-1, N-2, N-3, N-4) and P2-1

* **N-1 — event duplication.** `hook_event_triggers` selects only
  `events.status='scheduled'`, writes one status per event
  (`triggered`/`below_threshold`), and links each event trigger with
  `triggers.event_id`. Schema v3 adds a partial unique
  `(event_id, instrument)` index; `_event_trigger_exists` is event-scoped.
  Tests: `test_integration_cycle.py::
  test_event_only_cycle_processes_one_due_event_exactly_once` (run1 1/1/1,
  run2 and run3 0 new) and `test_two_due_events_each_get_their_own_analysis`;
  migration tests cover v2→v3 and the unique index.
* **P1-6 residual — poller cadence.** Separate EIA (2 min) and CFTC (10 min)
  systemd units and cron lines call `pollers --due --only <source> --live`; the
  runner never bypasses the source window. The 30-minute full cycle covers the
  remaining sources such as FRED. `test_deploy_units.py` asserts the cadences
  and parses every argv with the real CLI.
* **N-2 — word numbers, Roman numerals, fractions, symbols.** The bullet guard
  now rejects number words in a numeric context, clock phrases, standalone
  Roman numerals beside a unit, superscripts, vulgar fractions and eight more
  currency symbols, while keeping "one of the drivers" and "a quarter of the
  market" qualitative. Tests cover every AUDIT.md:1106-1111 bypass.
* **N-3 — numeric-only verified bullets.** A verified pass with no publishable
  bullet now renders `driver: withheld` and says a verified analysis was
  withheld; the brief counts `analyses_withheld` and no longer says "No
  verified driver". The verifier prompt now forbids numeric bullets.
* **N-4 — below-threshold FRED notice.** The brief keeps the event kind in the
  note (`fred_release; below threshold; no alert`), so `_has_fred_material`
  renders the exact notice.
* **P2-1 — request auditability.** Schema v3 adds `analyses.requests_json`:
  every `AttemptRecord` with exact system/user prompts, retry issues, model,
  transport, request id and SHA-256 hashes of the raw response and payload.
  `commodities replay <id> --show-requests` prints it.
* **P2-4 residual history.** Some design documents still describe historical
  phase behaviour in sections explicitly labelled historical. No documented
  command fails on this host and no "not built" claim contradicts a green test.

## Conscious deviations / notes

* **CFTC cadence is split now.** The earlier shared 2-minute runner was a
  conscious deviation from the config's 10-minute CFTC text; it is replaced by
  source-scoped EIA (2 min) and CFTC (10 min) units. No source is attempted
  faster than its configured cadence.
* **Strict bullet validation** rejects digits and now also spelled-out numbers
  in a numeric context, clock phrases, Roman numerals beside a unit,
  superscripts and fractions. That is deliberate: any model number could
  contradict the code-computed MOVE block. Numbers that matter should be added
  as code-derived lines (as USD/INR now is).
* **FRED notice line** is intentionally longer than `MAX_WIDTH`, like the fixed
  footer, so the required exact string is not reflowed.
* **Schema version is 3.** v3 adds `triggers.event_id` (partial unique index),
  `analyses.requests_json`, and a real v2→v3 migration; v1 databases chain
  through v2.
