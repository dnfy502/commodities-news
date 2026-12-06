"""Send policy: per-instrument alert cooldown, daily cap and cap notice.

The policy reads the existing ``emails``, ``analyses`` and ``triggers`` tables.
It never changes the schema and never writes except through the optional
:meth:`EmailPolicy.record` helper, which stores the message via
:func:`commodities.db.insert_email`.

Definitions
-----------
Cooldown
    At most one alert per instrument per ``cooldown_minutes`` (default 60).  An
    alert sent exactly 60 minutes ago no longer blocks a new one; 59 minutes
    does.  A blocked move is *folded*: the caller is told, via the returned
    reason, that it belongs in the next brief.

Daily alert cap
    Only sent or dry-run *alert* emails count, per IST calendar day (not UTC
    and not the host timezone).  ``emails_per_day`` defaults to 12.  Briefs,
    heartbeats and health notices are deliberately outside this cap: routine
    scheduled mail must not be silenced by a busy alert day.  When the cap is
    hit, the first blocked attempt of the day reports ``cap_notice_due``; the
    caller may send one :data:`CAP_NOTICE_SUBJECT` health message, which
    bypasses the cap and is recorded like any other email.

Conservative allow
    If a query cannot attribute an old alert to an instrument (for example an
    ``emails`` row with no analysis/trigger), the policy allows the new alert
    and records a warning instead of guessing.  If the database cannot be
    queried at all, the same allow-with-warning rule applies.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Mapping

from ..config import AppConfig
from ..db import insert_email
from ..models import EmailMessage, EmailKind
from ..timeutil import IST, UTC, ensure_utc, format_ist, parse_utc, to_utc_iso, utc_now
from .render import render_health
from .templates import HealthInput

DEFAULT_COOLDOWN_MINUTES = 60
DEFAULT_EMAILS_PER_DAY = 12
COUNTED_STATUSES = ("sent", "dry_run")
CAP_NOTICE_SUBJECT = "[Health] Daily email cap reached"
CAP_NOTICE_MARKER = "Daily email cap reached"


def ist_day_bounds(now_utc: datetime) -> tuple[datetime, datetime]:
    """UTC bounds of the IST calendar day containing ``now_utc``.

    The end is exclusive, so an email at exactly midnight IST belongs to the
    new day.
    """

    local = ensure_utc(now_utc, field="now_utc").astimezone(IST)
    start_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """What the caller may do with one prospective email."""

    allowed: bool
    code: str
    reason: str
    kind: str = ""
    instrument: str = ""
    folded: bool = False
    retry_at_utc: datetime | None = None
    cap_notice_due: bool = False
    warnings: tuple[str, ...] = ()

    def __bool__(self) -> bool:  # pragma: no cover - tiny convenience
        return self.allowed


class EmailPolicy:
    """Enforce the mailer rules against the SQLite store.

    ``conn`` is a normal :mod:`sqlite3` connection; the policy never commits
    schema changes.  Pass ``now_utc`` at construction or to each call for
    deterministic tests and replay.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        cooldown_minutes: int | Mapping[str, int] = DEFAULT_COOLDOWN_MINUTES,
        emails_per_day: int = DEFAULT_EMAILS_PER_DAY,
        now_utc: datetime | None = None,
        warn: Callable[[str], None] | None = None,
    ) -> None:
        if emails_per_day < 1:
            raise ValueError("emails_per_day must be at least 1")
        self.conn = conn
        self.emails_per_day = int(emails_per_day)
        self.now_utc = ensure_utc(now_utc, field="now_utc") if now_utc is not None else None
        self._warn_callback = warn
        self.warnings: list[str] = []

        if isinstance(cooldown_minutes, Mapping):
            self._default_cooldown = DEFAULT_COOLDOWN_MINUTES
            self._cooldowns = {str(name).casefold(): int(value) for name, value in cooldown_minutes.items()}
            for name, value in self._cooldowns.items():
                if value < 0:
                    raise ValueError(f"cooldown for {name!r} must be >= 0")
        else:
            if cooldown_minutes < 0:
                raise ValueError("cooldown_minutes must be >= 0")
            self._default_cooldown = int(cooldown_minutes)
            self._cooldowns = {}

    # -- construction ---------------------------------------------------

    @classmethod
    def from_config(
        cls,
        config: AppConfig,
        conn: sqlite3.Connection,
        *,
        now_utc: datetime | None = None,
        warn: Callable[[str], None] | None = None,
    ) -> "EmailPolicy":
        """Use ``limits.emails_per_day`` and each instrument's cooldown."""

        cooldowns = {name: instrument.cooldown_minutes for name, instrument in config.instruments.items()}
        return cls(
            conn,
            cooldown_minutes=cooldowns,
            emails_per_day=config.limits.emails_per_day,
            now_utc=now_utc,
            warn=warn,
        )

    # -- public properties ---------------------------------------------

    @property
    def cooldown_minutes(self) -> int:
        """Default cooldown, used when no per-instrument override exists."""

        return self._default_cooldown

    def cooldown_for(self, instrument: str) -> int:
        return self._cooldowns.get(instrument.casefold(), self._default_cooldown)

    # -- decisions ------------------------------------------------------

    def check(
        self,
        kind: EmailKind,
        instrument: str | None = None,
        *,
        now_utc: datetime | None = None,
    ) -> PolicyDecision:
        """Decide whether one email may be sent now.

        ``instrument`` is required for an alert cooldown check.  A missing
        instrument is treated as "cannot identify": allow, but warn.
        """

        if kind not in ("alert", "brief", "health"):
            raise ValueError(f"invalid email kind {kind!r}")
        now = self._resolve_now(now_utc)
        warnings: list[str] = []

        # The daily cap is an *alert* cap.  Briefs, heartbeats and health
        # notices are scheduled operator mail and must never be held because
        # twelve move alerts already went out today.
        if kind != "alert":
            return PolicyDecision(
                allowed=True,
                code="ok",
                reason=f"{kind} emails are outside the daily alert cap",
                kind=kind,
                instrument=instrument or "",
            )

        count = self._count_today(now, warnings)
        if count is not None and count >= self.emails_per_day:
            notice_due = self._cap_notice_due(now, warnings)
            reason = (
                f"daily alert cap reached: {count} of {self.emails_per_day} alerts already sent "
                f"on {format_ist(now, with_date=True)}; further alerts are held until the next IST day"
            )
            return PolicyDecision(
                allowed=False,
                code="daily_cap",
                reason=reason,
                kind=kind,
                instrument=instrument or "",
                cap_notice_due=notice_due,
                warnings=tuple(warnings),
            )

        if not instrument:
            warning = "alert has no instrument; cooldown cannot be checked, allowing conservatively"
            self._warn(warning)
            warnings.append(warning)
            return PolicyDecision(
                allowed=True,
                code="ok",
                reason="no instrument supplied; cooldown skipped",
                kind=kind,
                warnings=tuple(warnings),
            )
        last, attribution_warnings = self._last_alert(instrument, now)
        warnings.extend(attribution_warnings)
        if last is not None:
            cooldown = self.cooldown_for(instrument)
            elapsed = (now - last).total_seconds()
            if elapsed < cooldown * 60:
                retry = last + timedelta(minutes=cooldown)
                elapsed_minutes = int(elapsed // 60)
                reason = (
                    f"{instrument} alert suppressed: an alert was sent at "
                    f"{format_ist(last, with_date=False)}, {elapsed_minutes} min ago; "
                    f"the {cooldown} min cooldown ends {format_ist(retry, with_date=False)}. "
                    "Later moves fold into the next brief."
                )
                return PolicyDecision(
                    allowed=False,
                    code="cooldown",
                    reason=reason,
                    kind=kind,
                    instrument=instrument,
                    folded=True,
                    retry_at_utc=retry,
                    warnings=tuple(warnings),
                )

        return PolicyDecision(
            allowed=True,
            code="ok",
            reason="allowed",
            kind=kind,
            instrument=instrument or "",
            warnings=tuple(warnings),
        )

    def check_alert(self, instrument: str, *, now_utc: datetime | None = None) -> PolicyDecision:
        return self.check("alert", instrument, now_utc=now_utc)

    def remaining_today(self, *, now_utc: datetime | None = None) -> int:
        """How many more alerts fit under the daily alert cap (never negative)."""

        now = self._resolve_now(now_utc)
        warnings: list[str] = []
        count = self._count_today(now, warnings)
        if count is None:
            return self.emails_per_day
        return max(0, self.emails_per_day - count)

    def cap_notice_due(self, *, now_utc: datetime | None = None) -> bool:
        now = self._resolve_now(now_utc)
        warnings: list[str] = []
        due = self._cap_notice_due(now, warnings)
        for warning in warnings:
            self._warn(warning)
        return due

    # -- cap notice -----------------------------------------------------

    def build_cap_notice(
        self,
        *,
        recipients: tuple[str, ...],
        sender: str,
        now_utc: datetime | None = None,
    ) -> EmailMessage:
        """A one-per-IST-day health email announcing the cap.

        This message is deliberately allowed over the cap: it is the notice the
        spec requires.  Send it directly rather than through :meth:`check`.
        """

        now = self._resolve_now(now_utc)
        warnings: list[str] = []
        count = self._count_today(now, warnings)
        shown = count if count is not None and count >= self.emails_per_day else self.emails_per_day
        message = render_health(
            HealthInput(
                now_utc=now,
                recipients=recipients,
                sender=sender,
                notes=(
                    f"{CAP_NOTICE_MARKER}: {shown} alert emails were sent on "
                    f"{format_ist(now, with_date=True)}; the alert cap is {self.emails_per_day}. "
                    "Further alerts are held until the next IST day; briefs and health mail "
                    "continue normally, and held alerts fold into the next brief.",
                ),
            )
        )
        message.subject = CAP_NOTICE_SUBJECT
        return message

    # -- recording ------------------------------------------------------

    def record(self, message: EmailMessage, *, now_utc: datetime | None = None) -> int:
        """Store an email row so later policy checks can see it."""

        return insert_email(self.conn, message, now=now_utc)

    # -- internals ------------------------------------------------------

    def _resolve_now(self, value: datetime | None) -> datetime:
        if value is not None:
            return ensure_utc(value, field="now_utc")
        if self.now_utc is not None:
            return self.now_utc
        return utc_now()

    def _warn(self, message: str) -> None:
        self.warnings.append(message)
        if self._warn_callback is not None:
            self._warn_callback(message)

    def _count_today(self, now: datetime, warnings: list[str]) -> int | None:
        start, end = ist_day_bounds(now)
        try:
            row = self.conn.execute(
                """
                SELECT COUNT(*) AS n
                FROM emails
                WHERE kind = 'alert'
                  AND status IN (?, ?)
                  AND COALESCE(sent_utc, created_at) >= ?
                  AND COALESCE(sent_utc, created_at) < ?
                """,
                (*COUNTED_STATUSES, to_utc_iso(start), to_utc_iso(end)),
            ).fetchone()
        except sqlite3.Error as exc:
            warning = f"could not count today's emails ({exc}); allowing conservatively"
            self._warn(warning)
            warnings.append(warning)
            return None
        return int(row[0]) if row is not None else 0

    def _last_alert(self, instrument: str, now: datetime) -> tuple[datetime | None, list[str]]:
        cooldown = self.cooldown_for(instrument)
        if cooldown == 0:
            return None, []
        since = now - timedelta(minutes=cooldown)
        warnings: list[str] = []
        try:
            rows = self.conn.execute(
                """
                SELECT e.id AS email_id,
                       COALESCE(e.sent_utc, e.created_at) AS sent_at,
                       t.instrument AS instrument
                FROM emails e
                LEFT JOIN analyses a ON a.id = e.analysis_id
                LEFT JOIN triggers t ON t.id = a.trigger_id
                WHERE e.kind = 'alert'
                  AND e.status IN (?, ?)
                  AND COALESCE(e.sent_utc, e.created_at) >= ?
                ORDER BY sent_at DESC
                """,
                (*COUNTED_STATUSES, to_utc_iso(since)),
            ).fetchall()
        except sqlite3.Error as exc:
            warning = f"could not query prior alerts ({exc}); allowing conservatively"
            self._warn(warning)
            warnings.append(warning)
            return None, warnings

        latest: datetime | None = None
        unattributed: list[int] = []
        for row in rows:
            name = row[2]
            if name is None:
                unattributed.append(int(row[0]))
                continue
            if str(name).casefold() != instrument.casefold():
                continue
            try:
                sent_at = parse_utc(str(row[1]), field="emails.sent_utc")
            except ValueError:
                unattributed.append(int(row[0]))
                continue
            if latest is None or sent_at > latest:
                latest = sent_at

        if unattributed:
            ids = ", ".join(str(value) for value in unattributed[:5])
            suffix = "" if len(unattributed) <= 5 else ", ..."
            warning = (
                f"{len(unattributed)} recent alert email(s) could not be attributed to an instrument "
                f"(email ids {ids}{suffix}); ignored for the cooldown check"
            )
            if latest is None:
                warning += ", allowing the new alert conservatively"
            self._warn(warning)
            warnings.append(warning)
        return latest, warnings

    def _cap_notice_due(self, now: datetime, warnings: list[str]) -> bool:
        start, end = ist_day_bounds(now)
        try:
            row = self.conn.execute(
                """
                SELECT COUNT(*) AS n
                FROM emails
                WHERE kind = 'health'
                  AND status IN (?, ?)
                  AND subject = ?
                  AND COALESCE(sent_utc, created_at) >= ?
                  AND COALESCE(sent_utc, created_at) < ?
                """,
                (*COUNTED_STATUSES, CAP_NOTICE_SUBJECT, to_utc_iso(start), to_utc_iso(end)),
            ).fetchone()
        except sqlite3.Error as exc:
            warning = f"could not check whether the cap notice was already sent ({exc}); assuming it was"
            self._warn(warning)
            warnings.append(warning)
            return False
        return int(row[0]) == 0 if row is not None else True


__all__ = [
    "CAP_NOTICE_MARKER",
    "CAP_NOTICE_SUBJECT",
    "COUNTED_STATUSES",
    "DEFAULT_COOLDOWN_MINUTES",
    "DEFAULT_EMAILS_PER_DAY",
    "EmailPolicy",
    "PolicyDecision",
    "ist_day_bounds",
]
