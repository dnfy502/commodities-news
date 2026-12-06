# Mailer, templates and send policy

Phase 6 of `docs/SPEC.md` ("Mailer and templates"). Everything here is plain
code: no model call and no network unless you explicitly ask for a live SMTP
send. Each message is rendered twice from the same validated input: a complete
plain-text fallback and a fixed phone-first HTML document.

## What is in the package

| Path | Job |
| --- | --- |
| `src/commodities/mail/templates.py` | Input dataclasses, validation, sanitising, plain-text layout, subject builders |
| `src/commodities/mail/html.py` | Inline-CSS phone-first HTML for alert, brief and health |
| `src/commodities/mail/render.py` | `render_alert`, `render_brief`, `render_health` → `EmailMessage` |
| `src/commodities/mail/limits.py` | `EmailPolicy`: cooldown, daily cap, cap notice, fold reason |
| `src/commodities/mail/mailer.py` | `NullMailer`, `SmtpMailer`, `build_mailer`, `MailResult` |
| `src/commodities/mail/__main__.py` | preview and `--send-test` commands |
| `fixtures/mail/{alert,brief,health}.json` | deterministic preview inputs |
| `src/commodities/providers/mail.py` | historical import path; re-exports the phase-6 transports |

Public API:

```python
from commodities.mail import (
    AlertInput, BriefInput, HealthInput, MoveRow, DriverBullet, DataPoint, EventRow,
    SourceRef, render_alert, render_brief, render_health,
    render_alert_html, render_brief_html, render_health_html,
    EmailPolicy, PolicyDecision, build_mailer, NullMailer, SmtpMailer, MailResult,
)
```

Rendering is pure: the same input always produces the same subject and body,
no clock is read and no socket is opened. `EmailMessage.status` is `draft` until
a transport records the outcome.

## Templates

Each render call produces an `EmailMessage` with both:

* `body` — complete UTF-8 plain text, kept at or below 78 columns where
  practical. Every section is separated by one blank line; each driver claim is
  numbered and citation-free, and one `SOURCES` section at the end lists every
  cited item once, never inside a claim.
* `html_body` — a self-contained HTML document with inline CSS, a 640 px fluid
  card, 16 px side padding, a system font stack, 16 px body text, 24 px section
  headings and line-height 1.45. There are no external assets, web fonts,
  scripts, tracking pixels or links. Move strips and multi-column rows use
  tables so Outlook keeps its shape; a `prefers-color-scheme: dark` block
  improves contrast where clients support it, and a client that strips the
  `<style>` block still gets the complete light version.

Every model or user string is passed through `html.escape` before it reaches
the HTML. Citation lines are built from the structured `SourceRef` objects,
never parsed out of the claim. A stray `[H1]` marker inside a claim is stripped
for display, and the sources are collected into one collapsed
`<details><summary>Sources &amp; timestamps</summary>` block above the footer.
The block is not hidden with `display:none`: a client that strips `<details>`
leaves the summary and the compact lines as readable text at the bottom.

The fixed compliance footer is a single constant in `templates.py` and appears
verbatim in both parts:

```text
Automated summary of public sources; not advice. Free sources are minutes to hours behind the market.
```

It is deliberately one line: it is fixed compliance text, not model output, and
most clients reflow it on a phone.

### Alert

HTML order, top to bottom:

1. **Header** — small label `COMMODITIES BRIEFING`, large instrument and signed
   move, then `30 min to 22:05 IST`.
2. **Move strip** — four compact table cells for Gold, Silver, Copper and
   Crude. Down is red, up is green and flat is gray, but the text always carries
   `-`, `+` or `flat`, so colour is never the only signal. A missing instrument
   is an em dash, never a fabricated zero.
3. **WHY IT MOVED** — up to three numbered cards. The claim is a clean sentence
   with no citation markers and no source line of its own. An analyst timing of
   `before` or `after` adds the optional chip `before the move` / `after the
   move`; `unclear` omits the chip rather than guessing.
4. **BACKGROUND** — compact rows for structured data, with any change beside
   the value and the as-of time and source below. A USD/INR note appears here
   when present.
5. **NOT KNOWN** — up to three short muted bullets.
6. **Sources & timestamps** — one collapsed disclosure listing each cited item
   once, for example `H1 Reuters · 21:22 IST (15:52 UTC) · seen 21:31 IST
   (16:01 UTC)`. Sources shared by several claims appear once.
7. **Footer** — the fixed disclaimer, plus the FRED notice when the pack used
   FRED material.

Plain-text fallback shape (same content, no inline citation wall):

```text
Subject: [Commodities] Gold -1.4% in 30 min | driver: Fed statement

MOVE
- Gold -1.4% (30 min to 22:05 IST).
  Silver -2.1%, Copper -0.4%, Crude flat.

LIKELY DRIVER
1. <verified bullet>
2. <verified bullet>

BACKGROUND DATA
- COMEX gold registered stocks: 20.4 million oz, as of 16 Nov 2026 18:30 IST
  [2026-11-16T13:00:00Z], CME.

NOT KNOWN
- <unknowns from the analyst>

SOURCES
H1 Reuters · 21:22 IST (15:52 UTC) · seen 21:31 IST (16:01 UTC)
E1 FOMC statement · 21:00 IST (15:30 UTC)

Automated summary of public sources; not advice. Free sources are minutes to hours behind the market.
```

The move line is `Trigger.return_pct` and the trigger window end. The subject
uses the same two numbers. Neither is read from a bullet. A bullet containing
`Gold fell 9.9% in 5 min` is rejected before rendering; it cannot change `MOVE`
or the subject, and newlines in model text are collapsed so it cannot forge a
section heading.

Sources:

* A headline source must carry `published_utc` and `seen_utc`. Both are shown
  in IST with the UTC instant in brackets.
* An event source carries `time_utc`; a data citation carries an as-of time.
* `headline_only=True` adds the label `headline only` after the source name.
* The renderer strips a trailing verifier marker such as `[H1, E1]` from the
  bullet and rebuilds the compact source line in code.
* Every cited item appears once in the single Sources block (HTML `<details>`,
  plain-text `SOURCES`), even when several claims cite it.

No clear driver: the HTML keeps the same header and move strip, then one clear
line (`No supported driver was found in the window.`) in the driver area and
the headline titles as a plain list. The plain text keeps `MOVE`, the same
line, then `HEADLINES SEEN` with titles only. There is no numbered driver card
and no `LIKELY DRIVER` heading in this variant; the subject ends
`| driver: unclear`.

Withheld: a verified pass whose bullets all carried model-authored numbers
renders one line, `Verified analysis withheld: bullets contained model-authored
numbers.`, then the headline titles. It is neither "no driver" nor a guessed
explanation; the subject ends `| driver: withheld`.

Driver label in the subject: a short caller-supplied label (typically derived
from the verified driver). It is collapsed to one line, a leading `driver:` is
removed, and an over-long label is shortened on a word boundary with `...`.
Newlines, tabs and control characters can never reach a header.

### Brief

Subject: `[Brief] Morning 17 Nov` (or `Evening`), with the date taken from the
IST clock, never the host clock.

HTML order: header `[Brief] Morning 17 Nov`, a period line (`Period 16 Nov 2026
08:30 IST to 17 Nov 2026 08:30 IST`), a four-row move table with signed values
and the IST window, `DRIVERS` cards (compact versions of the alert cards),
`EVENTS NEXT 24H` rows, `SUPPLY & POSITIONING` rows, the collapsed Sources
block, then the footer and FRED notice. The plain-text fallback keeps the
documented headings, aligned move table and one closing `SOURCES` section
below.

```text
MORNING BRIEF
- As of 17 Nov 2026 08:30 IST [2026-11-17T03:00:00Z]

MOVES SINCE LAST BRIEF
  Instrument   Move  Window
  Gold        -0.9%  10h30m
  Silver      +1.2%  10h30m
  Copper      -0.4%  10h30m
  Crude       +1.5%  10h30m

DRIVERS SINCE LAST BRIEF
1. <verified bullet>

EVENTS NEXT 24 HOURS
- FOMC statement: 18 Nov 2026 06:30 IST [2026-11-18T01:00:00Z] (scheduled)

SUPPLY AND POSITIONING
- <structured data line>

SOURCES
H1 Reuters · 06:30 IST (01:00 UTC) · seen 06:40 IST (01:10 UTC)

<footer>
```

The move table is four fixed rows (one per instrument); the plain table uses
aligned spaces, not pipes. Events outside `[now, now + 24h]` are dropped in
code. A quiet day still sends: a summary line says `Nothing unusual since the
last brief.`, and each empty section says so explicitly. A brief is never
silent. `BriefInput.period_start_utc` is optional; when the job supplies it the
HTML period line is exact, otherwise it falls back to `Period ending ...`.

`BriefInput.moves` requires exactly four rows. If the instrument set ever
changes, this is the one validation to revisit.

### Health

Subject: `[Health]`. The HTML header is `HEALTH CHECK`, followed by a status
line (`OK — No problems detected.` or `N problems need attention`). Problem
sections (`STALE FEEDS`, `PRICES STOPPED`, `SEND FAILURES`) come first, then
compact `NOTES` rows for feeds, prices, last send and spend; the footer closes
the message. The plain-text body uses the same order and headings. Health
content is operational text, never model output.

## Send policy (`EmailPolicy`)

`EmailPolicy` reads the existing `emails`, `analyses` and `triggers` tables. It
adds no columns and no migration.

### Cooldown

* Default 60 minutes per instrument; `config.instruments.<name>.cooldown_minutes`
  overrides it when built with `EmailPolicy.from_config`.
* An alert is blocked when `now - last_sent < cooldown`. At exactly 60 minutes
  it is allowed; at 59 minutes it is blocked. The boundary is intentional and
  tested.
* The last alert is found through
  `emails.kind='alert'` → `analyses.trigger_id` → `triggers.instrument`, counting
  both `sent` and `dry_run` rows.
* A blocked move returns `PolicyDecision(code="cooldown", folded=True)` with a
  reason naming the previous send time, the minutes elapsed, the end of the
  cooldown, and: `Later moves fold into the next brief.`
* If an old alert row cannot be attributed to an instrument (no analysis or
  trigger), the policy does **not** guess. It allows the new alert and records
  `could not be attributed ... allowing the new alert conservatively`.
* If the query itself fails (for example an uninitialised database), the same
  allow-with-warning rule applies.

### Daily alert cap

* `config.limits.emails_per_day` (default 12) is an **alert** cap, counted in
  the IST calendar day (`00:00–24:00 Asia/Kolkata`, not UTC). Briefs,
  heartbeats and health notices are outside the cap and are never blocked by
  it.
* Only `sent` and `dry_run` **alert** rows count; brief/health rows, `draft`
  and `failed` do not.
* 11 alerts already sent with a cap of 12 → allowed. 12 → blocked. 13 → blocked.
* When the cap is hit, the first blocked attempt of the day returns
  `cap_notice_due=True`. Build one notice with
  `policy.build_cap_notice(recipients=..., sender=...)`, send it, then
  `policy.record(notice)`. The subject is
  `[Health] Daily email cap reached`; it is the one message allowed over the
  cap. Further checks the same IST day return `cap_notice_due=False`.
* If the cap-notice lookup itself fails, the policy assumes the notice was
  already sent and does not spam a second one.

### Recording

The transport does not write to SQLite. After a send or dry run, call
`policy.record(message)` (or `db.insert_email`) so the next cycle sees it.
`insert_email` stores `sent_utc` and `status` from the message.

## Transports

### NullMailer (dry run)

* Never opens a socket, never imports a network client for a send.
* Writes exactly one `.eml` per send under `paths.outbox_dir` (or `--outbox`).
* Filename: `<UTC stamp>-<kind>-<subject slug>-<subject hash>.eml`. It is
  deterministic for a given clock and subject; a second send to the same
  directory gets a numeric suffix rather than overwriting the first.
* Valid MIME: `From`, `To`, `Subject`, `Date`, `Message-ID`,
  `X-Commodities-Kind`, `X-Commodities-Dry-Run`, and `multipart/alternative`
  with `text/plain; charset="utf-8"` first and `text/html; charset="utf-8"`
  second when the message has an HTML body. A message without `html_body`
  stays single-part `text/plain`.

`build_mailer(config, dry_run=True)` always returns `NullMailer`, even when
`mail.provider: smtp`. `mail.provider: null` also returns `NullMailer`.

### SmtpMailer (live)

* `smtplib.SMTP(host, port, timeout=30)`, `EHLO`, `STARTTLS` when configured,
  `EHLO` again, `LOGIN`, `send_message`.
* Three attempts with 1 s then 2 s backoff (injectable for tests). A failed
  `QUIT` after a successful `send_message` does not turn the send into a
  failure.
* Returns `MailResult(status="sent"|"failed", attempts=..., message_id=...,
  error=...)`; it does not raise for an SMTP failure. Header/address mistakes
  raise `MailerError` before any connection is made.
* The password is never logged or returned: `__repr__` omits it, the error is
  scrubbed both for the literal configured password and for
  `password=...`/`passwd: ...` shapes.
* Every header is scrubbed of CR/LF before MIME construction; recipient
  addresses must be bare `local@domain` (no display names, no commas).

Credentials come only from the environment variables **named** in config:

```yaml
mail:
  provider: smtp            # null for dry-run-only installs
  smtp:
    host: smtp.gmail.com
    port: 587
    starttls: true
    user_env: GMAIL_USER
    password_env: GMAIL_APP_PASSWORD
```

### Gmail setup

1. Use the sending account (`recipients.sender`). Enable 2-Step Verification.
   `GMAIL_USER` must be that same address: it is the SMTP login only and never
   overrides the configured From address. Keep `recipients.sender` and
   `GMAIL_USER` identical or Gmail will rewrite `From` and the audit trail
   will disagree with the delivered message.
2. Google Account → Security → App passwords → create one for "Mail".
3. Put the account address in `GMAIL_USER` and the 16-character app password in
   `GMAIL_APP_PASSWORD`. **Use the app password, never the normal account
   password.** Google rejects the account password for SMTP.
4. Do not commit `.env`; `.gitignore` already excludes it. `config.yaml` stores
   only the variable names.
5. If the app password is revoked, SMTP login fails three times and the next
   heartbeat should report the failure. Generate a new app password; no code
   change is needed.

`SmtpMailer.from_config` refuses to construct if either variable is missing and
names the missing variable, never a value.

## Preview commands

Run from the repository root:

```bash
python3 -m commodities.mail --preview alert --fixture
python3 -m commodities.mail --preview brief --fixture
python3 -m commodities.mail --preview health --fixture
```

Each command renders `fixtures/mail/<kind>.json`, writes one `.eml` and one
standalone `.html` under `var/preview/` (or next to `--outbox` when that is
given), and prints the plain-text body. `--preview` requires `--fixture`; it
never sends and never opens a socket, even with `mail.provider: smtp`. Open the
`.html` file in a browser to inspect the phone layout.

Useful flags:

```bash
# write the .eml and .html somewhere else
python3 -m commodities.mail --preview alert --fixture --outbox /tmp/outbox

# choose the standalone HTML path explicitly
python3 -m commodities.mail --preview alert --fixture --html-out var/preview/alert.html

# pin the MIME Date and file stamp (fixtures already pin their content)
python3 -m commodities.mail --preview alert --fixture --now 2026-11-17T16:05:00Z

# use a non-default config
python3 -m commodities.mail --preview brief --fixture --config /path/config.yaml
```

## Test send

```bash
python3 -m commodities.mail --send-test --to you@example.com
```

This prints the plan (host, port, STARTTLS, sender, recipients, and whether each
credential variable is set — never the values), then refuses with exit code 2
unless `--confirm` is present and both SMTP variables are set.

```bash
python3 -m commodities.mail --send-test --to you@example.com --confirm
```

`--send-test` constructs an `SmtpMailer` directly even if `mail.provider: null`,
because its job is to prove that STARTTLS and authentication work. It sends one
short `[Mail] SMTP test` health message. The tests never exercise this live
path; they only cover the refusal paths.

## Deliverability notes

* A brand-new Gmail sender writing to Yahoo can land in spam. Mark the first
  messages "not spam", add the sender to contacts, and check the spam folder
  during the 14-day dry run.
* Keep volume low (the default cap is 12/day). Sudden volume from a new account
  is a spam signal.
* One recipient list, a stable `Message-ID` and a valid `Date` help.
* Plain text remains the complete fallback and the audit record. The HTML is
  generated in-house with inline CSS, no tracking pixels, no link shorteners
  and no external assets; Gmail signs both parts with the account's DKIM. If
  the sender is later moved to another domain, add SPF and DKIM before sending.
* Some clients strip `<style>` blocks, so the light version is fully inline and
  the dark-mode media query is a progressive enhancement only. Outlook
  desktop ignores `border-radius`; the table structure and text colours remain.
* The footer says the sources are late; that is a trust feature, not filler.
* Check the recipient addresses in `config.yaml` before the first live send.
  Mail sent to the wrong address cannot be recalled.

## Config needs

No config or schema change is required for this phase. The implementation reads:

| Config | Used for |
| --- | --- |
| `recipients.sender` / `recipients.to` | From and To |
| `paths.outbox_dir` | NullMailer output |
| `mail.provider` | `null` or `smtp` |
| `mail.smtp.host/port/starttls` | SMTP connection |
| `mail.smtp.user_env/password_env` | environment variable **names** |
| `limits.emails_per_day` | daily cap |
| `instruments.<name>.cooldown_minutes` | per-instrument alert cooldown |
| `instruments.<name>.display_name` | alert subject/name fallback; move rows carry their own display name |

Optional, not applied here (would be a config change owned by the config
maintainer): a configurable SMTP timeout, attempts or backoff, and a
per-instrument override of the daily cap. The defaults (30 s, 3 attempts, 1 s +
2 s) are constants in `mailer.py`.

## Tests

```bash
cd /home/dnfy/Desktop/commodities-news
python3 -m unittest discover -s tests -v
```

The mail tests are `tests/test_mail_templates.py`, `tests/test_mail_html.py`,
`tests/test_mail_limits.py`, `tests/test_mail_mailer.py` and
`tests/test_mail_cli.py`. They cover:

* golden plain-text bodies, phone width, fixed footer, one closing `SOURCES` section;
* HTML required sections, four-cell move strip, signed moves and classes;
* HTML escaping/injection, structured refs, marker stripping, timing chips;
* clean driver cards and exactly one collapsed Sources block, with shared
  sources listed once;
* plain-text driver claims without under-claim source lines;
* no-clear and withheld variants without a fabricated driver;
* multipart MIME with both `text/plain` and `text/html` parts;
* a null-html message staying single-part;
* preview `.eml` + standalone `.html` output;
* schema v3 → v4 `emails.html_body` migration and idempotency;
* cooldown at 59/60 minutes, per-instrument overrides, folded reason;
* daily cap at 11/12/13, IST-day boundaries, cap notice once per day;
* unattributed/invalid queries allowing conservatively with a warning;
* NullMailer one-file-per-send, deterministic name, valid MIME, UTF-8;
* SMTP failure on all three attempts, success on the second, no secret in
  results, logs or `repr`;
* preview commands and send-test refusals.

No test opens a network socket; SMTP is a fake factory and previews use
`NullMailer`.

## Integration notes

A future cycle hook should:

```python
policy = EmailPolicy.from_config(config, conn, now_utc=now)
decision = policy.check("alert", trigger.instrument, now_utc=now)
if not decision.allowed:
    if decision.cap_notice_due:
        notice = policy.build_cap_notice(
            recipients=config.recipients.to, sender=config.recipients.sender, now_utc=now
        )
        result = mailer.send(notice)
        policy.record(notice, now_utc=now)
    # decision.reason says whether this folds into the next brief
    return
message = render_alert(payload)
result = build_mailer(config, dry_run=dry_run).send(message)
policy.record(message, now_utc=now)
```

`commodities.providers.__init__.build_mailer` predates this phase and still
raises for `mail.provider: smtp`; it is outside this change's file ownership.
Use `commodities.mail.build_mailer` (or `commodities.providers.mail.build_mailer`)
until that delegation is updated.
