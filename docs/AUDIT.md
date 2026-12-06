# Audit — commodities-news

**Audited tree:** `4bee6e4` (`Fix: eval report/bakeoff subcommand wiring`) plus the
final clean working tree at 2026-11-18 01:15 UTC. The tree changed twice during
the audit (the builder fixed an eval `NameError`, the live `doctor` probe, demo
feed health and the alert-subject formatter). The results below are from the
final tree. The initial, transient eval failure is recorded in the command table
so it is not mistaken for an open defect.

**Verdict: NOT READY.** One P0 and ten P1 findings. The product is substantially
built and the final test suite is green, but a live brief can publish a
verifier-rejected claim, and several safety/operational rules (LLM outage
handling, the LLM spend cap, USD/INR context, release-window polling, replay
failure, evaluation coverage) are not met.

---

## 1. Test and command results

| Command | Result | Notes |
|---|---|---|
| `python3 -m unittest discover -s tests -v` | **PASS** (795 tests) | Initial audit run at 00:47 UTC failed 9 eval tests with `NameError: fetch_one`; the builder fixed it during the audit. Final run at `4bee6e4` is `OK`. |
| `./scripts/dev_check.sh` | **PASS** | `dev check passed`; final run after the fixes. |
| `python3 -m commodities init-db --db /tmp/audit-final.db` | **PASS** | `schema v2, journal=wal, foreign_keys=True`; idempotent on a second run. |
| `python3 -m commodities demo --db /tmp/audit-final-demo.db --outbox /tmp/audit-final-outbox --now 2026-11-17T10:30:00+05:30` | **PASS** | 3 headlines, 248 ticks, 1 trigger; cycle ok (7 steps), 1 analysis; 1 alert + 1 brief + 1 health `.eml`. |
| `python3 -m commodities replay 1 --db /tmp/audit-final-demo.db --dry-run` | **PASS exit 0, wrong output** | Exits 0 with `verdict=fail, fallback=True` under no API key and writes an `.eml` headed `driver: Gold`; see P1-7. |
| `python3 -m commodities brief --kind morning --db /tmp/audit-final-demo.db --dry-run` | **PASS** | Writes a brief; see P0-1 for the fallback-driver defect. |
| `python3 -m commodities heartbeat --db /tmp/audit-final-demo.db --dry-run --always` | **PASS** | Writes a health `.eml`; spend reporting defect only appears with Go allowance rows (P1-4). |
| `python3 -m commodities backup --db /tmp/audit-final-demo.db` | **PASS** | 208 KiB, 11 tables, `integrity_check=ok`, retention 14, mode 0600. |
| `python3 -m commodities doctor --db /tmp/audit-final-demo.db` (live) | **PASS** | `result: OK`; the earlier live-doctor outbox bug is fixed. |
| `python3 -m commodities doctor --dry-run --db /tmp/audit-final-demo.db` | **PASS** | 4 warnings, 9 notes; no secret values printed. |
| `python3 -m commodities.pollers --list` | **PASS** | 3/5 enabled; EIA/FRED keys missing, CME/LME blocked. |
| `python3 -m commodities.eval report --db /tmp/audit-final-demo.db --days 14` | **PASS** | Report renders; `Decision: KILL` on the synthetic demo, which is expected for one analysis/ten synthetic moves. |
| `python3 -m commodities eval report --db /tmp/audit-final-demo.db --days 14` | **PASS** | New subcommand wiring works. |
| `python3 -m commodities.llm --selftest` | **PASS** | `pass`, `retry`, `fallback` all true; no key/network. |
| `python3 -m commodities.prices --replay fixtures/prices --write /tmp/audit-final-prices.db` | **PASS** | 2,000 ticks, 1 trigger, 30-minute window. |
| `python3 -m commodities.news --replay fixtures/news --write /tmp/audit-final-news.db` | **PASS** | 5/5 feeds alive, 19 new, 1 duplicate, 7 backlog. |
| `python3 -m commodities replay 1 --db … --dry-run` with `OPENCODE_API_KEY` unset | **FAIL (exit 0)** | Should fail, not write a fallback `.eml`; P1-7. |

### Database checks

- Schema v2 has all 11 tables, integer primary keys and `created_at` on every table.
- `UPDATE items`, `UPDATE analyses` are blocked by triggers. `DELETE FROM items`
  is **not** blocked (P2-3).
- Re-running the demo with the same clock produced no duplicate `items`,
  `price_ticks`, `triggers`, `analyses` or `emails` rows. `run_log` correctly has
  one row per run (2 cycles, 2 briefs, 2 heartbeats); the second brief and
  heartbeat are `suppressed` as designed.
- Demo rerun summary still reports `1 alert, 1 brief, 1 health .eml` because it
  counts pre-existing files in the outbox, not new sends. Minor reporting issue.

---

## 2. Findings by severity

### P0-1 — A brief publishes a verifier-rejected bullet from a fallback analysis as a driver

**Spec:** SPEC.md:25 (“only a pass is emailed”), SPEC.md:29 and 118 (“A second
failure sends a plain move alert that says the driver is unclear, rather than a
guess”). The brief must contain “drivers found” (SPEC.md:186), not rejected
claims.

**Evidence:** `src/commodities/jobs/brief.py:707-709` explicitly adds
`COALESCE(a.fallback, 0) = 1` to the brief query. `brief.py:754-758` then takes
`verifier.bullets` from that row without checking `verifier.verdict == "pass"`.
`brief.py:760-765` falls back to the analyst’s top claim when there are no usable
verifier bullets. A real fallback row has `verdict='fail'`, `fallback=1`, and the
verifier’s rejected/ambiguous bullets in `verifier_json`.

**Reproduction:**

```bash
cd /home/dnfy/Desktop/commodities-news
python3 - <<'PY'
import sys, tempfile
sys.path.insert(0, "tests"); sys.path.insert(0, "src")
from pathlib import Path
import test_brief_common as kit
from commodities.jobs.brief import BriefRequest, run_brief
tmp = Path(tempfile.mkdtemp())
cfg = kit.load_test_config(tmp)
conn = kit.make_db(tmp)
now = kit.at(18, 3, 0)
kit.add_run(conn, "brief:morning", kit.at(17, 3, 0), status="sent")
# Shape written by a real two-failure analysis: verdict fail, fallback=1.
kit.add_analysis(conn, "gold", kit.at(17, 9, 0), verdict="fail", fallback=True,
                 bullets=["The rejected claim that the Fed caused the move [E1]."])
r = run_brief(cfg, conn, BriefRequest("morning", now))
body = conn.execute("select body from emails where id=?", (r.email_id,)).fetchone()[0]
print("\n".join(body.splitlines()[:25]))
PY
```

**Expected:** `DRIVERS SINCE LAST BRIEF` says no verified driver; the rejected
claim is not printed.
**Actual:** `SUMMARY - Drivers were found since the last brief.` and
`DRIVERS SINCE LAST BRIEF - Gold: The rejected claim that the Fed caused the move
[E1: FOMC statement, …]`.

**Test that hides it:** `tests/test_brief_drivers.py:90-101` uses
`verdict="fail"` with `fallback=True` and asserts the rejected bullet *is*
present. This is a test asserting the defect, not the contract.

**Suggested fix:** Exclude `fallback=1` rows from driver bullets, or include
them only under an explicit `NOT VERIFIED` heading with the verifier’s issues.
A fallback alert is a move alert, not a source of verified drivers. Acceptance:
the reproduction above prints no rejected claim; a real fallback fixture has
`drivers == 0`.

---

### P1-1 — A no-clear-driver alert gets the subject `driver: Gold`, not `driver: unclear`

**Spec:** SPEC.md:278 says the no-clear variant is “the MOVE block, then one line
saying no supported driver was found”; SPEC.md:287 says subjects are built from
the trigger and the top driver’s short label. There is no top driver.

**Evidence:** `src/commodities/mail/render.py:30-35` passes an empty label when
`no_clear_driver` is true. `src/commodities/mail/templates.py:356` then falls
back to the instrument name. `build_alert_subject("Gold", -1.4, 30, "")` returns
`[Commodities] Gold -1.4% in 30 min | driver: Gold`.

**Reproduction:**

```bash
cd /home/dnfy/Desktop/commodities-news
PYTHONPATH=src python3 -c \
  "from commodities.mail.templates import build_alert_subject; print(build_alert_subject('Gold', -1.4, 30, ''))"
env -u OPENCODE_API_KEY python3 -m commodities replay 1 \
  --db /tmp/audit-final-demo.db --dry-run
```

**Expected:** `[Commodities] Gold -1.4% in 30 min | driver: unclear`.
**Actual:** `[Commodities] Gold -1.4% in 30 min | driver: Gold` (the replay `.eml`
shows the same). The body then says “No supported driver was found.”

**Suggested fix:** Have `render_alert` pass the literal `unclear` for the
no-clear variant, or teach `build_alert_subject` about `no_clear_driver`.
Acceptance: a no-clear alert and its replay both have `driver: unclear`; a
normal empty label may still use a safe fallback.

---

### P1-2 — Missing `OPENCODE_API_KEY` sends a normal-looking “no supported driver” alert

**Spec:** SPEC.md:25 (“only a pass is emailed”), SPEC.md:118 (fallback is for a
rejected draft), SPEC.md:324 (`doctor`/heartbeat should surface operational
failures). A missing key is an outage, not a verified “no driver” result.

**Evidence:** With no key, `build_llm_clients` constructs the client; the key is
read at call time (`src/commodities/llm/transports.py:487-493`). `run_analysis`
catches the error and returns `fallback_used=True` (`src/commodities/llm/orchestrator.py:606-630,
753-774`). `_analysis_status` maps anything that is not “Verifier rejected” to
`failed` (`src/commodities/jobs/cycle.py:738-744`), but `hook_mailer` only skips
`blocked_budget`/`blocked_no_data` (`cycle.py:1100-1103`) and `build_alert_message`
turns any `not outcome.ok` into a no-clear alert (`cycle.py:1009`).

**Reproduction:**

```bash
cd /home/dnfy/Desktop/commodities-news
python3 - <<'PY'
import sys, tempfile, os
sys.path.insert(0, "tests"); sys.path.insert(0, "src")
from pathlib import Path
import _support as s
from commodities.db import init_db, sync_feeds, insert_item, insert_trigger
from commodities.models import FeedItem, Trigger
from commodities.timeutil import parse_utc
from commodities.config import load_config
from commodities.jobs.cycle import run_cycle
tmp = Path(tempfile.mkdtemp()); now = parse_utc("2026-11-18T10:30:00+05:30")
data = s.config_dict()
data["llm"] = {"provider": "opencode_go", "base_url": "https://opencode.ai/inference/go",
               "temperature": 0, "max_tokens": 2048, "api_key_env": "OPENCODE_API_KEY"}
data["mail"] = {"provider": "null"}
data["feeds"] = [{"name": "synthetic_wire", "url": "https://example.com/f.xml",
                  "role": "wire", "enabled": False, "reason": ""}]
data["paths"] = {"db": str(tmp/"var"/"x.db"), "log_dir": str(tmp/"log"),
                 "outbox_dir": str(tmp/"outbox"), "fixtures_dir": str(Path("fixtures").resolve())}
for key in ("OPENCODE_API_KEY", "COMMODITIES_DB"):
    os.environ.pop(key, None)
cfg = load_config(s.write_config(tmp, data), load_env=False)
conn = init_db(cfg.paths.db, now=now); sync_feeds(conn, cfg.feeds, now=now)
fid = conn.execute("select id from feeds where name='synthetic_wire'").fetchone()[0]
insert_item(conn, fid, FeedItem("synthetic_wire", "g", "https://example.com/a",
                                "Gold falls", "dollar", now, now, ("gold",), ()), now=now)
insert_trigger(conn, Trigger("gold", "price", parse_utc("2026-11-18T04:30:00Z"),
                             parse_utc("2026-11-18T05:00:00Z"), -1.4, 0.6), now=now)
class P:
    name = "fake"
    def bars(self, *a, **k): return []
    def latest_ticks(self, *a): return []
r = run_cycle(cfg, conn, dry_run=True, now=now, price_provider=P())
print("report ok", r.ok)
print([(s.name, s.status) for s in r.steps])
print([dict(x) for x in conn.execute("select kind, subject, status from emails")])
PY
```

Observed:

```
report ok False
[('price_monitor','ok'), ('news_collector','skipped'), ('data_pollers','skipped'),
 ('event_triggers','skipped'), ('context_assembler','ok'),
 ('analyst_verifier','failed'), ('mailer','ok')]
emails: alert / [Commodities] Gold -1.4% in 30 min | driver: Gold / dry_run
```

**Expected:** the analysis step fails visibly, no alert is sent, and a health
problem is recorded for the next heartbeat.
**Actual:** a live recipient gets an alert that says “No supported driver was
found” even though no LLM call happened. On a real outage this repeats for every
trigger.

**Suggested fix:** Distinguish verifier-rejection fallback from provider/auth
failure. Only the former may produce the no-clear alert. Add the provider failure
to `health_problems` and skip the mailer for that trigger. Acceptance: no-key
cycle writes no `emails` row for the trigger and the run-log/heartbeat contains
the failure.

---

### P1-3 — The daily LLM spend cap does not send the required health email

**Spec:** SPEC.md:324: “Provide a daily LLM spend cap that stops analysis and
sends a health email when hit.”

**Evidence:** `src/commodities/jobs/cycle.py:819-829` marks the trigger
`blocked_budget` and appends a string to `ctx.state["health_problems"]`.
`cycle.py:1281` writes that list into the cycle `run_log` detail, but no mailer
is called for it. `cycle.py:1100-1103` skips `blocked_budget` entirely.
`tests/test_integration_cycle.py:489` asserts `emails == 0` after the cap is hit,
so the test encodes the missing email.

**Reproduction:** The test itself:

```bash
cd /home/dnfy/Desktop/commodities-news
python3 -m unittest discover -s tests -p 'test_integration_cycle.py' -v
```

or seed an analysis with `allowance_usd=0.02` and `limits.llm_spend_cap_usd_per_day=0.01`
and run one cycle with a pending trigger. Observed: `blocked_budget`, one cycle
run-log row with `health_problems`, **0 emails**.

**Expected:** one `[Health]` email (once per day) stating the cap was reached,
plus the same run-log note.
**Actual:** only the run-log note; the operator sees silence until the 09:00
heartbeat, and the heartbeat’s spend calculation is also wrong (P1-4).

**Suggested fix:** Send the health message from the cycle when the cap is first
hit, or set a state flag that the next heartbeat consumes. Acceptance:
cap-reached cycle produces exactly one health email and still does not call the
LLM; repeated cycles do not produce duplicate notices.

---

### P1-4 — Heartbeat misreports LLM spend and cannot see a Go allowance cap

**Spec:** SPEC.md:324 and docs/LLM.md:256: budget is `cost_usd + allowance_usd`.
On Go `cost_usd` is zero, so a cap keyed only on cost never fires.

**Evidence:** `src/commodities/jobs/heartbeat.py:430-468` computes `spent` as
`SUM(cost_usd)` only, then uses `MAX(allowance_usd)` as the **cap**. It never
adds allowance to spend and replaces the configured cap with the largest
allowance value. In contrast, the cycle’s `_spend_today` (`cycle.py:702-728`)
does use allowance.

**Reproduction:**

```bash
cd /home/dnfy/Desktop/commodities-news
python3 - <<'PY'
import sys, tempfile
sys.path.insert(0, "tests"); sys.path.insert(0, "src")
from pathlib import Path
import _support as s
from commodities.config import load_config
from commodities.db import init_db, insert_analysis, sync_feeds
from commodities.jobs.heartbeat import run_heartbeat
from commodities.jobs.cycle import _spend_today
from commodities.timeutil import parse_utc
tmp = Path(tempfile.mkdtemp()); now = parse_utc("2026-11-18T09:00:00+05:30")
data = s.config_dict(); data["limits"]["llm_spend_cap_usd_per_day"] = 5
data["paths"] = {"db": str(tmp/"var"/"x.db"), "log_dir": str(tmp/"log"),
                 "outbox_dir": str(tmp/"outbox"), "fixtures_dir": str(Path("fixtures").resolve())}
for f in data["feeds"]: f["enabled"] = False
cfg = load_config(s.write_config(tmp, data), load_env=False)
conn = init_db(cfg.paths.db, now=now); sync_feeds(conn, cfg.feeds, now=now)
insert_analysis(conn, context_json={"trigger": {"instrument": "gold"}},
                model_analyst="a", model_verifier="v", verdict="pass",
                allowance_usd=6.0, billing_source="opencode_go", now=now)
print("cycle spend today:", _spend_today(conn, now), "config cap: 5")
hb = run_heartbeat(cfg, conn, now=now, dry_run=True, always=True)
print("heartbeat:", hb.spend_today_usd, "of", hb.spend_cap_usd,
      "over?", bool(hb.counts.get("budget_over")))
PY
```

Observed: `cycle spend today: 6.0 config cap: 5` and
`heartbeat: 0.0 of 6.0 over? False`.

**Expected:** `$6.00 of $5.00`, `CAP REACHED`, and a health problem.
**Actual:** `$0.00 of $6.00`, no `CAP REACHED`; the configured cap is silently
replaced by the allowance value.

**Suggested fix:** `spent = SUM(cost_usd + allowance_usd)`, `cap = config.limits.llm_spend_cap_usd_per_day`
(or the documented allowance-cap semantics), and alert on `spent >= cap`. Add a
test with a Go allowance row above the config cap.

---

### P1-5 — USD/INR is fetched but never reaches the context pack

**Spec:** SPEC.md:76: “A move can come from USD/INR as well as from the
commodity, so the context pack must include USD/INR and say so when the currency
explains part of a move.”

**Evidence:** `src/commodities/prices/monitor.py:366-375` stores a USD/INR quote
as an `instrument='usdinr'` row in `price_ticks`. `src/commodities/context/prices.py:143-183`
builds `prices` only from configured instruments and explicitly excludes
`usd_inr` (`KNOWN_INSTRUMENTS` is gold/silver/copper/crude). `src/commodities/context/data.py:102-105`
would map an observation named `usd_inr*`, but no poller or monitor writes such
an observation; the monitor writes a price tick.

**Reproduction:**

```bash
cd /home/dnfy/Desktop/commodities-news
python3 - <<'PY'
import sys, tempfile
sys.path.insert(0, "src")
from pathlib import Path
from commodities.db import init_db, insert_price_ticks
from commodities.models import Tick, Trigger
from commodities.config import load_config
from commodities.timeutil import parse_utc
from commodities.context.assembler import build_context_pack
cfg = load_config("config/config.yaml", load_env=False)
db = Path(tempfile.mkdtemp()) / "x.db"; c = init_db(db)
now = parse_utc("2026-11-18T05:00:00Z"); start = parse_utc("2026-11-18T04:30:00Z")
for inst in ("gold", "silver", "copper", "crude"):
    insert_price_ticks(c, [Tick(inst, start, 100.0, "k"), Tick(inst, now, 101.0, "k")], now=now)
insert_price_ticks(c, [Tick("usdinr", start, 84.0, "k"), Tick("usdinr", now, 85.0, "k")], now=now)
pack = build_context_pack(c, Trigger("gold", "price", start, now, 1.0, 0.6), config=cfg, now=now).pack
print("prices:", [p.instrument for p in pack.prices])  # ['copper', 'crude', 'silver']
print("data:", [d.series for d in pack.data])          # []
PY
```

**Expected:** a USD/INR price/data entry (and ideally a derived “INR contributed
X of the move” line) in every relevant pack.
**Actual:** the pack has only the other three commodities; no currency context.

**Suggested fix:** Write the USD/INR quote as an `observations` series
`usd_inr` (or add `usdinr` to the price context with a display label) and add a
code-derived currency-contribution field/line. Acceptance: the script prints a
USD/INR entry; an alert on a USD/INR-driven move names the currency.

---

### P1-6 — EIA/CFTC/FOMC release-window polling is not actually tighter

**Spec:** SPEC.md:169: “The FOMC and EIA release windows keep their tighter
polling.” SPEC.md:175: EIA “Wednesdays, every 2 minutes in the window after the
10:30 ET release.” The config also requests every 2 minutes for EIA and every 10
minutes for CFTC (`config/config.yaml:414,435`).

**Evidence:** The only scheduler that calls `run_due_pollers` is the cycle hook
(`src/commodities/jobs/cycle.py:281-294`). The shipped cycle timer is
`OnUnitActiveSec=30min` (`deploy/systemd/commodities-cycle.timer:15-16`), and
there is no 2-minute or 10-minute poller timer in `deploy/systemd/`. The
`interval_minutes` field on the schedule only documents intent; it does not
schedule anything.

**Reproduction:**

```bash
cd /home/dnfy/Desktop/commodities-news
ls deploy/systemd/*.timer
python3 -m commodities.pollers --list
grep -n 'OnUnitActiveSec' deploy/systemd/commodities-cycle.timer
```

**Expected:** EIA receives ~45 attempts in the 90-minute window, CFTC ~9, and
the FOMC event is handled 15 minutes after publication.
**Actual:** EIA/CFTC are attempted at most every 30 minutes; FOMC is likewise
subject to the 30-minute cycle. A release at 10:30 ET can be picked up as late
as 11:00 ET, not 10:32.

**Suggested fix:** Add a separate short-lived poller timer (flock-protected) for
the release windows, or make the cycle cadence 2 minutes during those windows.
Acceptance: unit/timer test shows at least one 2-minute trigger for EIA and one
10-minute trigger for CFTC; docs and config agree.

---

### P1-7 — Replay with a missing key exits 0 and writes a fallback `.eml`

**Spec:** SPEC.md:323: “Provide a replay command that re-runs an analysis from
its stored context pack.” The replay must not silently substitute a fallback for
a failed LLM call.

**Evidence:** `src/commodities/cli.py:709-781` builds clients, calls
`run_analysis`, and always writes the rendered message. `run_analysis` converts
the missing-key/API error into `fallback_used=True` instead of raising
(`src/commodities/llm/orchestrator.py:606-630, 753-774`). The command prints
`verdict=fail, fallback=True` and returns 0.

**Reproduction:**

```bash
cd /home/dnfy/Desktop/commodities-news
env -u OPENCODE_API_KEY python3 -m commodities replay 1 \
  --db /tmp/audit-final-demo.db --dry-run; echo "exit=$?"
```

**Expected:** nonzero exit and a clear “LLM unavailable / no key” error; no
`.eml` that looks like a valid analysis.
**Actual:** exit 0, `wrote …-driver-gold-….eml`; the file says “No supported
driver was found” and has `driver: Gold` in the subject. The replay query
(`src/commodities/cli.py:729-731`) does not read
`analyses.model_analyst/model_verifier`, so a changed model or `provider: stub`
also replays silently with no warning.

**Suggested fix:** In replay, treat `outcome.fallback_used` (or an `ok=False`
outcome) as a failure, print the failure reason, and exit 1. Compare the stored
models with the configured ones and either fail or print a prominent
`MODEL CHANGED` warning. Do not write an `.eml` unless a genuine
verifier-rejection fallback is being replayed and clearly labelled. Acceptance:
missing key gives exit 1 and no new outbox file; a changed model is reported.

---

### P1-8 — Evaluation kill criterion counts fallback as “verified” coverage

**Spec:** SPEC.md:335: “Of the 10 largest 30-minute moves in the window, how many
had a plausible driver found **and verified**.” A fallback is explicitly a plain
alert that says the driver is unclear (SPEC.md:29, 118).

**Evidence:** `src/commodities/eval/moves.py:21-25` defines coverage as
`verdict=pass OR fallback=1`; `src/commodities/eval/report.py:254-259` uses
`moves.covered` for the KILL decision and only mentions `pass_only` in the detail
text. `tests/test_eval_moves.py:150-179` asserts a fallback-only move counts as
covered. The report can therefore print `PASS` for 10/10 fallback alerts and
only `pass_only 0/10` in the detail.

**Reproduction:**

```bash
cd /home/dnfy/Desktop/commodities-news
python3 -m unittest discover -s tests -p 'test_eval_moves.py' -v
# test_coverage_counts_pass_and_fallback_with_pass_only_shown passes:
# covered=6, pass_only=5 after one fallback-only move.
```

Seed six of the ten largest moves with `fallback=1` analyses and none with
`verdict=pass`; the report decision is `PASS` even though no driver was
verified.

**Expected:** the kill criterion uses `pass_only` (or explicitly reports two
criteria and refuses to pass the verified one).
**Actual:** a product that produces only “driver unclear” alerts can pass the
kill gate.

**Suggested fix:** Make the KILL decision use `pass_only`, and keep `covered`
as a separate diagnostic. Update EVAL.md and the tests. Acceptance: 6/10
fallback-only reports KILL.

---

### P1-9 — LLM bullets may contain model-authored numbers and timestamps that contradict the code-computed MOVE

**Spec:** SPEC.md:246: “The email body is built from the verifier’s bullets plus
fields computed in code (move, times, sources). The LLM never writes headers,
numbers pulled from prices, or timestamps.”

**Evidence:** `DriverBullet` only strips trailing citation markers
(`src/commodities/mail/templates.py:449-…`); it does not reject digits or
timestamps. `build_alert_message` accepts any verifier bullet with a resolvable
citation (`src/commodities/jobs/cycle.py:1010-1017`). The subject formatter
strips digits, but the body does not.

**Reproduction:**

```bash
cd /home/dnfy/Desktop/commodities-news
python3 - <<'PY'
import sys
sys.path.insert(0, "src")
from commodities.mail.templates import AlertInput, DriverBullet, SourceRef, MoveRow, render_alert_body
from commodities.models import Trigger
from commodities.timeutil import parse_utc
t = Trigger("gold", "price", parse_utc("2026-11-18T04:30:00Z"), parse_utc("2026-11-18T05:00:00Z"), -1.4, 0.6)
ref = SourceRef("H1", "Wire", published_utc=parse_utc("2026-11-18T04:50:00Z"), seen_utc=parse_utc("2026-11-18T04:51:00Z"))
a = AlertInput(trigger=t, recipients=("r@example.com",), sender="s@example.com",
               moves=(MoveRow("gold", "Gold", -1.4, 30),),
               bullets=(DriverBullet("Gold fell 9.9% at 03:00 IST", (ref,)),),
               background=(), unknowns=())
print(render_alert_body(a))
PY
```

**Actual:** MOVE says `Gold -1.4%`, LIKELY DRIVER says `Gold fell 9.9% at 03:00
IST`. A contradictory number and timestamp are sent in the same email.

**Suggested fix:** Validate every verifier bullet against the pack: reject
digit-bearing claims unless they match a context value, and reject timestamps
not supplied by code. Alternatively require the verifier to emit only
qualitative bullets and append all numbers from code. Acceptance: the
reproduction is rejected at render/build time; a contradictory bullet cannot
reach `emails.body`.

---

### P1-10 — The FRED required notice is never included in an email

**Supporting contract:** `docs/research/data-sources.md:778`: FRED’s terms
“require a fixed notice string; v1 should keep dates only and put the notice in
the footer.” The code defines the notice as `FRED_NOTICE`
(`src/commodities/pollers/fred.py:57-60`) and even documents that it is required,
but no mailer/template/brief/heartbeat code reads it.

**Reproduction:**

```bash
cd /home/dnfy/Desktop/commodities-news
grep -R "FRED_NOTICE" src/commodities/mail src/commodities/jobs || echo "not rendered anywhere"
```

**Expected:** a FRED-derived event/brief carries the required attribution.
**Actual:** no email contains the notice; the fixed footer is only
“Automated summary of public sources…”.

**Suggested fix:** Add the FRED notice as a fixed line in the footer or in the
brief’s supply/events section whenever FRED data is present. Keep the existing
spec footer sentence; do not let the model write either. Acceptance: a brief
seeded with a FRED event contains the exact notice string.

---

## P2 findings

### P2-1 — The full LLM request is not stored, despite the audit rule

**Spec:** SPEC.md:146 (analyses stores the exact context pack) and SPEC.md:191
(“Store the full request and response in the analyses table”).

**Evidence:** `src/commodities/jobs/cycle.py:755-793` stores only the last
analyst/verifier response text (`_last_response_text`) or a safe draft; the
`AttemptRecord`s (system prompt, user prompt, retry issues, raw request) are
discarded. `src/commodities/schema.sql:115-136` has no request column. Replay
can rebuild the prompt from the context pack and current prompt code, but cannot
audit exactly what was sent, especially the retry attempt.

**Suggested fix:** Store the request payload/attempts as JSON (new table or
columns), or at least store the retry issues and a prompt version/hash.
Acceptance: `replay` can print the exact stored request and compare it with a
reconstructed one.

---

### P2-2 — `headline_only` is not serialized, so replay drops the required label

**Spec:** SPEC.md:285: “Headline-only sources are labelled ‘headline only’.”

**Evidence:** `src/commodities/models.py:416-424` omits `headline_only` from
`ContextItem.to_dict()`. `ContextPack.from_json` therefore defaults it to false.
The live alert is correct because it builds `SourceRef` from the in-memory pack,
but `replay` reads the stored pack and prints a source line without the label.

**Reproduction:**

```bash
cd /home/dnfy/Desktop/commodities-news
python3 - <<'PY'
import sys
sys.path.insert(0, "src")
from commodities.models import ContextPack, ContextItem, ContextTrigger
from commodities.timeutil import parse_utc
now = parse_utc("2026-11-18T05:00:00Z")
p = ContextPack(ContextTrigger("gold", -1.4, parse_utc("2026-11-18T04:30:00Z"), now),
                items=(ContextItem("H1", "Wire", now, now, "Gold falls", "", True),))
q = ContextPack.from_json(p.to_json())
print(p.items[0].headline_only, q.items[0].headline_only)  # True False
PY
```

**Suggested fix:** Include `headline_only` in `to_dict()` (and optionally in the
LLM-facing JSON; it is useful context). Add a round-trip test. Acceptance:
replayed source line contains `headline only`.

---

### P2-3 — “Append-only” fact tables allow DELETE

**Spec:** SPEC.md:144: “Raw inputs are never overwritten. Corrections are new
rows.” ARCHITECTURE.md:65 calls `items`, `price_ticks`, `observations` and
`analyses` append-only.

**Evidence:** `src/commodities/schema.sql:171-194` defines only `BEFORE UPDATE`
triggers. `DELETE FROM items WHERE id=1` succeeds; the database can lose an
audit fact.

**Reproduction (use a disposable copy of any seeded demo DB):**

```bash
cd /home/dnfy/Desktop/commodities-news
cp /tmp/audit-final-demo.db /tmp/audit-delete-test.db
python3 - <<'PY'
import sqlite3
c = sqlite3.connect("/tmp/audit-delete-test.db")
print(c.execute("delete from items where id=1").rowcount)  # succeeds
PY
```

**Suggested fix:** Add `BEFORE DELETE` triggers with the same abort message for
the four fact tables, or explicitly document that deletion is an operator-only
maintenance operation. Acceptance: `DELETE FROM items` raises `IntegrityError`.

---

### P2-4 — Stale/incorrect docs and one broken documented command

- `docs/OPERATIONS.md:252` still uses the `sqlite3` CLI, which is not installed
  on this host; the earlier checklist command was fixed to use Python, this one
  was missed. Replace with a `python3 -c` snippet.
- `docs/ARCHITECTURE.md:3-6,119` still says the build is “foundation (step 1)
  complete”, `KiteProvider` is a stub, and later phases are stubs; the product is
  integrated.
- `docs/BRIEFS.md:137,288` says “current schema v1” and no cost/allowance
  columns; schema v2 has both and the brief code uses them.
- `README.md:74-80` still has “Not built yet (Phase 2+)” listing the 5-minute
  collector, backlog exclusion and cross-feed dedupe, all of which are built.

**Suggested fix:** Reconcile the docs with the code, or mark historical sections
as historical. Acceptance: no doc command fails on this host; no “not built”
claim contradicts a green test.

---

### P2-5 — Tests encode two of the defects and miss several high-risk paths

**Evidence:**

- `tests/test_integration_cycle.py:489` asserts `emails == 0` when the LLM cap is
  hit, encoding P1-3.
- `tests/test_brief_drivers.py:90-101` asserts a rejected fallback bullet is
  published, encoding P0-1.
- `tests/test_mail_templates.py:337-341` asserts an empty label becomes the
  instrument name; there is no no-clear subject test, encoding P1-1.
- There is no end-to-end test for USD/INR in a pack, a missing-key cycle that
  must not alert, the 2-minute/10-minute release cadence, the FRED notice, a
  real `verdict=fail` fallback brief being excluded, or a replay failure.
- `tests/test_db.py:131` tests only `UPDATE`, not `DELETE`.

**Suggested fix:** Turn each P0/P1 reproduction into an assertion, not just a
unit test of the helper. Acceptance: the suite fails on the current defective
behavior and passes after the fixes.

---

### P2-6 — FOMC item matching treats any “statement” as an FOMC statement

**Spec:** SPEC.md:163: “A new FOMC statement in the Fed feed schedules an
analysis for gold and silver 15 minutes later.”

**Evidence:** `src/commodities/jobs/cycle.py:68` defines
`_FOMC_RE = re.compile(r"\bFOMC\b|Federal Open Market Committee|\bstatement\b", re.IGNORECASE)`.
`_fomc_events` (`cycle.py:366-400`) accepts any official Fed item whose title
contains “statement”, creating an event named “FOMC statement” for gold/silver.

**Suggested fix:** Match only FOMC/Federal Open Market Committee, or a
dedicated Fed feed/title pattern; do not use the generic word “statement”.
Acceptance: a synthetic Fed “Statement on …” does not create an FOMC event;
a real “Federal Reserve issues FOMC statement” does.

---

### P2-7 — Documented gap: an event below half the normal threshold disappears

**Spec:** SPEC.md:165: “An event analysis is emailed only if price also crossed
half the normal threshold. Otherwise it goes into the next brief.”

**Evidence:** `src/commodities/jobs/cycle.py:599-601` increments
`below_threshold` and then does nothing else. `src/commodities/jobs/cycle.py:599-620`
creates no trigger, analysis, or brief note. `src/commodities/jobs/brief.py:808-834`
only lists events in `[now, now+24h]`; the just-passed event is not shown.

This is **disclosed** in `README.md:187-189` as “the main remaining event-path
gap”, so it is not a silent violation. It is still a spec omission.

**Suggested fix:** Store a “noted, below threshold” event marker (or a special
brief note) and render it in the next brief, without an alert. Acceptance: a
below-half FOMC/EIA event appears in the next brief’s notes and produces no
alert.

---

### P2-8 — The trigger rule suppresses the first five minutes of every session

**Spec:** SPEC.md:159 forbids triggers on closed/stale/gap conditions; it does
not say to ignore the first five minutes of an open session.

**Evidence:** `src/commodities/prices/triggers.py:362-375` skips any window
whose start is less than `skip_session_open_minutes` (default 5) after the
session open. A genuine 30-minute move from 09:00 to 09:30 cannot trigger.

**Suggested fix:** Set the default to 0 unless there is a documented reason;
if the opening print is noisy, make the skip configurable and record it in the
trigger audit. Acceptance: a seeded 09:00-09:30 move above the floor triggers
when the skip is 0; a test covers the configured skip.

---

### P2-9 — `news` collector’s `finished_utc` ignores the injected clock

**Spec:** SPEC.md:169 and ARCHITECTURE.md:59-63 describe `--now` as pinning
job logic and run-log times for reproducible runs.

**Evidence:** `src/commodities/news/collector.py:705-707` sets
`finished = resolve_now(None)` (the real wall clock), not the `started`/injected
`now`. A replay with a past `--now` reports a finish time after the synthetic
period.

**Suggested fix:** Use `finished = started` or a monotonic duration for replay;
keep the real clock only for live runs. Acceptance: replay with `--now` has
`finished_utc >= started_utc` and within the same instant/duration, not the
host clock.

---

## 3. What is genuinely good (do not rewrite)

- **The price math is careful.** 30-minute windows are formed only inside one
  contract/source and one session; the roll fixture produces zero cross-source
  windows and no 10% false jump; stale ticks, closed markets and gaps are
  suppressed.
- **Schema v2 and time handling are solid.** UTC `Z` storage, IST display,
  `created_at` on every table, WAL/FK, v1→v2 migration, and UPDATE-blocking
  triggers for the four fact tables.
- **News collection is well built.** RFC 9309 robots semantics (wildcards,
  longest match, allow-on-4xx, 5xx disallow), browser UA, per-host 1-second
  limiter, no article scraping, backlog marking, cross-feed dedupe and the
  alive/stale/blocked/dead/unreachable verdict split.
- **LLM plumbing is strong.** Prompts are the spec’s verbatim prompts, strict
  JSON parsing, one content retry, separate verifier model, OpenCode Go/PAYG
  session header, typed errors, key never in `repr`/logs, and deterministic
  offline stub.
- **Email rendering is mostly excellent.** Code-computed MOVE/subject, source
  lines with IST + UTC and publish/seen times, fixed footer, headline-only label
  in live mail, header-injection sanitation, quoted-printable plain text,
  78-character subject cap.
- **Mail policy and transport are robust.** Per-instrument cooldown, daily cap,
  one cap notice, three SMTP attempts with backoff, failed sends recorded and
  surfaced, and a dry-run outbox writer that never opens a socket.
- **Operations are unusually complete.** Verified online backups with 0600 and
  14-file retention, rotating logs with redaction, idempotent `install.sh` that
  refuses the wrong checkout and never uses sudo, systemd units that pass the
  real CLI flags, and a live `doctor` that no longer mis-probes the outbox.
- **The evaluation harness is honest about sample sizes** and the feed bake-off
  is useful. It should not be deleted while the coverage rule is corrected.

---

## 4. Prioritized fix list

1. **P0-1 — Brief fallback.** Exclude `fallback=1` from driver bullets or put
   them under `NOT VERIFIED`; do not use a failed verifier’s bullets as
   “drivers”. Acceptance: reproduction prints no rejected claim; a real fallback
   fixture has `drivers == 0`.
2. **P1-1 — No-clear subject.** Pass/derive `unclear` for
   `no_clear_driver=True`; add a test. Acceptance: `driver: unclear` in alert and
   replay.
3. **P1-2 — LLM outage alert.** Only send a no-clear alert when a real draft was
   rejected. On provider/auth/config failure, skip the alert and add a health
   problem. Acceptance: no-key cycle has zero `emails` for the trigger and the
   failure is in the run log/heartbeat.
4. **P1-3/P1-4 — Spend cap.** Send one health email when the cap is first hit;
   compute heartbeat spend as `SUM(cost_usd + allowance_usd)` and use the
   configured cap. Acceptance: cap-reached cycle sends one health email; a
   `$6.00` allowance row against a `$5.00` cap reports `CAP REACHED`.
5. **P1-5 — USD/INR.** Persist it as a context observation/price and add a
   code-derived currency contribution. Acceptance: the reproduction pack
   contains `usd_inr`; a USD/INR-driven alert says so.
6. **P1-6 — Release windows.** Add 2-minute EIA and 10-minute CFTC invocations,
   and a 15-minute FOMC path, or explicitly change the spec. Acceptance: a
   timer/unit test proves the cadence; docs and config agree.
7. **P1-7 — Replay failure.** Treat `fallback_used`/`ok=False` as a failure,
   exit nonzero, write no `.eml`. Acceptance: missing key exits 1 and writes
   nothing.
8. **P1-8 — Eval coverage.** Use `pass_only` for the verified-driver kill
   criterion. Acceptance: 6/10 fallback-only reports KILL.
9. **P1-9 — Bullet validation.** Reject or strip model-authored numbers and
   timestamps that do not match code/context. Acceptance: the contradictory
   bullet reproduction is rejected before rendering.
10. **P1-10 — FRED notice.** Add the required notice to any email carrying FRED
    data. Acceptance: a FRED-event brief contains the exact string.
11. **P2s** — full request audit, `headline_only` round-trip, DELETE guards,
    docs/commands, tests, FOMC regex, event-below-half note, session-open skip,
    and the news collector’s `finished_utc`.

---

## 5. Documented limitations vs silent violations

**Documented (not counted as P0):**

- Event analyses below half the normal threshold are not carried into the brief
  (`README.md:187-189`); still a spec gap, see P2-7.
- Reader-value feedback is not built (`README.md:192`; SPEC.md:390 lists it as
  an open decision).
- CME and LME stock pollers are disabled because the publishers block automated
  access (`config/config.yaml:419-432`); no bypass is attempted.
- FRED stores dates only, not values (`src/commodities/pollers/fred.py:1-9`);
  the notice omission is not documented in the product output, see P1-10.
- The daily Kite token login is interactive and cannot be completed by a
  headless timer (`docs/OPERATIONS.md:324-371`); the failure is documented.
- Thresholds, lateness estimates, copper coverage and consensus forecasts are
  acknowledged as unvalidated or unavailable (`docs/SPEC.md:378-401`).
- OpenCode Go is the default provider instead of Anthropic; both are supported
  and the swap is documented (`docs/OPERATIONS.md:36-50`).

**Silent/undocumented violations:** P0-1, P1-1, P1-2, P1-3, P1-4, P1-5, P1-6,
P1-7, P1-8, P1-9, P1-10, P2-1, P2-2, P2-3, P2-6, P2-8, P2-9.

---

## 6. Could not verify offline / UNVERIFIED

- Live Kite Connect quotes, historical candles, front-month resolution, token
  expiry, and the real MCX contract symbols.
- Live OpenCode Go/PAYG, Anthropic and OpenAI-compatible calls; actual model
  behaviour, JSON conformance, verifier leniency, token counts and allowance
  fields.
- Live Gmail SMTP/IMAP delivery, spam placement, retries and header handling.
- Live EIA, CFTC, FRED, CME and LME reachability, parsers and schedules from
  the target host.
- Actual RSS feed reachability, robots decisions and Cloudflare behaviour from
  the target host; the audit used fixtures only.
- systemd timer firing, `flock` contention, `/run/user/%U` availability and
  journal output on the deployment host.
- The interactive Kite login callback and 0600 env-file write in a real shell.
- The 14-day dry-run evaluation and its kill criteria on real data.
- Python 3.11 compatibility (the audit host runs Python 3.14.10); PyYAML 6.0.3.
- FRED’s exact current terms; the notice requirement is taken from
  `docs/research/data-sources.md:778`.
- The tree changed during the audit; final commit `4bee6e4` is the reviewed
  state. Later edits could invalidate specific line numbers.

---

## 7. Severity counts

| Severity | Count |
|---|---|
| P0 | 1 |
| P1 | 10 |
| P2 | 9 |

**Verdict: NOT READY.** Fix the P0 and the P1s before the 14-day live run.

---

# Re-audit at `44c0719` — 2026-11-18

**Reviewed tree:** `44c0719` (`Fix audit P0/P1: brief drivers, outage handling, budget,
USD/INR, release polling, replay, eval, bullet validation`), clean working tree,
Python 3.14.10, offline. The original findings above are kept unchanged. Every
P0/P1 reproduction below was re-run from this tree; no source, test, config or
doc file was modified except this section. No credentials were read and no
network request was made.

**Verdict: READY WITH FIXES.** The P0 is fixed and 7 of the 10 P1s are fully
fixed. Three P1s are PARTIAL: P1-6 still has a new per-event duplication
regression from the five-minute timer, P1-9 can still be bypassed with
spelled-out numbers (and now silently suppresses numeric-only verified bullets),
and P1-10 still drops the FRED notice for a below-threshold FRED event. No P0
remains. This is not a rubber stamp: N-1 below is a P1 regression and should be
fixed before the 14-day live run.

## 8.1 Gates re-run

| Command | Result | Evidence |
|---|---|---|
| `python3 -m unittest discover -s tests` | **PASS** | `Ran 824 tests in 32.7s`, `OK`. The claimed count is correct. |
| `./scripts/dev_check.sh` | **PASS** | `dev check passed`, rc=0. |
| clean `git clone` of `44c0719`, then `./scripts/dev_check.sh` | **PASS** | clone rc=0; no reliance on untracked files. |
| `python3 -m commodities init-db --db /tmp/reaudit/init.db` (twice) | **PASS** | `schema v2, journal=wal, foreign_keys=True`; second run idempotent. |
| `python3 -m commodities demo --db … --outbox … --now 2026-11-17T10:30:00+05:30` | **PASS** | 3 headlines, 248 ticks, 1 trigger, 1 analysis; alert + brief + health `.eml`; 51-character alert subject. |
| `doctor` live and `doctor --dry-run` | **PASS** | `result: OK`; 4 warnings / 8–9 notes; no secret values printed. |
| `python3 -m commodities.eval report --db … --days 14` and `commodities eval report` | **PASS** | `Decision: KILL` on the synthetic demo (1/10 verified); both wirings rc=0. |
| `python3 -m commodities.eval bakeoff --db …` | **PASS** | Renders feed table, rc=0. |
| `python3 -m commodities replay 1 … --dry-run` with a working stub | **PASS** | rc=0, one labelled `.eml`. |
| `python3 -m commodities.llm --selftest` | **PASS** | `pass`, `retry`, `fallback` all true, no key/network. |
| `python3 -m commodities.prices --replay fixtures/prices --write …` | **PASS** | 2,000 ticks, 1 trigger. |
| `python3 -m commodities.news --replay fixtures/news --write …` | **PASS** | 5/5 feeds, 19 new, 1 duplicate, 7 backlog. |
| `python3 -m commodities backup …` | **PASS** | 208 KiB, integrity_check=ok, mode `0600`, retention 14. |
| `systemd-analyze verify deploy/systemd/*` | **PASS** | rc=0, no output. |
| `tests/test_integration_migration.py` | **PASS** | 4 tests: v1 file upgrades in place, preserves rows, second migrate is a no-op. No checked-in v1 `.db` fixture exists; the test builds one. |
| `python3 -m commodities.pollers --due --dry-run` at an off-window time | **PASS** | every enabled poller reports `not due`; 0 rows written. |

## 8.2 Original findings — status

| ID | Status | One-line evidence |
|---|---|---|
| **P0-1** | **FIXED** | The audit reproduction prints “No verified driver since the last brief”; the rejected claim is absent. A `verdict='pass', fallback=0` row still contributes its driver. |
| **P1-1** | **FIXED** | `build_alert_subject('Gold', -1.4, 30, '')` and `no_clear_driver=True` both return `driver: unclear`; the genuine-fallback replay test writes `driver: unclear`. |
| **P1-2** | **FIXED** | No-key cycle: 0 `emails`, trigger `failed`, run-log health problem names `provider_error`/`OPENCODE_API_KEY`. Real verifier-rejected-twice still sends a plain unclear alert. |
| **P1-3** | **FIXED** | Cap cycle: exactly 1 `[Health] LLM spend cap reached` email, 0 LLM calls, trigger `blocked_budget`; a second cycle adds no email. The notice bypasses `limits.emails_per_day`, as intended. |
| **P1-4** | **FIXED** | Heartbeat body: `$6.00 of $5.00 CAP REACHED`; `spend_today_usd=6.0`, `spend_cap_usd=5.0`, `budget_over=True`. |
| **P1-5** | **FIXED** | Every commodity pack contains `usd_inr`; a material move adds the code-derived BACKGROUND/CURRENCY line; the four-row move table is unchanged. |
| **P1-6** | **PARTIAL** | 2-min pollers and 5-min event timers exist and `systemd-analyze verify` is clean; FOMC-only matching and the non-FOMC “statement” rejection work. **But** the 5-min event path re-analyzes the same due event on every tick (N-1), and CFTC is attempted every 2 minutes, not the configured 10 (documented deviation). |
| **P1-7** | **FIXED** | Missing key: rc=1, `No .eml was written`. Changed model: prominent `MODEL CHANGED` and rc=1 without `--allow-model-change`. A genuine verifier-rejected fallback still replays, labelled `driver: unclear`. |
| **P1-8** | **FIXED** | Six fallback-only moves out of ten: `covered=6`, `pass_only=0`, criterion `KILL`, report decision `KILL`. |
| **P1-9** | **PARTIAL** | Digits, comma decimals, Unicode digits, scientific notation, clock digits, `%`, `$`, `€`, `£`, `₹` are rejected. **But** “Gold fell nine percent at three in the afternoon” is accepted and reaches `emails.body` (N-2), and a verified pass whose only bullets carry digits becomes a no-clear alert (N-3). |
| **P1-10** | **PARTIAL** | Normal FRED brief/alert contains the exact notice; an FOMC brief does not. **But** a `status='below_threshold'` FRED event loses its kind in the brief note and the notice is omitted (N-4). |
| **P2-1** | **OPEN** | Still no full request/retry audit columns; documented in `docs/FIXES.md`. Not claimed fixed. |
| **P2-2** | **FIXED** | `headline_only=True` round-trips through `to_json`/`from_json`. |
| **P2-3** | **FIXED** | DELETE on `items`, `price_ticks`, `observations` (once seeded) and `analyses` raises `IntegrityError`; migration/cleanup does not DELETE fact rows. |
| **P2-4** | **FIXED** | OPERATIONS uses the Python `sqlite3` snippet; ARCHITECTURE, BRIEFS and README are updated and historical sections are labelled. Minor stale wording: OPERATIONS still says the fact tables reject UPDATEs, not DELETEs. |
| **P2-5** | **FIXED** | 824 tests, up from 795; the tests that encoded P0-1, P1-3 and the empty-label subject were replaced. No tests cover the new residuals N-1/N-2/N-4. |
| **P2-6** | **FIXED** | `_FOMC_RE` no longer matches the generic word “statement”; “Statement on longer-run goals…” creates no event. |
| **P2-7** | **FIXED** | A below-half event is `status='below_threshold'`, appears in the next brief as “below threshold; no alert”, and creates no alert. |
| **P2-8** | **FIXED** | `DEFAULT_SKIP_SESSION_OPEN_MINUTES = 0`; a configured non-zero skip is still honoured. |
| **P2-9** | **FIXED (note)** | Replay `finished_utc` now equals the injected clock. Side effect: a live collector’s `finished_utc` is also `started`, so live duration is no longer recorded in the result object. |

## 8.3 P0/P1 reproductions — expected vs actual

### P0-1 — fallback analysis in the brief

The audit script was run verbatim. Actual summary and section:

```text
SUMMARY
- No verified driver was found since the last brief.

DRIVERS SINCE LAST BRIEF
- No verified driver since the last brief.
```

The rejected fallback claim does not appear. A control run with
`verdict='pass', fallback=False` printed
`Gold: Dollar strength weighed on gold [E1: …]`. A mixed run
(pass gold + fallback silver) printed the verified claim and not the rejected
one; `analyses_seen=1`, `analyses_used=1`, `analyses_rejected=1`.
**Expected:** rejected claim absent, pass driver present. **Actual:** exactly
that. **FIXED.**

### P1-1 — no-clear subject

```text
build_alert_subject('Gold', -1.4, 30, '')                    -> '[Commodities] Gold -1.4% in 30 min | driver: unclear'
build_alert_subject('Gold', -1.4, 30, '', no_clear_driver=True) -> '[Commodities] Gold -1.4% in 30 min | driver: unclear'
build_alert_subject('Gold', -1.4, 30, 'Dollar strength')     -> '[Commodities] Gold -1.4% in 30 min | driver: Dollar strength'
```

The replay test for a genuine verifier-rejected fallback writes a subject with
`driver: unclear` and a body with only “No supported driver was found”.
**FIXED.**

### P1-2 — missing key is an outage

The audit reproduction produced:

```text
report ok False
[('price_monitor','ok'), ('news_collector','skipped'), ('data_pollers','skipped'),
 ('event_triggers','skipped'), ('context_assembler','ok'),
 ('analyst_verifier','failed'), ('mailer','ok')]
emails: []
triggers: [{'id': 1, 'instrument': 'gold', 'status': 'failed', ...}]
run_log health_problems:
  ["LLM analysis failed for trigger 1 (provider_error):
    Analyst call failed: OPENCODE_API_KEY is not set; cannot call opencode_go"]
```

**Expected:** zero alert emails, a failed trigger and a recorded health problem.
**Actual:** exactly that. The genuine two-verifier-rejection test still produces
one alert with `driver: unclear`, no `LIKELY DRIVER`, and no rejected claim.
**FIXED.** The heartbeat only summarises this as “cycle run failed”; the exact
reason is in the cycle run-log detail, which is enough for this acceptance.

### P1-3 — daily LLM cap health email

Seeded `allowance_usd=0.02`, cap `0.01`, one pending trigger, a bomb LLM that
raises if called, and `limits.emails_per_day=1` already consumed by an earlier
email:

```text
cycle1 ok True  llm calls 0  emails 2  trigger blocked_budget
emails: alert/prior alert/sent, health/[Health] LLM spend cap reached/dry_run
cycle2 ok True  llm calls 0  emails 2
heartbeat: suppressed  spend 0.02 of 0.01  budget_over 1
```

The cap notice was sent despite the ordinary email cap, exactly once. A second
cycle created no second notice and made no LLM call. **Expected:** one health
email, zero LLM calls, no duplicate. **Actual:** exactly that. **FIXED.**

### P1-4 — heartbeat spend

The audit script prints:

```text
cycle spend today: 6.0 config cap: 5
heartbeat: 6.0 of 5.0 over? True
body: - LLM spend has reached or exceeded the daily cap: $6.00 of $5.00 CAP REACHED.
```

**Expected:** `$6.00 of $5.00`, `CAP REACHED`, health problem. **Actual:** exactly
that. **FIXED.**

### P1-5 — USD/INR context

The audit script now prints `prices: [..., ('usd_inr', 1.1905)]`. Repeating for
gold, silver, copper and crude showed `usd_inr` in all four packs at 1.0% and
0.1%. A rendered alert contains:

```text
MOVE
- Gold +1.0% (30 min to 10:30 IST). Copper flat, Crude flat, Silver flat.

BACKGROUND DATA
- USD/INR +0.6% over the same window; part of the rupee move may be currency.
```

The brief renders a `CURRENCY` section. The MOVE block still lists only the
three other commodities, never a fifth table row; the materiality threshold is
0.2% and a 0.1% move produces no line. **FIXED.**

### P1-6 — release-window polling

Present and verified:

- `deploy/systemd/commodities-pollers.timer` `OnUnitActiveSec=2min`,
  `commodities-pollers.service` `flock -n -E 0 … pollers --due --live`.
- `deploy/systemd/commodities-event.timer` `OnUnitActiveSec=5min`,
  `commodities-event.service` `flock -n -E 0 … cycle --event-only --live`.
- `systemd-analyze verify deploy/systemd/*` rc=0.
- Off-window `pollers --due --dry-run` marks every source `not due` and writes
  0 rows; `test_not_due_skips_without_http` passes.
- `test_event_only_cycle_is_quiet_without_a_due_event`: no LLM, no email, no
  news collector and no data pollers.
- FOMC item “Federal Reserve issues FOMC statement” creates one event at
  publication +15 minutes for gold/silver; “Statement on longer-run goals…” does
  not.

**But P1-6 is PARTIAL.** The event query does not exclude events already marked
`triggered`, and `_event_trigger_exists` compares only an exact
`(start, end)` window. Because the event timer runs every five minutes and the
price monitor writes a new tick each time, the same event creates a new event
trigger and a new analysis on every tick inside the 20-minute lookback. See N-1
for the reproduction. This is new in the fix and is a real LLM-cost/audit-trail
regression. Separately, the shared two-minute poller runner has no per-source
interval, so CFTC is attempted about every 2 minutes inside its 90-minute window
(~45 attempts), not the configured 10-minute cadence (~9). `docs/FIXES.md`
discloses this as a conscious deviation; `config/config.yaml:435` and
`docs/OPERATIONS.md` still say every 10 minutes.

### P1-7 — replay failure and model change

- `env -u OPENCODE_API_KEY python3 -m commodities replay 1 --config <opencode_go config> --db … --dry-run`:
  `error: replay failed (provider_error): … OPENCODE_API_KEY is not set … No .eml was written.`
  rc=1; outbox file count unchanged.
- Config with `changed-analyst`/`changed-verifier`: `MODEL CHANGED: …` and
  `refusing to replay: … Pass --allow-model-change to override.` rc=1; no new
  `.eml`.
- Genuine verifier-rejected fallback: the integration test replays, writes one
  alert, subject `driver: unclear`, body “No supported driver was found”, no
  `LIKELY DRIVER`.

**FIXED.**

### P1-8 — eval kill criterion

Seeded ten moves, six with `verdict='fail', fallback=True` and none with
`verdict='pass'`:

```text
decision: KILL
covered: 6 pass_only: 0
criterion: KILL | 0/10 verified | ... pass-or-fallback coverage is 6/10
```

**Expected:** fallback-only coverage cannot pass the verified gate. **Actual:**
exactly that. **FIXED.**

### P1-9 — model-authored numbers and timestamps

The exact audit bullet `Gold fell 9.9% at 03:00 IST` is rejected at
`DriverBullet` construction. A matrix of bypass attempts:

| Bullet | Result |
|---|---|
| `Gold fell 9,9 percent` | rejected |
| `Gold fell ９.９%` (fullwidth) | rejected |
| `Gold fell ٩.٩%` (Arabic-Indic) | rejected |
| `Gold fell ३ percent` (Devanagari) | rejected |
| `Gold fell 1e3 basis points` | rejected |
| `The move began at 0300 IST` | rejected |
| `The dollar index at $99 weighed` | rejected |
| `Rupee cost ₹84` | rejected |
| `Gold fell nine percent` | **ACCEPTED** |
| `Gold fell one and a half percent` | **ACCEPTED** |
| `The move began at three in the afternoon` | **ACCEPTED** |
| `Gold fell ⁹ percent` (superscript) | **ACCEPTED** |
| `Gold fell ½ percent` (vulgar fraction) | **ACCEPTED** |
| `Gold fell IX percent` (Roman) | **ACCEPTED** |
| `A stronger dollar weighed on gold as the Fed statement was digested` | accepted (clean) |

A full alert rendered with `DriverBullet("Gold fell nine percent at three in the
afternoon", …)` prints MOVE `-1.4%` and LIKELY DRIVER “Gold fell nine percent
at three in the afternoon”. The audit acceptance says “a contradictory bullet
cannot reach `emails.body`”; it still can, in words. **PARTIAL** (N-2).

The other side of the same fix: a verified `pass` whose verifier bullets all
contain digits has every bullet dropped, and `build_alert_message` falls back to
the no-clear variant:

```text
Subject: [Commodities] Gold +1.0% in 30 min | driver: unclear
Body:    - No supported driver was found in the window.
```

A brief with the same pass row reports `analyses_seen=1, analyses_used=0,
analyses_rejected=0` and says “No verified driver since the last brief.” That is
not a safety leak, but it is a false negative and an operational cost for a real
verifier that writes “Gold fell 1.4% …” (N-3). The deterministic stub’s bullets
are qualitative, so the demo/stub path is not collapsed; the regression appears
with number-bearing real output.

### P1-10 — FRED notice

A normal FRED event in a brief produces the exact unbroken string:

```text
NOTICE
This product uses the FRED® API but is not endorsed or certified by the Federal Reserve Bank of St. Louis.
```

A FOMC-only brief does not. A FRED event in an alert produces the same notice
under `NOTICE`, before the fixed footer; the footer remains intact. The line is
106 characters, intentionally longer than the 78-character body width, like the
fixed footer.

**But P1-10 is PARTIAL.** A FRED event with `status='below_threshold'` is
rendered with note `below threshold; no alert`; `collect_events` discards the
`fred_release` kind (`jobs/brief.py:874-876`) and `_has_fred_material` only sees
name + note (`jobs/brief.py:956-967`), so the notice is omitted:

```text
notice present: False
counts fred_notice: 0
- Consumer Price Index: 18 Nov 2026 07:30 IST [2026-11-18T02:00:00Z] (below
  threshold; no alert)
```

The email still carries a FRED-derived event, so the required attribution is
missing on this path (N-4).

## 8.4 New findings

### N-1 (P1) — the 5-minute event path re-analyzes the same due event every tick

**Files:** `src/commodities/jobs/cycle.py:656-664` (the due-event query does not
filter `events.status`), `cycle.py:700-719` (`_event_trigger_exists` only matches
an exact start/end window), `deploy/systemd/commodities-event.timer:14`.

**Repro:** seed 60 minutes of 5-minute gold ticks ending at `NOW`, insert an
FOMC event at `NOW-6m`, run `cycle --event-only` at `NOW`; insert one new tick at
`NOW+5m`, run `cycle --event-only` again. (Use the `test_integration_cycle`
helpers with the four instruments’ `cooldown_minutes` set to 0 to expose the
email duplicate.)

```text
run1: 1 trigger  (event, window ...05:00), 1 analysis, 1 alert
run2: 2 triggers (event ...05:00 and event ...05:05), 2 analyses, 2 alerts
```

With the shipped 60-minute cooldown, the second *email* is suppressed by mail
policy, but the second event trigger and analysis are still written and the LLM
is still called. Every five-minute tick inside the 20-minute lookback adds one
analysis per instrument (gold and silver for FOMC), i.e. up to ~8 extra LLM
calls per event. This is a regression introduced by the new 5-minute timer, not
present when only the 30-minute cycle called `hook_event_triggers`.

**Expected:** one event trigger/analysis per event (the spec says an analysis 15
minutes after publication), and no repeat when `events.status` is already
`triggered`. **Actual:** a fresh event trigger and analysis per five-minute tick
while the event remains in `[now-20m, now+1m]`.

### N-2 (P2) — spelled-out numbers and unsupported numeric characters bypass the bullet guard

**Files:** `src/commodities/mail/templates.py:78-79` (`_NUMBER_RE = \d`,
`_NUMERIC_SYMBOL_RE` list) and `templates.py:101-115`.

The guard recognises ASCII/Unicode decimal digits (`Nd`) and five currency
symbols. It does not recognise word numbers (“nine”, “one and a half”), Roman
numerals, superscript digits (`⁹`), vulgar fractions (`½`), or currencies such as
`¥`, `₩`, `₽`. A rendered alert with “Gold fell nine percent at three in the
afternoon” was shown above. **Expected:** no model-authored numeric claim in the
body. **Actual:** a contradictory number can still be published in words. This
is lower-likelihood than the original digit reproduction but is the same defect
class.

### N-3 (P2) — a verified pass with numeric-only bullets is reported as “no verified driver”

**Files:** `src/commodities/mail/templates.py:101-115`,
`src/commodities/jobs/cycle.py:1287-1299`,
`src/commodities/jobs/brief.py:774-790`.

`DriverBullet` rejects every bullet containing a digit; `build_alert_message`
sets `no_clear=True` when none survive. The brief’s `collect_drivers` counts the
analysis as seen but not used, and `analyses_rejected` counts only non-pass rows,
so the summary says “No verified driver since the last brief.” There is no
“verified but no renderable bullet” note. The verifier prompt still tells the
model that misstating a number is a reason to fail, not that numbers are
forbidden in bullets, so this state is plausible with a real model.

**Expected:** either the verifier is instructed to emit only qualitative bullets,
or the email/brief says the verified analysis had no renderable bullet instead of
claiming no driver. **Actual:** a silent no-clear alert and a false “No verified
driver” brief line. This is a P2 because no incorrect claim is published, but it
undercuts the product’s core promise.

### N-4 (P2) — below-threshold FRED event loses the required notice

**Files:** `src/commodities/jobs/brief.py:870-883` (note is overwritten with
“below threshold; no alert”), `brief.py:956-967` (`_has_fred_material` checks
only name + note).

Reproduction and output are in P1-10 above. **Expected:** any brief carrying a
FRED-derived event includes the exact FRED notice. **Actual:** the notice is
absent when the only FRED material is a below-threshold event. The same event in
an alert is fine because the context pack keeps the event kind.

## 8.5 Security and hygiene

- **No secrets in the tree.** `git grep` over all tracked files finds only
  placeholders (`.env.example`, `docs/LLM.md`, `docs/OPERATIONS.md`, research
  notes). No key-shaped values in `var/log` or generated `.eml` files. The
  no-key error prints the variable name, never a value.
- **Env-file mode.** `_write_env_token` wrote a test env file at `0600`,
  preserved the other line, left no `.tmp`, and never printed the token. Backup
  files are `0600` (`scripts/backup_db.py:323`; observed `-rw-------`).
- **Header injection.** Subject and MIME tests pass; `clean_text` collapses
  CR/LF and bidi controls. `build_alert_subject` remains one header line.
- **Replay model change.** Refusal and `--allow-model-change` override both
  behave as documented; no `.eml` on refusal.
- **DELETE guards.** `items`, `price_ticks`, `observations` (seeded) and
  `analyses` all abort on DELETE; `migrate()` re-applies the schema triggers
  idempotently. No source path deletes fact rows.
- **Not read:** the real `~/.config/commodities-news/env`, any live credential,
  or any network response.

## 8.6 What remains unverified offline

Live Kite quotes/candles/front-month rollover, live OpenCode Go/PAYG/Anthropic
responses and real verifier bullet style, live SMTP/IMAP, live EIA/CFTC/FRED/CME/
LME availability, actual systemd timer firing and `flock` contention on the
deployment host, real 14-day evaluation data, Python 3.11 compatibility, and
whether a real verifier writes word-number bullets or numeric-only bullets.
Those remain **UNVERIFIED**, not failed.

## 8.7 Counts and verdict

| Class | Original | Fully fixed | Partial | Open | New |
|---|---|---|---|---|---|
| P0 | 1 | 1 | 0 | 0 | 0 |
| P1 | 10 | 7 | 3 (P1-6, P1-9, P1-10) | 0 | 1 (N-1; the concrete P1-6 regression) |
| P2 | 9 | 8 | 0 | 1 (P2-1) | 3 (N-2, N-3, N-4) |

N-1 is the concrete evidence for the P1-6 PARTIAL status, not an additional
item beyond those three; the effective outstanding count is 3 partial P1s
(one containing a P1-severity regression) plus 1 open and 3 new P2s.

**Verdict: READY WITH FIXES.** The P0 is gone, the 824-test suite and
`dev_check` pass in a clean clone, and the main safety contracts (no fallback
driver, no outage alert, cap notice, heartbeat accounting, USD/INR, replay
failure, verified-only eval, FRED notice in the normal path) now hold. The
blocking residual is **N-1**: fix the event dedupe before running the 5-minute
timer against a paid LLM. The P2 residuals (N-2/N-3/N-4) should be scheduled
before the 14-day run; if the release bar is “zero P1 issues”, treat this as
**NOT READY** until N-1 and the P1-9/P1-10 residuals are closed.

**Top remaining risks, in order:**

1. **N-1 event duplication** — repeated LLM calls and duplicate event triggers
   for one event, every five minutes; can accelerate the spend cap and pollute
   the audit trail.
2. **P1-9 word-number bypass** — a contradictory percentage can still reach a
   live email; the exact digit reproduction is fixed, the class is not.
3. **N-3 numeric-only verified bullets** — a verified pass can be silently
   reported as “no verified driver”, weakening the brief’s honesty and the
   reader’s trust.
4. **P1-10 FRED edge** — a below-threshold FRED event carries FRED-derived data
   without the required notice.
5. **P2-1 request auditability** — replay still cannot prove the exact request,
   retry prompt or transport payload that produced an analysis.

---

# Final verification at `05d6fea` — 2026-11-18

**Reviewed tree:** `05d6fea`, clean working tree; Python 3.14.10; offline; no
credentials read. Every reproduction below ran against throwaway DBs/outboxes
and, for the unit checks, a clean clone. No source, test, config or other doc
was modified; this appended section is the only change, and nothing was
committed.

**Verdict: READY WITH FIXES.** N-1, N-3, N-4 and P2-1 are fixed on their stated
reproductions; N-2's audit matrix is fixed, with exotic numeral edges still
open. The new findings below do not produce a wrong or duplicate email, but
N-5 silently disables the EIA event alert path and N-6 means the "never faster
than cadence" claim is not true in the deployed combination. If the release bar
is "zero P1 issues", treat this as **NOT READY** until N-5 is fixed.

## Gates re-run

| Command | Result | Evidence |
|---|---|---|
| `python3 -m unittest discover -s tests -v` | **PASS** | `Ran 837 tests in 34.641s`, `OK`; matches the claimed count, not the stale 836 in `docs/FIXES.md`. |
| `./scripts/dev_check.sh` | **PASS** | `dev check passed`, rc=0. |
| clean `git clone` of `05d6fea`, then `./scripts/dev_check.sh` | **PASS** | clone at `05d6fea`; rc=0; no reliance on untracked files. |
| `init-db` twice on a fresh file | **PASS** | `schema v3, journal=wal`; second run idempotent; partial unique index present. |
| historical `v1` and `v2` schemas upgraded in place | **PASS** | built from `ead1677`/`77754fd` `schema.sql`; both reach v3, rows preserved (1 trigger, 1 analysis), `event_id`/`requests_json` NULL for old rows, unique index created, second migrate is a no-op. |
| `commodities demo …` | **PASS** | 3 headlines, 248 ticks, 1 trigger, 1 analysis; alert + brief + health `.eml`; alert subject carries a real driver label. |
| `doctor --dry-run` and `doctor --live` | **PASS** | rc=0 both; `result: OK` (4 warnings, 9/8 notes); no value printed for any key. |
| `commodities.eval report` and `commodities eval report` | **PASS** | rc=0 both; `Decision: KILL` on the synthetic demo (expected: 1/10 verified). |
| `replay 1 … --dry-run` and `replay 1 --show-requests` | **PASS** | replay rc=0, one `.eml`; `--show-requests` rc=0 and prints the stored per-attempt JSON. |
| `systemd-analyze verify deploy/systemd/*` | **PASS** | rc=0, no output. |
| unit `ExecStart` argv fed to the real CLI parser | **PASS** | EIA `pollers --due --only eia --live`, CFTC `pollers --due --only cftc --live`; both parse. `--only bogus` exits 2 before opening the DB. |

## Residual status

| ID | Status | Evidence |
|---|---|---|
| **N-1** | **FIXED** | Exact re-audit repro: 60 min of 5-min gold ticks, FOMC at `NOW-6m`. run1 delta `1 trigger/1 analysis/1 alert`; run2 (`NOW+5m`) and run3 (`NOW+10m`) deltas `0/0/0`; cumulative stays `1/1/1` and event status is `triggered`. Two distinct events still give `2 triggers/2 analyses/2 emails`, both `triggered`. Schema v3 has `triggers.event_id` and `CREATE UNIQUE INDEX uq_triggers_event_instrument ON triggers (event_id, instrument) WHERE event_id IS NOT NULL`; a direct duplicate insert raises `IntegrityError`. |
| **CFTC/EIA cadence** | **PARTIAL** | Unit periods and argv are correct (EIA 2 min, CFTC 10 min; cron `*/2` and `*/10` scoped with `--only`), but the interval is only descriptive: `Schedule.interval_minutes` is never consulted, and the 30-minute cycle calls `run_due_pollers(...)` with no `only` (`cycle.py:377-384`). During a release window this adds 2–3 CFTC/EIA attempts; with the shipped timer phases (`cycle` at boot+3, CFTC at boot+7) one pair can be 4 minutes apart, so "no source is attempted faster than its configured cadence" is false. Public APIs only; no LLM cost. See N-6. |
| **N-2** | **PARTIAL** | All nine `AUDIT.md:1106-1111` cases reject: "nine percent", "one and a half percent", "three in the afternoon", superscript `⁹`, `½`, Roman `IX`; all eight added currencies (`¥ ₩ ₽ ₺ ₴ ₦ ₱ ฿`) reject; so do `nine per cent`, `nine pct`, `nine percentage points`, `nine point nine percent`, `nine-tenths of a percent`, `one hundred basis points`, `at nine`, `half past nine`, and `at nine in the evening`. `DriverBullet` raises on the word-number case. Clean and benign text is accepted: "A stronger dollar weighed on gold…", "one of the drivers…", "a quarter of the market…". Edge gaps remain: Unicode Roman numerals (`Ⅸ` U+2168, `ⅷ`), lowercase Roman (`ix percent`, `vi percent`), circled digits (`⑨`, `⑳`) and CJK numerals (`九`) are still accepted. See N-7. |
| **N-3** | **FIXED** | A real `verdict=pass, fallback=0` row whose only verifier bullet was `Gold fell 1.4% at 03:00 IST [H1]` produced subject `[Commodities] Gold +1.0% in 30 min | driver: withheld`; body says "A verified analysis was produced…withheld", has no `LIKELY DRIVER`, no "No supported driver", and no `1.4%`. The next brief reports `analyses_seen=1, analyses_used=0, analyses_withheld=1` and renders the withheld line, not "No verified driver since the last brief." |
| **N-4** | **FIXED** | Below-threshold `fred_release` event: brief note is `fred_release; below threshold; no alert`; the exact `FRED_NOTICE` string appears once under a `NOTICE` heading. An FOMC-only below-threshold event contains neither. The notice is not reflowed. |
| **P2-1** | **FIXED** | Fresh v3 rows populate `analyses.requests_json` (demo row 6,794 bytes; cycle row has analyst+verifier records with full system/user prompts, model, transport and SHA-256 hashes). A forced verifier parse failure produced four audit records; the second analyst attempt's `retry_issues` contains the verifier error and its user prompt contains the `ISSUES:` block. `replay <id> --show-requests` printed the stored JSON, rc=0. |

## New findings

### N-5 (P1) — `below_threshold` is terminal and starves delayed event reactions

`hook_event_triggers` selects only `status='scheduled'` and writes
`below_threshold` after the **first** assessable tick
(`src/commodities/jobs/cycle.py:666-745`). An event at the boundary of half the
normal threshold is therefore never re-checked. EIA is the clear case:
`_eia_events` schedules the event at `published_utc`, i.e. the poller's fetch
time, so the first assessment sees almost no post-release move.

**Repro:** flat crude ticks, fresh `weekly_us_crude_stocks` observation with
`published_utc=NOW`. run1 creates the EIA event and assesses it: 30-minute move
~0.1% < 0.75% half-threshold → `below_threshold`, `0/0/0`. Insert a tick at
`NOW+5m` so the 30-minute move is 0.93% (above the 0.75% event half-threshold,
below the 1.5% normal floor, so the price monitor does not fire). run2: still
`0 triggers/0 analyses/0 emails`; event status remains `below_threshold`.
The pre-fix query re-assessed every tick and would have triggered here. The same
per-event status also skips a second FOMC instrument (gold/silver) that crosses
after the first instrument triggered. No wrong or duplicate mail is produced,
but the event-analysis feature is silently off for this class of move.

**Fix direction:** keep re-assessing scheduled events until the 20-minute
lookback expires; set `below_threshold` only at expiry. `event_id` plus the
unique index already prevent duplicate triggers, so re-assessment is safe.

### N-6 (P2) — per-source interval is not enforced in code

`Schedule.is_due` only checks the 90-minute window; calls at 15:31, 15:35,
15:39 and 15:41 ET all return due with `interval_minutes=10`. The dedicated
unit is 10 minutes, but the 30-minute cycle also runs every due source
(`cycle.py:371-384`) without `--only`. A source can therefore be attempted
more often than its configured cadence inside a window. Fix by enforcing the
last-attempt interval in `run_due_pollers` or by scoping the cycle's
`data_pollers` step away from EIA/CFTC.

### N-7 (P3) — numeric-guard edges

`_ROMAN_RE` is ASCII-uppercase only and the digit class does not cover
non-decimal numerals. `qualitative_bullet_problem` accepts `Ⅸ percent`,
`ⅷ percent`, `ix percent`, `vi percent`, `⑨ percent`, `⑳ percent` and
`九 percent`. Low likelihood in model prose, but the same defect class as N-2;
a Unicode numeric check (`str.isnumeric`/`unicodedata`) would close it.

## What still needs live confirmation

UNVERIFIED: real OpenCode Go/PAYG/Anthropic output and verifier bullet style;
live Kite quotes/candles/rollover; live EIA/CFTC/FRED/CME/LME responses and
keys; SMTP/IMAP delivery; actual systemd timer firing and `flock` contention on
the deployment host; the 14-day evaluation; Python 3.11 compatibility. No
incorrect or duplicate alert was observed in any offline reproduction.

## Post-fix verification at 1f645a3 — 2026-11-18

Independent re-run of the three `1f645a3` claims; no source/test/config edits. Repros live in `/tmp/opencode/verify_*.py` (not committed).

| Gate | Result |
|---|---|
| `python3 -m unittest discover -s tests` | **PASS** — 847 tests, `OK` (37.6 s) |
| `./scripts/dev_check.sh` | **PASS** — `dev check passed` |
| `systemd-analyze verify deploy/systemd/*` | **PASS** — rc 0, 20 units, no diagnostics |
| `commodities demo --now 2026-11-17T10:30:00+05:30` | **PASS** — 3 headlines, 248 ticks, 1 trigger, 7/7 steps, 1 analysis; 1 alert + 1 brief + 1 health `.eml` |
| `commodities doctor` (live, no `--dry-run`) | **PASS** — `result: OK` (4 warnings, 8 notes); external probes UNVERIFIED |
| `commodities doctor --dry-run` | **PASS** — `result: OK` (4 warnings, 9 notes) |

**N-5 — FIXED.** 25/25 assertions. EIA event at `NOW-6m`, flat crude ticks: run1 `0/0/0`, no context/LLM call, event `scheduled`, `events_below_threshold=0`. +5 m tick 100.93 → exactly 1 trigger/1 analysis/1 alert, `kind=event`, `event_id` set, 0.93% vs half 0.75, status `triggered`; then +10/+15/+20/+25 add nothing (cumulative 1/1/1). Gold/silver event: gold 0.5% → 1/1/1 and event stays `scheduled`; silver 0.7% at +10 m → exactly 1 more of each; five ticks, no duplicates. Zero crossings: `scheduled` in window, `below_threshold` at close, brief note exactly `fomc; below threshold at window close; no alert`, no mail. No ticks: `scheduled` at +0/+5/+10 m, `below_threshold` at close. An exact-half move triggers (`>= half`).

**Poller interval — FIXED.** 20/20 assertions (only the fetch call patched). EIA t runs, t+1 skipped, t+2 runs; CFTC t runs, t+2 skipped, t+10 runs; a full `run_due_pollers()` (the cycle path) at t+22 skips the CFTC the dedicated `--only cftc` run did at t+20 and makes no fetch; FRED t runs, +30 m skipped, next day runs; a dry run executes but writes no marker and the same-minute real run still executes; a failed attempt consumes the interval (documented behaviour). `schema_meta` `poller_last:<name>` markers are ISO-Z, absent after skips/dry runs, and survive a re-`init_db`.

**N-2 — FIXED for rejection, PARTIAL for acceptance.** 41/41 rejects: `Ⅸ`/`ⅷ`/`ix`/`⑨`/`九 percent`, `Ⅸ％`, `九％`, fullwidth/Arabic-Indic digits, superscripts, `½`, Roman `IX`/`vi`/`xii`/`viii`, `nine per cent`/`pct`/`percentage points`, `nine-tenths of a percent`, 100 bps, clock phrases, the eight currency symbols, inline `1.4%`/prices. Clean prose and `one of the drivers`/`a quarter of the market` are accepted; `DriverBullet` rejects the required numeric cases 6/6. Edge: a clean bullet ending `[H1].` is rejected as containing a digit and the alert degrades to "withheld"; `_CITE_TAIL_RE` (unchanged here) only strips a cite at the very end. `九pct`/`ninepercent` (no separator) pass; not natural prose.

**Residual P3:** the reaction window is half-open. Closing at `now >= scheduled+20m` means a move first visible at exactly +20 m is never assessed, and on an aligned five-minute timer the last assessed tick is +15 m (up to a five-minute gap). A second instrument crossing only at close is missed while the event still closes `triggered`; no wrong or duplicate mail.

**Live/unverified:** real verifier punctuation, live EIA/CFTC/FRED/CME/LME, SMTP/IMAP, actual systemd firing/`flock`, Kite, Python 3.11.

**Verdict: READY WITH FIXES** — all three claims hold in the specified repros; only the P3 edges above remain.
