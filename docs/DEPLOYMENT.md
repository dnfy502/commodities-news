# Deployment and operations

How the commodities-news jobs are scheduled on the run host, how to install and
verify them, and how to recover. The scheduler is systemd user units; cron is a
documented alternative. All times are **IST with UTC in brackets**; IST is
UTC+05:30 all year and has no DST.

The tool runs on one always-on Linux machine as an unprivileged user. Nothing
here uses `sudo`, writes outside the user's home and the checkout, or stores a
secret in a unit file.

## What gets installed

Source of truth: `deploy/systemd/`. `deploy/install.sh` copies these to
`${XDG_CONFIG_HOME:-~/.config}/systemd/user/`.

| Timer | Time | Service command | Lock (under `/run/user/<uid>/`) |
| --- | --- | --- | --- |
| `commodities-cycle.timer` | every 30 min (on boot +3 min) | `python -m commodities cycle` | `commodities-cycle.lock` |
| `commodities-pollers.timer` | every 2 min (on boot +5 min) | `python -m commodities pollers --due --only eia --live` | `commodities-pollers.lock` |
| `commodities-pollers-cftc.timer` | every 10 min (on boot +7 min) | `python -m commodities pollers --due --only cftc --live` | `commodities-pollers-cftc.lock` |
| `commodities-event.timer` | every 5 min (on boot +6 min) | `python -m commodities cycle --event-only --live` | `commodities-event.lock` |
| `commodities-brief-morning.timer` | 08:30 IST [03:00 UTC] | `python -m commodities brief --kind morning --live` | `commodities-brief.lock` |
| `commodities-brief-evening.timer` | 22:00 IST [16:30 UTC] | `python -m commodities brief --kind evening --live` | `commodities-brief.lock` |
| `commodities-heartbeat.timer` | 09:00 IST [03:30 UTC] | `python -m commodities heartbeat --live` | `commodities-heartbeat.lock` |
| `commodities-doctor.timer` | 08:15 IST [02:45 UTC] | `python -m commodities doctor` | `commodities-doctor.lock` |
| `commodities-kite-login.timer` | 08:40 IST [03:10 UTC] | `python3 scripts/auto_zerodha_login.py --env ~/.config/commodities-news/env` | `commodities-kite-login.lock` |
| `commodities-backup.timer` | 03:15 IST [21:45 UTC previous day] | `python -m commodities backup` | `commodities-backup.lock` |

The 30-minute cycle stays the normal path. The **poller timers** are cheap
release-window schedulers: every poller checks its own window, so an off-window
run is a no-op. The timers are split by configured cadence: EIA every 2 minutes
in its Wednesday window and CFTC every 10 minutes in its Friday window. A source
is never attempted more frequently than its own schedule says; the 30-minute
full cycle covers the remaining sources such as the daily FRED calendar. The
**event timer** runs prices plus the three
official `federalreserve.gov` feeds, event triggers, context, analyst and
mailer. It skips the full news collector and structured pollers. With no due
event it makes no LLM call and sends no email. An FOMC item is therefore seen
within ~5 minutes and its +15-minute analysis runs on the next five-minute tick.
Each event is processed once: the event row moves from `scheduled` to
`triggered` (or `below_threshold`), and a unique `(event_id, instrument)` index
backs that up.

Two mode rules explain the flags above:

- `brief` and `heartbeat` **default to dry-run** when you type them, so a stray
  manual command cannot mail anyone. The scheduled units are the place that must
  really send, so they pass `--live`. (`brief` also takes `--kind morning|evening`;
  the old positional `brief morning` form is not accepted.)
- `cycle` is **live by default**; `--dry-run` is the explicit safe mode. The
  cycle unit therefore passes no mode flag at all. `doctor` and `backup` have no
  live/dry switch that a scheduled run needs: `doctor` inspects, and `backup`
  copies and verifies.

`heartbeat` is problems-only by default: it mails when a feed is stale, prices
have stopped or a send failed, and stays quiet on a good day. `--always` would
send a daily "all clear" note; the units do not use it because the 08:30 brief
already proves the pipeline is alive.

**After any CLI change, verify the units before installing:**
`python3 -m unittest tests.test_deploy_units -v` parses every `ExecStart=` and
runs the argv through the real argparse parser, so a renamed or removed flag
fails the test suite instead of failing a unit at 08:30.

Every service is `Type=oneshot`, runs with `WorkingDirectory=<repo>` and
`Environment=PYTHONPATH=<repo>/src`, reads `EnvironmentFile=-%h/.config/commodities-news/env`,
and wraps its command in `/usr/bin/flock -n -E 0 <lock>`. `-E 0` means "lock
already held → skip with exit 0", so a rare overlap does not paint the unit red;
a genuine job failure still exits nonzero and shows in `journalctl`.

Lock scopes: the two briefs share one lock so they never overlap each other;
each other job class has its own lock, so a slow cycle cannot swallow a brief
and a backup cannot wait on a cycle. SQLite runs in WAL mode with a busy
timeout, so concurrent jobs are safe; the locks are about not doing the same
work twice.

Why lock in `/run/user/<uid>`: it exists for the life of the user manager and is
wiped on logout/reboot, so no stale lock files survive. If a host has no
`/run/user/<uid>`, see [Troubleshooting](#troubleshooting).

The 08:15 doctor job catches a stale or missing token before the 08:30 brief;
the 08:40 Kite login then mints the day's token ahead of the 09:00 MCX open.
`doctor` reports secrets as set/missing only and estimates the Kite token's age
from the env file's mtime (warning past ~30h or on a non-0600 mode); it does not
call Kite to validate the token.

## Prerequisites

1. **Linux with systemd and a running user manager.**
   ```bash
   systemctl --user show-environment >/dev/null && echo "user manager OK"
   systemd-analyze --version | head -1        # unit timers need >= 240 for the TZ suffix
   ```
   This host: systemd 259. The `OnCalendar=... Asia/Kolkata` form needs systemd
   with timezone support (see [Timezone handling](#timezone-handling)).

2. **Python 3.11+ and PyYAML importable by the interpreter the units use.**
   The units pin `/usr/bin/python3`, the host interpreter, and do not depend on
   `pip install` of this project:
   ```bash
   /usr/bin/python3 -VV
   /usr/bin/python3 -c 'import yaml; print("PyYAML", yaml.__version__)'
   ```
   This host: Python 3.14.10, PyYAML 6.0.3. If PyYAML is missing for that
   interpreter, either install it for that interpreter or point the units at a
   venv (see [Troubleshooting](#troubleshooting)).

3. **util-linux `flock`** at `/usr/bin/flock` (present on any normal Linux
   install): `command -v flock`.

4. **The checkout and config.** `config/config.yaml` exists and is the file the
   units find through `WorkingDirectory`. It owns recipients, sender, feeds,
   schedules and thresholds. No secrets are in it.

5. **No `sqlite3` CLI is required.** Backups use the Python stdlib `sqlite3`
   backup API; verification uses `PRAGMA integrity_check` through Python.

6. **Linger, if the host should run jobs while nobody is logged in.**
   ```bash
   loginctl show-user "$USER" -p Linger
   loginctl enable-linger "$USER"      # may require an admin/polkit approval
   ```
   Without linger, a user timer runs only while the user has a session. This is
   the most common reason "the timers stopped overnight".

## Environment file (secrets)

Secrets live only in `~/.config/commodities-news/env`, mode `0600`, owned by the
run user. The units reference it with `EnvironmentFile=-`; the file is never in
the repo, never copied by `install.sh`, and never printed.

Create it with **names only** and fill values locally later:

```bash
install -d -m 0700 "$HOME/.config/commodities-news"
umask 077
touch "$HOME/.config/commodities-news/env"
chmod 600 "$HOME/.config/commodities-news/env"
"${EDITOR:-vi}" "$HOME/.config/commodities-news/env"
```

Template (names only, no values):

```dotenv
# Anthropic API: analyst and verifier calls.
ANTHROPIC_API_KEY=
# Optional OpenAI-compatible provider (only if config selects it).
OPENAI_COMPAT_API_KEY=
OPENAI_COMPAT_BASE_URL=
# Gmail sender login (needs 2-step verification and an App Password).
GMAIL_USER=
GMAIL_APP_PASSWORD=
# Structured data pollers.
EIA_API_KEY=
FRED_API_KEY=
# Zerodha Kite Connect: key/secret are static; the access token expires daily.
KITE_API_KEY=
KITE_API_SECRET=
KITE_ACCESS_TOKEN=
# Optional overrides; leave empty to use config/config.yaml and var/commodities.db.
COMMODITIES_CONFIG=
COMMODITIES_DB=
```

Notes:

- Empty values are treated as unset by the application; a missing required key
  shows as `MISSING` in `commodities doctor` (it never prints a value).
- Do not put recipient addresses here; recipients belong in `config/config.yaml`.
- Only set `COMMODITIES_DB` or `COMMODITIES_CONFIG` if the database or config
  really lives elsewhere. With them empty, the defaults are
  `<repo>/var/commodities.db` and `<repo>/config/config.yaml`.
- systemd's `EnvironmentFile=` format is `KEY=value` (no `export` needed, quotes
  are stripped). A value containing `#` should be quoted.
- `chmod 600` and a `0700` directory are mandatory. Do not add the file to git.

## One-time setup

Run from the checkout, as the user that will own the jobs:

```bash
cd /home/dnfy/Desktop/commodities-news

# 1. Sanity-check the interpreter and the config.
/usr/bin/python3 -c 'import yaml; print(yaml.__version__)'

# 2. Create/migrate the database (idempotent).
PYTHONPATH=src /usr/bin/python3 -m commodities init-db

# 3. Diagnose before scheduling anything.
PYTHONPATH=src /usr/bin/python3 -m commodities doctor
```

Create the env file as shown above, fill whatever keys exist **now**, then:

```bash
# 4. Preview the install; this changes nothing.
deploy/install.sh --dry-run

# 5. Install the units and reload the user manager, but do NOT enable timers yet.
deploy/install.sh

# 6. Test the jobs by hand (see "Test a unit without enabling").
# 7. When satisfied, enable and start every timer.
deploy/install.sh --enable
```

`install.sh` refuses to install if a unit's `WorkingDirectory=`/`PYTHONPATH=`
does not match the actual checkout. That is deliberate: a unit pinned to an old
clone would run old code against a different database. If the checkout moved,
edit `deploy/systemd/*.service` so both paths point at the new location, then
rerun. It also refuses units without `flock -n`, and a timer without its
matching service.

Timers are left disabled unless `--enable` is passed, and `--enable` runs
`systemctl --user enable --now` for each timer. To enable only some jobs:

```bash
systemctl --user enable --now commodities-cycle.timer commodities-backup.timer
```

## Timezone handling

The brief/heartbeat/backup/kite/doctor timers use an explicit timezone:

```ini
OnCalendar=*-*-* 08:30:00 Asia/Kolkata
```

Verify the parsed calendar and the next elapse before trusting it:

```bash
systemd-analyze calendar '*-*-* 08:30:00 Asia/Kolkata'
systemd-analyze calendar '*-*-* 22:00:00 Asia/Kolkata'
systemctl --user list-timers 'commodities-*' --all
```

- systemd >= 240 (with timezone support) accepts the suffix. This host runs
  259, so the host timezone does **not** have to be IST for these jobs.
- If a host's systemd rejects the timezone suffix, choose one:
  1. set the host timezone to Asia/Kolkata (`timedatectl set-timezone
     Asia/Kolkata`, needs admin), then delete ` Asia/Kolkata` from each
     `OnCalendar=`; or
  2. keep the host timezone and convert the times to UTC: morning `03:00`,
     evening `16:30`, heartbeat `03:30`, doctor `02:45`, kite `03:10`, backup
     `21:45` (previous UTC day), dropping the suffix.
- The config's `schedule.timezone` is separate: it governs in-process logic and
  email rendering. The units must agree with it for wall-clock jobs. Changing
  `schedule.morning_brief` in config does **not** move the timer; edit the timer
  too.
- IST never observes DST, so these wall-clock times do not shift. US/London
  poller windows are handled inside the app using their own timezones.

## Verifying each timer

Install the units first (without `--enable` if you want a quiet system).

```bash
# All project timers, including inactive ones, with next/last elapse.
systemctl --user list-timers 'commodities-*' --all

# Unit definition as the manager sees it (catches a stale copy).
systemctl --user cat commodities-cycle.timer

# Enable/active state and the last result.
systemctl --user status commodities-cycle.timer commodities-cycle.service

# What the job actually printed.
journalctl --user -u commodities-cycle.service -n 80 --no-pager
journalctl --user -u commodities-brief-morning.service --since today
journalctl --user -u commodities-kite-login.service -n 50 --no-pager
```

Per-job checks:

| Job | What "healthy" looks like |
| --- | --- |
| cycle | `list-timers` shows a next elapse within 30 min; the last service run is `active (exited)` with exit 0 and a new `run_log` row (`commodities doctor` / a DB query). |
| pollers (EIA) | next elapse within 2 min; an off-window run is a clean no-op (0 rows written). |
| pollers (CFTC) | next elapse within 10 min; one attempt per configured 10-minute cadence. |
| event | next elapse within 5 min; a quiet run makes no LLM call and writes no email. |
| morning brief | next elapse today/tomorrow at 08:30 IST [03:00 UTC]; the service exits 0 and a brief mail is sent (the unit passes `--live`; a `.eml` in `var/outbox/` instead means the flag was lost). |
| evening brief | as morning, at 22:00 IST [16:30 UTC], with `--kind evening`. |
| heartbeat | 09:00 IST [03:30 UTC]; exit 0. No `[Health]` mail on a good day (problems-only; `--live`, no `--always`). |
| doctor | 08:15 IST [02:45 UTC]; exit 0. Exit 1 means a hard check failed; the output names it without printing secret values. |
| kite-login | 08:40 IST [03:10 UTC]; the journal says `Kite access token refreshed for ...` and exit 0. A 403 usually means a rotated TOTP key or a wrong password; fix the env file. |
| backup | 03:15 IST [21:45 UTC]; exit 0, a new `var/backups/commodities-*.db`, `integrity_check=ok` in the journal. |

A timer that is enabled but has no next elapse usually means the unit failed to
load: run `systemctl --user daemon-reload`, then `systemctl --user status` the
timer and check `journalctl --user -u <timer>`.

## Test a unit without enabling it

Installing units does not enable or start them. Three ways to test, from least
to most realistic:

1. **Run the command by hand, with the same env.** This is the fastest loop and
   exercises no systemd:

   ```bash
   cd /home/dnfy/Desktop/commodities-news
   # CLI loads ~/.config/commodities-news/env automatically.
   PYTHONPATH=src /usr/bin/python3 -m commodities cycle --dry-run
   PYTHONPATH=src /usr/bin/python3 -m commodities brief --kind morning
   PYTHONPATH=src /usr/bin/python3 -m commodities heartbeat
   PYTHONPATH=src /usr/bin/python3 -m commodities doctor
   ```

   `brief` and `heartbeat` are dry-run unless you pass `--live`, so these lines
   write `.eml` files to `var/outbox/` and send nothing; the units add `--live`.
   `cycle` is the other way round: `--dry-run` is explicit, and the unit relies
   on the default (live). Jobs that support `--dry-run` should be tested that
   way first: they do everything except send or mutate external state.

2. **Run the unit once, without enabling its timer.**

   ```bash
   systemctl --user start commodities-cycle.service
   journalctl --user -u commodities-cycle.service -f
   ```

   This uses the installed unit, its environment file, its working directory and
   its lock. Afterwards `systemctl --user reset-failed commodities-cycle.service`
   if it failed and you want a clean slate.

3. **Mirror the unit in a transient scope (no install at all).**

   ```bash
   systemd-run --user --pipe --wait \
     --property=WorkingDirectory=/home/dnfy/Desktop/commodities-news \
     --property=Environment=PYTHONPATH=/home/dnfy/Desktop/commodities-news/src \
     --property=EnvironmentFile=-"$HOME/.config/commodities-news/env" \
     /usr/bin/python3 -m commodities cycle --dry-run
   ```

Check the timer schedule itself with
`systemd-analyze calendar '<the OnCalendar value>'` and
`systemctl --user list-timers 'commodities-*' --all`; no timer needs to be
enabled for `list-timers --all` to show it.

Only after these pass should you run `deploy/install.sh --enable`.

## Kite login (automatic, daily)

Kite Connect's retail flow has no refresh token: the access token expires at
06:00 IST and must be minted from a fresh password + TOTP login. The 08:40 IST
[03:10 UTC] unit runs `scripts/auto_zerodha_login.py`, which performs the same
steps as the Kite web page:

1. password login and TOTP;
2. `request_token` from the login redirect;
3. exchange for `access_token`;
4. verify `/user/profile` and write **only** `KITE_ACCESS_TOKEN` to
   `~/.config/commodities-news/env` (mode `0600`, atomically).

No browser and no human are needed. Credentials come from the same 0600 env
file: `KITE_USER_ID`, `KITE_PASSWORD`, `KITE_TOTP_KEY`, `KITE_API_KEY`,
`KITE_API_SECRET`. The script never prints the password, TOTP code, or token.

The live `KiteClient` also uses that flow as a bounded safety net: when an
authenticated request gets HTTP 403 with Kite's `TokenException`, and the five
auto-login variables are present, it refreshes once (writing the new token to
the same 0600 env file), updates the process environment, and retries that one
request. The flag is set before the refresh starts, so a failed refresh or a
second 403 can never loop or lock the Zerodha account. 401, 429, 5xx, timeouts,
network failures and other 4xx never trigger a refresh.

Manual run and check:

```bash
cd /home/dnfy/Desktop/commodities-news
python3 scripts/auto_zerodha_login.py --env ~/.config/commodities-news/env
python3 scripts/auto_zerodha_login.py --check
python3 -m commodities.prices --check-kite
```

If Zerodha says `Invalid TOTP`, the authenticator secret was rotated. Update
`KITE_TOTP_KEY` from the current authenticator setup. Do **not** retry the old
key: repeated invalid codes can lock the account.

The interactive `commodities kite-login` remains as a fallback for a machine
where the password/TOTP flow is unavailable. It prints a URL and listens on
`127.0.0.1:8080` for up to five minutes. `--print-url-only` prints the URL and
exits without exchanging; `--port N` moves the listener.

Never put the password or token in a unit file, a script, or git. The token is
written only by the login command, into the 0600 env file.

## Backups

`commodities-backup.timer` runs at 03:15 IST [21:45 UTC previous day] and calls
`commodities backup`, which delegates to `scripts/backup_db.py`:

- stdlib `sqlite3` online backup API, safe while the app is writing,
- writes a temporary file, runs `PRAGMA integrity_check` **on the copy**,
- publishes atomically as `var/backups/commodities-YYYYMMDDTHHMMSSZ.db` (UTC),
- keeps the newest 14 files, deletes older ones,
- exits nonzero on any failure, including a failed prune.

Standalone use (no CLI, no `sqlite3` binary):

```bash
cd /home/dnfy/Desktop/commodities-news
/usr/bin/python3 scripts/backup_db.py
/usr/bin/python3 scripts/backup_db.py --dry-run
/usr/bin/python3 scripts/backup_db.py --db /path/to/other.db --backup-dir /path/to/backups --keep 7
```

`COMMODITIES_DB` is honoured when `--db` is not given; a relative value resolves
against the current directory, matching the CLI. The default database is
`<repo>/var/commodities.db` and the default destination `<repo>/var/backups/`.
Backups are published mode `0600`; the temporary copy is verified before the
atomic rename, so a failed run never leaves a partial file under the final name.

The unit runs `commodities backup` with **no `--db`**: the CLI resolves
`config.paths.db` (or `$COMMODITIES_DB`) itself, so the scheduled backup always
covers the same database the other units write. That is why the unit has no
`--db` and should not grow one. The CLI also accepts `--backup-dir` and `--keep`
(the default is 14), neither of which the unit overrides.

If `commodities backup` is ever broken, `commodities-backup.service` has a
commented fallback that runs `scripts/backup_db.py` directly (same code path, so
no behaviour is lost) or you can run the script from cron using
`deploy/cron.example`. One caveat: the fallback only sees `COMMODITIES_DB` or the
default `var/commodities.db`, whereas the CLI passes `config.paths.db`
explicitly -- on a host with a non-default `paths.db`, fix the CLI instead of
staying on the fallback.

## Rollback

**Stop one noisy or broken job** (keeps it installed):

```bash
systemctl --user disable --now commodities-heartbeat.timer
systemctl --user stop commodities-heartbeat.service   # if a run is in flight
```

**Remove the installation** but keep data, logs, backups and secrets:

```bash
deploy/uninstall.sh --dry-run
deploy/uninstall.sh
```

`uninstall.sh` disables and stops this project's timers, but not an in-flight
oneshot service (that run finishes on its own). It removes only
`commodities-*.service` / `commodities-*.timer` from the user unit directory,
runs `daemon-reload`, and preserves `var/`, the 0600 env file and `config/`.

**Revert a bad unit version.** The repo is the source of truth, so reinstall the
known-good files from git rather than hand-editing `~/.config`:

```bash
cd /home/dnfy/Desktop/commodities-news
git show <good-commit>:deploy/systemd/commodities-cycle.service \
  > deploy/systemd/commodities-cycle.service
deploy/install.sh            # copies, daemon-reload
deploy/install.sh --enable   # if you had them enabled
```

Before changing units on a working host, keep a copy of the installed directory
(`cp -a ~/.config/systemd/user/commodities-* /tmp/units-backup/`); restoring it
is then a plain copy plus `daemon-reload`.

Rolling back code is separate: `git switch` to the last good commit, reinstall
the units from that tree, then run `commodities doctor`. The database schema is
forward-only; if a rollback crosses a schema change, restore a backup instead
(see the drill below).

## Backup restore drill

Do this once on a copy before you need it for real. It assumes no `sqlite3` CLI.

```bash
cd /home/dnfy/Desktop/commodities-news

# 1. Stop the writers: disable timers, then stop any in-flight service.
systemctl --user disable --now \
  commodities-cycle.timer commodities-pollers.timer \
  commodities-pollers-cftc.timer commodities-event.timer \
  commodities-brief-morning.timer \
  commodities-brief-evening.timer commodities-heartbeat.timer \
  commodities-doctor.timer commodities-kite-login.timer commodities-backup.timer
systemctl --user stop commodities-cycle.service 2>/dev/null || true
systemctl --user list-units 'commodities-*'        # confirm nothing is running

# 2. Pick a backup and verify it BEFORE touching the live database.
ls -lt var/backups | head
python3 - <<'PY'
import sqlite3, pathlib
path = sorted(pathlib.Path("var/backups").glob("commodities-*.db"))[-1]
print("checking", path)
connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
print("integrity_check:", connection.execute("PRAGMA integrity_check").fetchone()[0])
print("tables:", connection.execute(
    "SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0])
print("run_log rows:", connection.execute("SELECT count(*) FROM run_log").fetchone()[0])
connection.close()
PY

# 3. Preserve the current (possibly corrupt) file, then restore.
mv var/commodities.db "var/commodities.db.before-restore-$(date -u +%Y%m%dT%H%M%SZ)"
rm -f var/commodities.db-wal var/commodities.db-shm   # stale sidecars must not survive
cp var/backups/commodities-<YYYYMMDDTHHMMSSZ>.db var/commodities.db
chmod 600 var/commodities.db

# 4. Verify the restored database through the app.
PYTHONPATH=src /usr/bin/python3 -m commodities doctor

# 5. Re-enable only when doctor is clean.
deploy/install.sh --enable
```

While restoring, do not leave a stale `-wal` next to a replaced database: it can
replay old transactions over the restored file. Removing `-wal`/`-shm` after
stopping all writers is the safe path; the backups themselves are
`journal_mode=DELETE`, so no sidecars are needed.

## Morning checklist (keys arrive later)

This is the routine while the secret-dependent parts are still being enabled.
It assumes the units are installed but not yet enabled, and that the API keys
arrive later. Run it in order; each step has an explicit pass condition.

| Time IST [UTC] | Check | Pass condition |
| --- | --- | --- |
| any time | `systemctl --user list-timers 'commodities-*' --all` | every installed timer is listed; enabled ones have a next elapse |
| 03:15 / 21:45 prev. day | `ls -lt var/backups \| head -3`, `journalctl --user -u commodities-backup.service -n 30` | a file with today's UTC date, `integrity_check=ok`, exit 0 |
| 08:40 / 03:10 | `journalctl --user -u commodities-kite-login.service -n 30` | either a completed login, or the expected "5-minute window expired" exit that you resolve by hand (the URL is in the journal) |
| 08:15 / 02:45 | `systemctl --user status commodities-doctor.service` | `active (exited)`, exit 0; output shows no `MISSING` for keys you expect to be present |
| 08:30 / 03:00 | inbox + `journalctl --user -u commodities-brief-morning.service` | brief arrived, exit 0 (a dry-run `.eml` in `var/outbox/` instead means the unit lost `--live`) |
| 09:00 / 03:30 | `journalctl --user -u commodities-heartbeat.service` | exit 0; no `[Health]` email |
| 22:00 / 16:30 | inbox + `journalctl --user -u commodities-brief-evening.service` | evening brief arrived, exit 0 |
| all day | `journalctl --user -u commodities-cycle.service -p warning --since today` | no repeated warnings; one `run_log` row per ~30 min |

When the first keys arrive:

```bash
cd /home/dnfy/Desktop/commodities-news
# 1. Add the keys to the 0600 env file (never to a shell history or unit).
# 2. Prove the plumbing with a dry run; nothing is sent.
# CLI loads ~/.config/commodities-news/env automatically.
PYTHONPATH=src /usr/bin/python3 -m commodities doctor
PYTHONPATH=src /usr/bin/python3 -m commodities cycle --dry-run
# 3. One real cycle, watching the journal.
PYTHONPATH=src /usr/bin/python3 -m commodities cycle
# 4. Enable the timers (all of them, or name the ones that are ready).
deploy/install.sh --enable
```

Expected states during the build:

- The CLI now provides every command the units use: `init-db`, `doctor`,
  `cycle`, `brief --kind morning|evening`, `heartbeat`, `backup`, `kite-login`
  and `demo` (`replay` and `eval` are operator-side extras). `tests/test_deploy_units.py`
  checks the unit argv against that parser, so a drift between the two shows up
  before install.
- No keys means `doctor` shows `MISSING` and the cycle/brief jobs fail before
  doing useful work. Timers can stay installed but disabled until the keys
  exist; a red unit every 30 minutes trains people to ignore alerts.
- The 08:40 kite-login unit runs the auto login script. Exit 0 means the token
  was refreshed and verified; a credential error (403) is an env issue, not a
  deployment fault. Do not retry a rejected TOTP repeatedly.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `No module named commodities` in the journal | The unit's `WorkingDirectory`/`PYTHONPATH` does not match the checkout. `install.sh` refuses that at install time; if you edited the copy in `~/.config`, edit `deploy/systemd/*.service` and reinstall. |
| `No module named yaml` | PyYAML is missing for `/usr/bin/python3`. Install it for that interpreter, or create a venv (`python3 -m venv .venv && .venv/bin/pip install -e .`) and point the units' `ExecStart`/`PYTHONPATH` at it, then reinstall. |
| `Unknown command 'brief'` (or `heartbeat`, `kite-login`, `backup`) | The installed copy is older than the CLI (or the CLI regressed). Compare `systemctl --user cat <unit>` with `deploy/systemd/`, reinstall with `deploy/install.sh`, and check [the CLI interface](#cli-interface-the-units-rely-on). |
| `Failed to connect to bus: No medium found` / `$XDG_RUNTIME_DIR not set` | No reachable systemd user manager. Log in normally (or `machinectl shell`/`ssh` with a session) and retry; for timers without a session, enable linger. |
| `/run/user/<uid>/...lock: No such file or directory` | No `/run/user/<uid>` on this host. Use the fallback documented in each unit: `/tmp/commodities-news/<name>.lock` plus `ExecStartPre=/usr/bin/install -d -m 0700 /tmp/commodities-news` so only the run user can write the directory. |
| Timer enabled but never fires | Check `systemctl --user list-timers --all`, `systemctl --user status <timer>`, lingering, and the clock (`timedatectl`). A failed service at the start-limit also blocks further starts until the interval passes. |
| Brief/heartbeat timers fire at the wrong hour | The `OnCalendar` timezone suffix was rejected or removed and the host is not IST. See [Timezone handling](#timezone-handling). |
| Cycle exits 0 without doing work | That is `flock -E 0`: another run held the lock. Check `systemctl --user status commodities-cycle.service` and the journal; if it happens every slot, a previous run is overrunning or stuck. |
| Kite login fails at 08:40 | Check the journal. `403 Invalid username or password` means the password is stale; `Invalid TOTP` means the authenticator key was rotated. Update the env file and retry once; do not hammer a bad TOTP or the account can lock. The auto script is the supported path. |
| `database is locked` | A long job is holding the write lock. Check the cycle's duration and `TimeoutStartSec`; SQLite's busy timeout handles normal contention. Do not delete `-wal`/`-shm` while any writer is alive. |
| Two schedulers running the same job | systemd timers and the cron example must not both be installed. Pick one; flock will skip the duplicate, but logs will mislead. |

## CLI interface the units rely on

The units are pinned to this surface. If you rename a subcommand or a flag, edit
the units (`deploy/systemd/*.service`, `deploy/cron.example`) and this table in
the same change, then run `python3 -m unittest tests.test_deploy_units -v`:

| Command | Used by | Notes |
| --- | --- | --- |
| `init-db [--db PATH]` | setup | idempotent create/migrate |
| `doctor [--dry-run]` | 08:15 job, setup | no `--live`; reports secrets as set/missing, plus the token-age heuristic |
| `cycle [--dry-run] [--now ISO8601]` | every 30 min | **live by default**; `--dry-run` is the explicit safe mode |
| `brief --kind morning\|evening [--dry-run\|--live]` | 08:30 / 22:00 | **dry-run by default**; units pass `--live`; exits nonzero if it could not send |
| `heartbeat [--always] [--dry-run\|--live]` | 09:00 | **dry-run by default**; units pass `--live`; `--always` opt-in only |
| `backup [--backup-dir PATH] [--keep N]` | 03:15 | `--db` optional, defaults to `config.paths.db`; delegates to `scripts/backup_db.py` |
| `kite-login [--print-url-only] [--port N]` | manual fallback | prints URL, listens on 127.0.0.1:PORT for ≤5 min, writes only `KITE_ACCESS_TOKEN` |
| `python3 scripts/auto_zerodha_login.py [--check]` | 08:40 | password+TOTP auto refresh; writes only `KITE_ACCESS_TOKEN`; never prints secrets |
| `replay ANALYSIS_ID` | operator | re-renders a stored analysis to the outbox; never sends |
| `demo`, `eval` | operator | offline demo and read-only evaluation report |

Common flags accepted before or after the subcommand: `--config`, `--db`,
`--dry-run`, `--live`, `--now`, `--log-level` (`--dry-run` and `--live` are
mutually exclusive). The units rely on `COMMODITIES_CONFIG` and `COMMODITIES_DB`
from the env file, defaulting to `config/config.yaml` and `var/commodities.db`.

`brief` and `heartbeat` defaulting to dry-run is a safety property, not an
oversight: a command typed at a shell should not mail anyone. Scheduling is what
opts into sending, and the units say so explicitly with `--live`.

## Security and invariants

- Units run as the invoking user, never root; `install.sh` and `uninstall.sh`
  never call `sudo`.
- Secrets only in `~/.config/commodities-news/env`, mode `0600`, directory
  `0700`. Units reference the file, never the values; `doctor` prints
  set/missing only.
- No secret, token, password or recipient address in unit files, scripts, the
  cron example, or this document.
- `install.sh` refuses a unit pinned to a different checkout, so a stale copy
  cannot quietly run against another database.
- Logs go to the journal (`journalctl --user`), plus the app's own rotating text
  log and `run_log` rows. Cron logs need external rotation (see
  `deploy/cron.example`).
