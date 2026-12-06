"""Daily heartbeat (build-order step 8).

The heartbeat is the safety net for a quiet pipeline: no email is not the same
as no news.  It inspects the store, renders one operational health message and
sends it **only when a problem is present** unless the caller passes
``always=True``.

What counts as a problem
------------------------
* an enabled feed with no item for ``limits.feed_stale_alert_hours`` (24 h);
* prices that stopped during an open session (older than
  ``limits.stale_tick_minutes``, 15 min);
* a send failure in the last 24 hours;
* a failed or crashed job in ``run_log`` in the last 24 hours;
* LLM spend today above the daily cap.

Feed verdicts of ``dead``/``blocked``/``unreachable`` are reported in NOTES but
do not by themselves trigger a send; the spec's feed trigger is 24 hours of no
new items, which catches the practical consequence.  A blocked feed with fresh
items is a source-policy fact, not a pipeline outage.

``always=True`` sends the same compact health note on a quiet day.  The 09:00
systemd timer can use either mode: without ``always`` it is an alert-only
safety net; with ``always`` it is a daily "still alive" note.  Read the mode in
the run-log detail of the previous heartbeat before changing it.

Exit status
-----------
The job returns a :class:`HeartbeatResult`.  ``suppressed`` (nothing wrong, or
the daily email cap) is a successful run and must exit 0; only ``failed`` is a
non-zero exit.  Whether mail left the machine is independent of job success.

Secret hygiene
--------------
The body is built from feed names, instrument names, configured recipients and
short failure reasons.  No environment variable is read and failure text is
redacted for ``password=``/``token=``/``api_key=`` shapes before rendering.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal, Sequence

from ..config import AppConfig
from ..mail import EmailPolicy, HealthInput, Mailer, build_mailer, render_health
from ..news.health import StaleFeed, feeds_stale_since
from ..prices.sessions import is_market_open
from ..runlog import run_log
from ..timeutil import format_ist, parse_utc, resolve_now, to_utc_iso
from .spend import daily_llm_spend

#: A re-run within this many minutes does not send a second standard heartbeat.
HEARTBEAT_DEDUPE_MINUTES = 10

#: Window for send failures and run-log errors.
HEARTBEAT_LOOKBACK_HOURS = 24

#: An unfinished run younger than this is probably still in progress, not
#: crashed.  Avoid reporting the heartbeat's own run_log row.
UNFINISHED_RUN_GRACE_MINUTES = 60

#: Maximum rendered lines per problem class; the counts still report the full
#: number so a flood is visible without making the email unreadable.
MAX_PROBLEM_LINES = 10

_HEALTH_SUBJECT = "[Health]"

_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|token|password|passwd|pwd|secret)\b\s*[=:]\s*([^\s,;)\]]+)"
)
_WHITESPACE_RE = re.compile(r"\s+")

HeartbeatStatus = Literal["sent", "dry_run", "suppressed", "failed"]


@dataclass(frozen=True, slots=True)
class HeartbeatResult:
    """Outcome of one heartbeat run.

    ``checks`` holds the collected machine-readable state (per-feed status and
    age, per-instrument price age, spend and last send).  It is not rendered
    wholesale, so a 36-feed install still produces a short email.
    """

    status: HeartbeatStatus
    problems: tuple[str, ...]
    notes: tuple[str, ...]
    subject: str
    recipients: tuple[str, ...]
    email_id: int | None
    reason: str
    counts: dict[str, int] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    checks: dict[str, Any] = field(default_factory=dict)
    last_send_utc: datetime | None = None
    spend_today_usd: float = 0.0
    spend_cap_usd: float = 0.0


@dataclass(frozen=True, slots=True)
class _Spend:
    spent_usd: float
    cap_usd: float
    over: bool
    line: str
    warnings: tuple[str, ...]
    cost_column_present: bool
    allowance_column_present: bool


def _redact(value: Any, *, limit: int = 300) -> str:
    """Collapse a failure string to one safe, credential-free line."""

    text = str(value if value is not None else "")
    text = _SECRET_RE.sub(lambda match: f"{match.group(1)}=***", text)
    text = text.replace("\r", " ").replace("\n", " ")
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text[:limit]


def _parse_optional(value: Any, *, field: str) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return parse_utc(text, field=field)
    except ValueError:
        return None


def _detail_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _age_hours(now: datetime, value: datetime | None) -> float | None:
    if value is None:
        return None
    return max(0.0, (now - value).total_seconds() / 3600.0)


def _minutes(value: timedelta) -> int:
    return max(0, int(value.total_seconds() // 60))


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------


def _feed_checks(
    conn: sqlite3.Connection, now: datetime
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT f.id, f.name, f.last_status, f.last_checked_utc, f.newest_item_utc,
               (SELECT MAX(i.pub_utc) FROM items i WHERE i.feed_id = f.id) AS max_pub,
               (SELECT MAX(i.first_seen_utc) FROM items i WHERE i.feed_id = f.id) AS max_seen
        FROM feeds f
        WHERE f.enabled = 1
        ORDER BY f.name ASC
        """
    ).fetchall()
    checks: list[dict[str, Any]] = []
    for row in rows:
        candidates = [
            _parse_optional(row["newest_item_utc"], field="feeds.newest_item_utc"),
            _parse_optional(row["max_pub"], field="items.pub_utc"),
            _parse_optional(row["max_seen"], field="items.first_seen_utc"),
        ]
        newest = max((value for value in candidates if value is not None), default=None)
        checks.append(
            {
                "name": str(row["name"]),
                "last_status": row["last_status"],
                "last_checked_utc": row["last_checked_utc"],
                "newest_item_utc": newest.isoformat().replace("+00:00", "Z") if newest else None,
                "age_hours": round(_age_hours(now, newest), 1) if newest else None,
            }
        )
    return checks


def _stale_feed_lines(stale: Sequence[StaleFeed]) -> list[str]:
    lines: list[str] = []
    for feed in stale:
        parts = [f"{feed.name}: {feed.reason}"]
        if feed.last_status:
            parts.append(f"last status {feed.last_status}")
        if feed.last_checked_utc is not None:
            parts.append(
                f"last checked {format_ist(feed.last_checked_utc, with_date=True, with_utc=True)}"
            )
        lines.append("; ".join(parts))
    if len(stale) > MAX_PROBLEM_LINES:
        lines.append(f"...and {len(stale) - MAX_PROBLEM_LINES} more stale feed(s).")
    return lines[: MAX_PROBLEM_LINES + 1]


def _feed_summary_lines(
    conn: sqlite3.Connection,
    now: datetime,
    stale: Sequence[StaleFeed],
    *,
    limit: int = MAX_PROBLEM_LINES,
) -> tuple[list[str], list[dict[str, Any]]]:
    checks = _feed_checks(conn, now)
    enabled = len(checks)
    stale_names = {feed.name for feed in stale}
    alive = [
        check
        for check in checks
        if check["last_status"] == "alive" and check["name"] not in stale_names
    ]
    lines = [
        f"Feeds: {enabled} enabled, {len(alive)} alive, {len(stale_names)} stale."
    ]
    if alive:
        oldest = max(
            (check for check in alive if check["age_hours"] is not None),
            key=lambda check: check["age_hours"],
            default=None,
        )
        if oldest is not None:
            lines.append(
                f"Oldest alive feed: {oldest['name']} ({oldest['age_hours']:.1f}h since "
                "its newest item)."
            )
    informational = [
        check
        for check in checks
        if check["name"] not in stale_names and check["last_status"] != "alive"
    ]
    for check in informational[:limit]:
        status = check["last_status"] or "not polled yet"
        age = (
            f"{check['age_hours']:.1f}h old"
            if check["age_hours"] is not None
            else "no dated item"
        )
        lines.append(f"{check['name']}: {status}, newest item {age}.")
    if len(informational) > limit:
        lines.append(f"...and {len(informational) - limit} more feed status line(s).")
    return lines, checks


def _price_checks(
    config: AppConfig, conn: sqlite3.Connection, now: datetime
) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    stale_after = int(config.limits.stale_tick_minutes)
    problems: list[str] = []
    notes: list[str] = []
    checks: list[dict[str, Any]] = []
    fresh = 0
    stopped = 0
    closed = 0

    for name, cfg in config.instruments.items():
        if not getattr(cfg, "enabled", True):
            continue
        display = cfg.display_name
        row = conn.execute(
            """
            SELECT ts_utc, price, source
            FROM price_ticks
            WHERE instrument = ?
            ORDER BY ts_utc DESC, id DESC
            LIMIT 1
            """,
            (name,),
        ).fetchone()
        open_now = is_market_open(now, cfg)
        latest = (
            parse_utc(row["ts_utc"], field="price_ticks.ts_utc") if row is not None else None
        )
        elapsed = now - latest if latest is not None else None
        age = _minutes(elapsed) if elapsed is not None else None
        checks.append(
            {
                "instrument": name,
                "market_open": open_now,
                "last_tick_utc": latest.isoformat().replace("+00:00", "Z") if latest else None,
                "age_minutes": age,
                "source": row["source"] if row is not None else None,
            }
        )

        if open_now:
            if latest is None:
                stopped += 1
                problems.append(
                    f"{display}: no price ticks yet (market open; stale limit "
                    f"{stale_after} min)."
                )
            elif elapsed is not None and elapsed > timedelta(minutes=stale_after):
                stopped += 1
                problems.append(
                    f"{display}: last tick {format_ist(latest, with_date=True, with_utc=True)}, "
                    f"{age} min old (stale limit {stale_after} min)."
                )
            else:
                fresh += 1
                notes.append(f"{display}: fresh, last tick {age} min ago.")
        else:
            closed += 1
            if latest is None:
                notes.append(f"{display}: market closed; no ticks stored yet.")
            else:
                notes.append(
                    f"{display}: market closed; last tick "
                    f"{format_ist(latest, with_date=True, with_utc=True)}, {age} min ago."
                )

    if closed and not problems:
        notes.insert(
            0,
            f"Prices: {closed} instrument(s) closed at the check time; no "
            "open-session obligation for those.",
        )
    elif fresh or stopped:
        notes.insert(0, f"Prices: {fresh} fresh, {stopped} stopped (limit {stale_after} min).")
    return problems, notes, checks


def _failed_email_lines(
    conn: sqlite3.Connection, now: datetime
) -> tuple[list[str], int]:
    cutoff = now - timedelta(hours=HEARTBEAT_LOOKBACK_HOURS)
    rows = conn.execute(
        """
        SELECT id, kind, subject, COALESCE(sent_utc, created_at) AS at, error
        FROM emails
        WHERE status = 'failed' AND COALESCE(sent_utc, created_at) >= ?
        ORDER BY at DESC, id DESC
        """,
        (to_utc_iso(cutoff),),
    ).fetchall()
    lines: list[str] = []
    for row in rows[:MAX_PROBLEM_LINES]:
        at = _parse_optional(row["at"], field="emails.sent_utc")
        when = format_ist(at, with_date=True, with_utc=True) if at else "unknown time"
        subject = _redact(row["subject"], limit=80)
        error = _redact(row["error"] or "no error text", limit=200)
        lines.append(f"{row['kind']} '{subject}' failed at {when}: {error}.")
    if len(rows) > MAX_PROBLEM_LINES:
        lines.append(f"...and {len(rows) - MAX_PROBLEM_LINES} more failed email(s).")
    return lines, len(rows)


def _run_error_lines(
    conn: sqlite3.Connection, now: datetime, *, current_run_id: int | None
) -> tuple[list[str], int]:
    cutoff = now - timedelta(hours=HEARTBEAT_LOOKBACK_HOURS)
    grace = now - timedelta(minutes=UNFINISHED_RUN_GRACE_MINUTES)
    rows = conn.execute(
        """
        SELECT id, component, started_utc, finished_utc, detail
        FROM run_log
        WHERE ok = 0 AND started_utc >= ? AND started_utc <= ?
        ORDER BY started_utc DESC, id DESC
        """,
        (to_utc_iso(cutoff), to_utc_iso(now)),
    ).fetchall()

    lines: list[str] = []
    count = 0
    for row in rows:
        if current_run_id is not None and int(row["id"]) == current_run_id:
            continue
        started = _parse_optional(row["started_utc"], field="run_log.started_utc")
        if row["finished_utc"] is None:
            if started is None or started > grace:
                continue
            reason = "unfinished run (crashed or still running)"
        else:
            detail = _detail_dict(row["detail"])
            reason_value: Any = detail.get("failure_reason")
            if not reason_value and detail.get("error"):
                if isinstance(detail["error"], dict):
                    reason_value = detail["error"].get("message")
                else:
                    reason_value = detail["error"]
            reason = str(reason_value or "run failed")
        reason = _redact(reason, limit=200)
        stamp = (
            format_ist(started, with_date=True, with_utc=True) if started else "unknown time"
        )
        count += 1
        if len(lines) < MAX_PROBLEM_LINES:
            lines.append(f"{row['component']} run failed at {stamp}: {reason}.")
    if count > len(lines):
        lines.append(f"...and {count - len(lines)} more failed run(s).")
    return lines, count


def _llm_spend(config: AppConfig, conn: sqlite3.Connection, now: datetime) -> _Spend:
    warnings: list[str] = []
    cap = float(config.limits.llm_spend_cap_usd_per_day)
    try:
        columns = {
            str(row["name"]).casefold()
            for row in conn.execute("PRAGMA table_info(analyses)").fetchall()
        }
    except sqlite3.Error as exc:
        return _Spend(
            0.0,
            cap,
            False,
            f"LLM spend today: $0.00 of ${cap:.2f} (analyses table unavailable: "
            f"{_redact(exc, limit=120)}).",
            (f"could not inspect analyses columns ({exc}); LLM spend reported as 0",),
            False,
            False,
        )

    spent = 0.0
    if "cost_usd" not in columns:
        warnings.append(
            "analyses.cost_usd is missing from this schema; LLM spend is reported as 0"
        )
    if "allowance_usd" not in columns:
        warnings.append(
            "analyses.allowance_usd is missing from this schema; LLM spend is "
            "reported without Go allowance"
        )
    try:
        spent = daily_llm_spend(conn, now)
    except sqlite3.Error as exc:
        warnings.append(
            f"could not sum analyses cost+allowance and memory-updater traces "
            f"({exc}); reported as 0"
        )
        spent = 0.0

    # The cap is always the configured limit.  A Go allowance row is spend to
    # be added, not a replacement cap.
    over = (spent >= cap) if cap > 0 else (spent > 0)
    qualifier = " CAP REACHED" if over else ""
    line = f"LLM spend today: ${spent:.2f} of ${cap:.2f}{qualifier}."
    if warnings:
        line += " Cost tracking is incomplete; see notes."
    return _Spend(
        spent,
        cap,
        over,
        line,
        tuple(warnings),
        "cost_usd" in columns,
        "allowance_usd" in columns,
    )


def _last_send(
    conn: sqlite3.Connection
) -> tuple[datetime | None, str]:
    row = conn.execute(
        """
        SELECT kind, subject, status, COALESCE(sent_utc, created_at) AS at
        FROM emails
        WHERE status IN ('sent', 'dry_run')
        ORDER BY at DESC, id DESC
        LIMIT 1
        """
    ).fetchone()
    if row is None:
        return None, "Last email: none yet."
    at = _parse_optional(row["at"], field="emails.sent_utc")
    if at is None:
        return None, "Last email: an unreadable timestamp exists in the email log."
    return at, (
        f"Last email: {row['kind']} '{_redact(row['subject'], limit=80)}' at "
        f"{format_ist(at, with_date=True, with_utc=True)} ({row['status']})."
    )


def _recent_health_email(conn: sqlite3.Connection, now: datetime) -> sqlite3.Row | None:
    cutoff = now - timedelta(minutes=HEARTBEAT_DEDUPE_MINUTES)
    return conn.execute(
        """
        SELECT id, COALESCE(sent_utc, created_at) AS sent_at
        FROM emails
        WHERE kind = 'health'
          AND subject = ?
          AND status IN ('sent', 'dry_run')
          AND COALESCE(sent_utc, created_at) > ?
          AND COALESCE(sent_utc, created_at) <= ?
        ORDER BY sent_at DESC, id DESC
        LIMIT 1
        """,
        (_HEALTH_SUBJECT, to_utc_iso(cutoff), to_utc_iso(now)),
    ).fetchone()


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def _result(
    *,
    status: HeartbeatStatus,
    problems: Sequence[str],
    notes: Sequence[str],
    subject: str,
    recipients: tuple[str, ...],
    email_id: int | None,
    reason: str,
    counts: dict[str, int],
    warnings: Sequence[str] = (),
    checks: dict[str, Any] | None = None,
    last_send_utc: datetime | None = None,
    spend_today_usd: float = 0.0,
    spend_cap_usd: float = 0.0,
) -> HeartbeatResult:
    return HeartbeatResult(
        status=status,
        problems=tuple(problems),
        notes=tuple(notes),
        subject=subject,
        recipients=recipients,
        email_id=email_id,
        reason=reason,
        counts=dict(counts),
        warnings=tuple(warnings),
        checks=dict(checks or {}),
        last_send_utc=last_send_utc,
        spend_today_usd=spend_today_usd,
        spend_cap_usd=spend_cap_usd,
    )


def _run_once(
    config: AppConfig,
    conn: sqlite3.Connection,
    *,
    now: datetime,
    dry_run: bool,
    mailer: Mailer | None,
    always: bool,
    current_run_id: int | None,
) -> HeartbeatResult:
    recipients = tuple(config.recipients.to)
    subject = _HEALTH_SUBJECT

    stale = feeds_stale_since(
        conn, hours=float(config.limits.feed_stale_alert_hours), now=now
    )
    stale_lines = _stale_feed_lines(stale)
    feed_summary, feed_checks = _feed_summary_lines(conn, now, stale)
    price_problems, price_notes, price_checks = _price_checks(config, conn, now)
    failure_lines, failure_count = _failed_email_lines(conn, now)
    run_error_lines, run_error_count = _run_error_lines(
        conn, now, current_run_id=current_run_id
    )
    spend = _llm_spend(config, conn, now)
    last_send_utc, last_send_line = _last_send(conn)

    problem_notes: list[str] = []
    problem_notes.extend(run_error_lines)
    if spend.over:
        problem_notes.append(
            f"LLM spend has reached or exceeded the daily cap: "
            f"${spend.spent_usd:.2f} of ${spend.cap_usd:.2f} CAP REACHED."
        )

    all_clear: list[str] = []
    if always and not (
        stale_lines or price_problems or failure_lines or run_error_lines or spend.over
    ):
        all_clear.append("No problems detected.")
    all_clear.extend(feed_summary)
    all_clear.extend(price_notes)
    all_clear.append(last_send_line)
    if not spend.over:
        all_clear.append(spend.line)
    all_clear.extend(f"Warning: {_redact(warning, limit=200)}" for warning in spend.warnings)

    notes = problem_notes + all_clear
    problems = (
        list(stale_lines)
        + list(price_problems)
        + list(failure_lines)
        + list(problem_notes)
    )
    has_problem = bool(
        stale_lines or price_problems or failure_lines or run_error_lines or spend.over
    )

    counts = {
        "problems": len(problems),
        "stale_feeds": len(stale),
        "prices_stopped": len(price_problems),
        "send_failures": failure_count,
        "run_errors": run_error_count,
        "budget_over": 1 if spend.over else 0,
        "feeds": len(feed_checks),
        "feeds_stale": len(stale),
    }
    checks = {
        "feeds": feed_checks,
        "prices": price_checks,
        "last_send_utc": last_send_utc.isoformat().replace("+00:00", "Z")
        if last_send_utc
        else None,
        "spend_today_usd": round(spend.spent_usd, 4),
        "spend_cap_usd": round(spend.cap_usd, 4),
        "spend_cost_column": spend.cost_column_present,
        "spend_allowance_column": spend.allowance_column_present,
    }

    if not has_problem and not always:
        return _result(
            status="suppressed",
            problems=problems,
            notes=notes,
            subject=subject,
            recipients=recipients,
            email_id=None,
            reason=(
                "no problems detected; heartbeat not sent "
                "(pass always=True for a daily note)"
            ),
            counts=counts,
            warnings=spend.warnings,
            checks=checks,
            last_send_utc=last_send_utc,
            spend_today_usd=spend.spent_usd,
            spend_cap_usd=spend.cap_usd,
        )

    # A re-run must not duplicate the daily note.  This is separate from the
    # daily email cap and only covers the standard [Health] subject.
    recent = _recent_health_email(conn, now)
    if recent is not None:
        sent_at = _parse_optional(recent["sent_at"], field="emails.sent_utc")
        stamp = format_ist(sent_at, with_date=True, with_utc=True) if sent_at else "recently"
        return _result(
            status="suppressed",
            problems=problems,
            notes=notes,
            subject=subject,
            recipients=recipients,
            email_id=None,
            reason=(
                f"a health email was already sent at {stamp}; "
                f"the same heartbeat is not re-sent within {HEARTBEAT_DEDUPE_MINUTES} minutes"
            ),
            counts=counts,
            warnings=spend.warnings,
            checks=checks,
            last_send_utc=last_send_utc,
            spend_today_usd=spend.spent_usd,
            spend_cap_usd=spend.cap_usd,
        )

    policy_warnings: list[str] = []
    policy = EmailPolicy.from_config(
        config, conn, now_utc=now, warn=policy_warnings.append
    )
    decision = policy.check("health", now_utc=now)
    if not decision.allowed:
        return _result(
            status="suppressed",
            problems=problems,
            notes=notes,
            subject=subject,
            recipients=recipients,
            email_id=None,
            reason=decision.reason,
            counts=counts,
            warnings=spend.warnings + tuple(policy_warnings) + decision.warnings,
            checks=checks,
            last_send_utc=last_send_utc,
            spend_today_usd=spend.spent_usd,
            spend_cap_usd=spend.cap_usd,
        )

    message = render_health(
        HealthInput(
            now_utc=now,
            recipients=recipients,
            sender=config.recipients.sender,
            stale_feeds=tuple(stale_lines),
            prices_stopped=tuple(price_problems),
            send_failures=tuple(failure_lines),
            notes=tuple(notes),
        )
    )
    message.sent_utc = now

    transport = mailer if mailer is not None else build_mailer(config, dry_run=dry_run)
    warnings = list(spend.warnings) + policy_warnings
    try:
        mail_result = transport.send(message)
    except Exception as exc:  # noqa: BLE001 - delivery failure is a result, not a crash
        message.status = "failed"
        message.error = _redact(f"{type(exc).__name__}: {exc}", limit=500)
        try:
            email_id = policy.record(message, now_utc=now)
        except sqlite3.Error:
            email_id = None
        return _result(
            status="failed",
            problems=problems,
            notes=notes,
            subject=subject,
            recipients=recipients,
            email_id=email_id,
            reason=f"send failed: {message.error}",
            counts=counts,
            warnings=warnings,
            checks=checks,
            last_send_utc=last_send_utc,
            spend_today_usd=spend.spent_usd,
            spend_cap_usd=spend.cap_usd,
        )

    message.sent_utc = mail_result.sent_utc or now
    if mail_result.ok:
        message.status = "sent" if mail_result.status == "sent" else "dry_run"
        message.error = None
    else:
        message.status = "failed"
        message.error = _redact(mail_result.error or "mailer reported failure", limit=500)
    email_id = policy.record(message, now_utc=now)

    if not mail_result.ok:
        return _result(
            status="failed",
            problems=problems,
            notes=notes,
            subject=subject,
            recipients=recipients,
            email_id=email_id,
            reason=f"send failed: {message.error}",
            counts=counts,
            warnings=warnings,
            checks=checks,
            last_send_utc=last_send_utc,
            spend_today_usd=spend.spent_usd,
            spend_cap_usd=spend.cap_usd,
        )

    if message.status == "sent":
        status: HeartbeatStatus = "sent"
        reason = "health email sent"
    else:
        status = "dry_run"
        reason = (
            f"dry run: wrote {mail_result.path}"
            if mail_result.path is not None
            else "dry run: email not sent"
        )
    return _result(
        status=status,
        problems=problems,
        notes=notes,
        subject=subject,
        recipients=recipients,
        email_id=email_id,
        reason=reason,
        counts=counts,
        warnings=warnings,
        checks=checks,
        last_send_utc=last_send_utc,
        spend_today_usd=spend.spent_usd,
        spend_cap_usd=spend.cap_usd,
    )


def run_heartbeat(
    config: AppConfig,
    conn: sqlite3.Connection,
    *,
    now: str | datetime | None = None,
    dry_run: bool = True,
    mailer: Mailer | None = None,
    always: bool = False,
) -> HeartbeatResult:
    """Inspect health and send/fake-send the daily heartbeat.

    ``always=True`` sends the compact note even when every check is clean;
    ``always=False`` (the default) sends only when a problem is present.  A
    supplied ``mailer`` is used as-is for offline tests.  Operational failures
    are returned as ``HeartbeatResult(status="failed")`` and recorded in
    ``run_log``; a suppressed heartbeat is a successful run (exit 0).
    """

    if not isinstance(always, bool):
        raise ValueError("always must be a boolean")
    instant = resolve_now(now, field="heartbeat --now")
    recipients = tuple(config.recipients.to)

    with run_log(
        conn,
        "heartbeat",
        now=instant,
        detail={
            "dry_run": bool(dry_run),
            "always": always,
            "status": "running",
        },
        logger_name="heartbeat",
    ) as entry:
        try:
            result = _run_once(
                config,
                conn,
                now=instant,
                dry_run=dry_run,
                mailer=mailer,
                always=always,
                current_run_id=entry.id,
            )
        except Exception as exc:  # noqa: BLE001 - the job reports a failed result
            reason = _redact(f"{type(exc).__name__}: {exc}", limit=500)
            result = _result(
                status="failed",
                problems=(),
                notes=(),
                subject=_HEALTH_SUBJECT,
                recipients=recipients,
                email_id=None,
                reason=reason,
                counts={},
            )
            entry.mark_failed(reason)

        entry.update(
            {
                "status": result.status,
                "problems": len(result.problems),
                "counts": result.counts,
                "email_id": result.email_id,
                "reason": result.reason,
                "warnings": list(result.warnings),
                "always": always,
            }
        )
        if result.status == "failed" and not entry.explicit_failure:
            entry.mark_failed(result.reason)
        return result


__all__ = [
    "HEARTBEAT_DEDUPE_MINUTES",
    "HEARTBEAT_LOOKBACK_HOURS",
    "HeartbeatResult",
    "UNFINISHED_RUN_GRACE_MINUTES",
    "run_heartbeat",
]
