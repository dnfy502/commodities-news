from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import _support as support

from commodities.config import load_config
from commodities.db import (
    init_db,
    insert_analysis,
    insert_email,
    insert_trigger,
)
from commodities.mail.limits import (
    CAP_NOTICE_SUBJECT,
    EmailPolicy,
    ist_day_bounds,
)
from commodities.models import EmailMessage, Trigger

UTC = timezone.utc


def at(day: int, hour: int, minute: int) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


def add_alert(
    conn: sqlite3.Connection,
    instrument: str,
    when: datetime,
    *,
    attributed: bool = True,
    status: str = "sent",
) -> int:
    trigger = Trigger(
        instrument=instrument,
        kind="price",
        window_start_utc=when - timedelta(minutes=30),
        window_end_utc=when,
        return_pct=-1.2,
        threshold_used=0.6,
    )
    trigger_id = insert_trigger(conn, trigger, now=when)
    analysis_id = None
    if attributed:
        analysis_id = insert_analysis(
            conn,
            trigger_id=trigger_id,
            context_json="{}",
            model_analyst="stub-analyst",
            model_verifier="stub-verifier",
            now=when,
        )
    message = EmailMessage(
        kind="alert",
        subject=f"[Commodities] {instrument}",
        body="move",
        recipients=("reader@example.com",),
        sender="sender@example.com",
        analysis_id=analysis_id,
        status=status,  # type: ignore[arg-type]
        sent_utc=when,
    )
    return insert_email(conn, message, now=when)


def add_email(
    conn: sqlite3.Connection,
    when: datetime,
    *,
    kind: str = "brief",
    subject: str | None = None,
    status: str = "sent",
) -> int:
    message = EmailMessage(
        kind=kind,  # type: ignore[arg-type]
        subject=subject or f"[{kind.title()}] sample",
        body="body",
        recipients=("reader@example.com",),
        sender="sender@example.com",
        status=status,  # type: ignore[arg-type]
        sent_utc=when,
    )
    return insert_email(conn, message, now=when)


class CooldownTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = init_db(":memory:")
        self.addCleanup(self.conn.close)

    def test_default_cooldown_is_sixty_minutes(self) -> None:
        policy = EmailPolicy(self.conn, now_utc=at(17, 16, 5))
        self.assertEqual(policy.cooldown_minutes, 60)
        self.assertEqual(policy.cooldown_for("gold"), 60)

    def test_suppresses_at_59_minutes_and_allows_at_60(self) -> None:
        sent = at(17, 15, 35)  # 21:05 IST
        add_alert(self.conn, "gold", sent)

        suppressed = EmailPolicy(self.conn).check_alert("gold", now_utc=sent + timedelta(minutes=59))
        self.assertFalse(suppressed.allowed)
        self.assertEqual(suppressed.code, "cooldown")
        self.assertTrue(suppressed.folded)
        self.assertIn("next brief", suppressed.reason)
        self.assertEqual(suppressed.retry_at_utc, sent + timedelta(minutes=60))

        allowed = EmailPolicy(self.conn).check_alert("gold", now_utc=sent + timedelta(minutes=60))
        self.assertTrue(allowed.allowed)
        self.assertEqual(allowed.code, "ok")
        self.assertFalse(allowed.folded)
        self.assertIsNone(allowed.retry_at_utc)

    def test_cooldown_is_per_instrument(self) -> None:
        sent = at(17, 15, 35)
        add_alert(self.conn, "silver", sent)
        decision = EmailPolicy(self.conn).check_alert("gold", now_utc=sent + timedelta(minutes=5))
        self.assertTrue(decision.allowed)
        silver = EmailPolicy(self.conn).check_alert("silver", now_utc=sent + timedelta(minutes=5))
        self.assertFalse(silver.allowed)

    def test_per_instrument_override(self) -> None:
        sent = at(17, 15, 35)
        add_alert(self.conn, "gold", sent)
        policy = EmailPolicy(self.conn, cooldown_minutes={"gold": 15})
        self.assertFalse(policy.check_alert("gold", now_utc=sent + timedelta(minutes=14)).allowed)
        self.assertTrue(policy.check_alert("gold", now_utc=sent + timedelta(minutes=15)).allowed)

    def test_zero_cooldown_always_allows(self) -> None:
        sent = at(17, 15, 35)
        add_alert(self.conn, "gold", sent)
        policy = EmailPolicy(self.conn, cooldown_minutes=0)
        self.assertTrue(policy.check_alert("gold", now_utc=sent).allowed)

    def test_unattributed_alert_allows_with_warning(self) -> None:
        sent = at(17, 15, 35)
        add_alert(self.conn, "gold", sent, attributed=False)
        policy = EmailPolicy(self.conn)
        decision = policy.check_alert("gold", now_utc=sent + timedelta(minutes=5))
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.code, "ok")
        self.assertTrue(decision.warnings)
        self.assertIn("could not be attributed", decision.warnings[0])
        self.assertTrue(any("could not be attributed" in warning for warning in policy.warnings))

    def test_missing_schema_allows_with_warning(self) -> None:
        raw = sqlite3.connect(":memory:")
        self.addCleanup(raw.close)
        policy = EmailPolicy(raw)
        decision = policy.check_alert("gold", now_utc=at(17, 16, 5))
        self.assertTrue(decision.allowed)
        self.assertTrue(decision.warnings)
        self.assertIn("could not count", decision.warnings[0])

    def test_alert_without_instrument_allows_with_warning(self) -> None:
        policy = EmailPolicy(self.conn, now_utc=at(17, 16, 5))
        decision = policy.check("alert")
        self.assertTrue(decision.allowed)
        self.assertTrue(decision.warnings)


class DailyCapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = init_db(":memory:")
        self.addCleanup(self.conn.close)
        self.now = at(17, 12, 0)  # 17:30 IST, comfortably inside one IST day

    def _fill(self, count: int, *, kind: str = "alert") -> None:
        for index in range(count):
            add_email(self.conn, at(17, 4, 0) + timedelta(minutes=index), kind=kind)

    def test_cap_allows_at_eleven(self) -> None:
        self._fill(11)
        policy = EmailPolicy(self.conn, now_utc=self.now)
        decision = policy.check_alert("gold")
        self.assertTrue(decision.allowed)
        self.assertEqual(policy.remaining_today(), 1)

    def test_cap_blocks_at_twelve(self) -> None:
        self._fill(12)
        policy = EmailPolicy(self.conn, now_utc=self.now)
        decision = policy.check_alert("gold")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.code, "daily_cap")
        self.assertTrue(decision.cap_notice_due)
        self.assertIn("12 of 12", decision.reason)
        self.assertEqual(policy.remaining_today(), 0)

    def test_cap_blocks_at_thirteen(self) -> None:
        self._fill(13)
        decision = EmailPolicy(self.conn, now_utc=self.now).check("alert", "gold")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.code, "daily_cap")

    def test_briefs_and_health_do_not_count_toward_the_alert_cap(self) -> None:
        self._fill(6, kind="health")
        self._fill(6, kind="brief")
        policy = EmailPolicy(self.conn, now_utc=self.now)
        decision = policy.check("alert", "gold")
        self.assertTrue(decision.allowed)
        self.assertEqual(policy.remaining_today(), 12)

    def test_alert_cap_never_blocks_briefs_health_or_heartbeat(self) -> None:
        self._fill(12)
        policy = EmailPolicy(self.conn, now_utc=self.now)
        for kind in ("brief", "health"):
            decision = policy.check(kind)
            self.assertTrue(decision.allowed, kind)
            self.assertEqual(decision.code, "ok", kind)
            self.assertFalse(decision.cap_notice_due, kind)
        self.assertFalse(policy.check("alert", "gold").allowed)

    def test_only_sent_and_dry_run_alerts_count(self) -> None:
        self._fill(11)
        add_email(self.conn, at(17, 5, 0), kind="alert", status="draft")
        add_email(self.conn, at(17, 5, 1), kind="alert", status="failed")
        decision = EmailPolicy(self.conn, now_utc=self.now).check("alert", "gold")
        self.assertTrue(decision.allowed)

    def test_cap_is_counted_per_ist_day(self) -> None:
        # 11 alerts sent late on 17 Nov IST; now is 00:10 IST on 18 Nov.
        for index in range(11):
            add_email(self.conn, at(17, 17, 0) + timedelta(minutes=index), kind="alert")
        one_more = add_email(self.conn, at(17, 18, 40), kind="alert")  # 00:10 IST on 18 Nov
        self.assertGreater(one_more, 0)
        decision = EmailPolicy(self.conn, now_utc=at(17, 18, 45)).check("alert", "gold")
        self.assertTrue(decision.allowed)  # yesterday's 11 do not count

    def test_ist_day_bounds_cross_utc_midnight(self) -> None:
        start, end = ist_day_bounds(at(17, 18, 40))  # 00:10 IST on 18 Nov
        self.assertEqual(start, at(17, 18, 30))
        self.assertEqual(end, at(18, 18, 30))

    def test_cap_notice_is_due_once_and_recorded(self) -> None:
        self._fill(12)
        policy = EmailPolicy(self.conn, now_utc=self.now)
        first = policy.check_alert("gold")
        self.assertTrue(first.cap_notice_due)
        self.assertTrue(policy.cap_notice_due())

        notice = policy.build_cap_notice(
            recipients=("reader@example.com",),
            sender="sender@example.com",
            now_utc=self.now,
        )
        self.assertEqual(notice.kind, "health")
        self.assertEqual(notice.subject, CAP_NOTICE_SUBJECT)
        self.assertIn("Daily email cap reached", notice.body)
        notice.status = "dry_run"
        policy.record(notice, now_utc=self.now)

        self.assertFalse(policy.cap_notice_due())
        second = policy.check_alert("gold")
        self.assertFalse(second.cap_notice_due)

    def test_cap_notice_subject_is_a_health_prefix(self) -> None:
        self.assertTrue(CAP_NOTICE_SUBJECT.startswith("[Health]"))

    def test_from_config_uses_limits_and_instrument_cooldowns(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            config_path = support.write_config(tmp)
            config = load_config(config_path)
            conn = init_db(tmp / "var" / "test.db")
            self.addCleanup(conn.close)
            policy = EmailPolicy.from_config(config, conn, now_utc=self.now)
            self.assertEqual(policy.emails_per_day, 12)
            self.assertEqual(policy.cooldown_for("gold"), 60)

    def test_as_of_policy_uses_constructor_clock(self) -> None:
        self._fill(12)
        policy = EmailPolicy(self.conn, now_utc=self.now)
        self.assertFalse(policy.check_alert("gold").allowed)


if __name__ == "__main__":
    unittest.main()
