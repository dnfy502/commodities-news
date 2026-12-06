"""Brief period maths, mail policy and result contract."""

from __future__ import annotations

import email
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import _support  # noqa: F401
import test_brief_common as kit

from commodities.jobs.brief import (
    BRIEF_LOCK_MINUTES,
    FALLBACK_PERIOD_HOURS,
    BriefRequest,
    BriefResult,
    run_brief,
)


class BriefPeriodTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.config = kit.load_test_config(self.tmp)
        self.conn = kit.make_db(self.tmp)
        self.now = kit.at(18, 3, 0)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def run_brief(self, kind: str = "morning", *, now=None, mailer=None, dry_run=True) -> BriefResult:
        request = BriefRequest(kind=kind, now=now or self.now, dry_run=dry_run)  # type: ignore[arg-type]
        return run_brief(self.config, self.conn, request, mailer=mailer)

    # -- period ---------------------------------------------------------

    def test_no_previous_brief_falls_back_to_twelve_hours(self) -> None:
        result = self.run_brief()
        self.assertEqual(result.period_end, self.now)
        self.assertEqual(result.period_start, self.now - timedelta(hours=FALLBACK_PERIOD_HOURS))
        self.assertEqual(result.status, "dry_run")

    def test_previous_morning_brief_anchors_the_period(self) -> None:
        anchor = kit.at(17, 3, 0)
        kit.add_run(self.conn, "brief:morning", anchor, status="sent")
        result = self.run_brief()
        self.assertEqual(result.period_start, anchor)
        self.assertEqual(result.period_end, self.now)

    def test_evening_period_uses_the_previous_evening_brief(self) -> None:
        kit.add_run(self.conn, "brief:morning", kit.at(18, 3, 0), status="sent")
        anchor = kit.at(17, 16, 30)
        kit.add_run(self.conn, "brief:evening", anchor, status="dry_run")
        now = kit.at(18, 16, 30)
        result = self.run_brief("evening", now=now)
        self.assertEqual(result.period_start, anchor)
        self.assertEqual(result.period_end, now)

    def test_suppressed_and_failed_runs_do_not_move_the_anchor(self) -> None:
        sent = kit.at(16, 3, 0)
        kit.add_run(self.conn, "brief:morning", sent, status="sent")
        kit.add_run(self.conn, "brief:morning", kit.at(17, 3, 0), status="suppressed")
        kit.add_run(
            self.conn,
            "brief:morning",
            kit.at(17, 9, 0),
            ok=False,
            status="failed",
            failure="synthetic failed brief",
        )
        result = self.run_brief()
        self.assertEqual(result.period_start, sent)

    def test_now_keyword_overrides_request_now(self) -> None:
        request = BriefRequest(kind="morning", now=kit.at(18, 3, 0))
        override = kit.at(18, 16, 30)
        result = run_brief(self.config, self.conn, request, now=override)
        self.assertEqual(result.period_end, override)
        self.assertEqual(result.subject, "[Brief] Morning 18 Nov")

    # -- idempotence and the shared lock --------------------------------

    def test_same_now_does_not_send_twice(self) -> None:
        mailer = kit.RecordingMailer()
        first = self.run_brief(mailer=mailer)
        second = self.run_brief(mailer=mailer)
        self.assertEqual(first.status, "sent")
        self.assertEqual(second.status, "suppressed")
        self.assertIn("does not send a second brief", second.reason)
        self.assertEqual(len(mailer.messages), 1)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM emails WHERE kind='brief'").fetchone()[0],
            1,
        )

    def test_morning_and_evening_share_the_rerun_lock_not_the_alert_cooldown(self) -> None:
        mailer = kit.RecordingMailer()
        first = self.run_brief("morning", mailer=mailer)
        second = self.run_brief(
            "evening", now=self.now + timedelta(minutes=BRIEF_LOCK_MINUTES // 2), mailer=mailer
        )
        self.assertEqual(first.status, "sent")
        self.assertEqual(second.status, "suppressed")
        self.assertIn("brief lock", second.reason)
        self.assertIn("alert cooldown does not apply", second.reason)
        self.assertEqual(len(mailer.messages), 1)

    def test_exactly_at_lock_boundary_is_allowed(self) -> None:
        mailer = kit.RecordingMailer()
        self.run_brief("morning", mailer=mailer)
        second = self.run_brief(
            "evening", now=self.now + timedelta(minutes=BRIEF_LOCK_MINUTES), mailer=mailer
        )
        self.assertEqual(second.status, "sent")
        self.assertEqual(len(mailer.messages), 2)

    # -- daily cap ------------------------------------------------------

    def test_alert_cap_does_not_suppress_the_brief(self) -> None:
        self.config = kit.load_test_config(self.tmp, limits=kit.limits(emails_per_day=3))
        for index in range(3):
            kit.add_email(
                self.conn,
                kit.at(17, 19, index),
                kind="alert",
                subject=f"[Commodities] sample {index}",
            )

        result = self.run_brief()
        self.assertEqual(result.status, "dry_run")
        self.assertIsNotNone(result.email_id)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0], 4
        )

    # -- sending and fields ---------------------------------------------

    def test_recording_mailer_sees_the_expected_message(self) -> None:
        mailer = kit.RecordingMailer()
        result = self.run_brief(mailer=mailer)
        self.assertEqual(result.status, "sent")
        message = mailer.messages[0]
        self.assertEqual(message.kind, "brief")
        self.assertEqual(message.subject, "[Brief] Morning 18 Nov")
        self.assertEqual(message.recipients, kit.READERS)
        self.assertEqual(message.sender, kit.SENDER)
        self.assertIn("MORNING BRIEF", message.body)
        self.assertIn("MOVES SINCE LAST BRIEF", message.body)

    def test_null_mailer_writes_a_readable_eml(self) -> None:
        result = self.run_brief()
        self.assertEqual(result.status, "dry_run")
        outbox = self.config.paths.outbox_dir
        files = sorted(outbox.glob("*.eml"))
        self.assertEqual(len(files), 1)
        parsed = email.message_from_bytes(files[0].read_bytes(), policy=email.policy.default)
        body = parsed.get_body(preferencelist=("plain",)).get_content()
        self.assertIn("Subject: [Brief] Morning 18 Nov", files[0].read_text(encoding="utf-8"))
        self.assertIn("MORNING BRIEF", body)
        self.assertIn("Nothing unusual since the last brief.", body)
        self.assertIn(kit.READERS[0], files[0].read_text(encoding="utf-8"))

    def test_failed_mailer_records_a_failed_email(self) -> None:
        mailer = kit.RecordingMailer(status="failed")
        result = self.run_brief(mailer=mailer)
        self.assertEqual(result.status, "failed")
        self.assertIsNotNone(result.email_id)
        row = self.conn.execute(
            "SELECT status FROM emails WHERE id = ?", (result.email_id,)
        ).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertIn("send failed", result.reason)

    def test_mailer_exception_is_redacted_in_the_result_and_email_log(self) -> None:
        class ExplodingMailer:
            name = "exploding"

            def send(self, message):
                raise RuntimeError("SMTP login failed password=hunter2")

        result = self.run_brief(mailer=ExplodingMailer())
        self.assertEqual(result.status, "failed")
        self.assertNotIn("hunter2", result.reason)
        self.assertIsNotNone(result.email_id)
        row = self.conn.execute(
            "SELECT error FROM emails WHERE id = ?", (result.email_id,)
        ).fetchone()
        self.assertNotIn("hunter2", row["error"])
        self.assertIn("***", row["error"])

    def test_invalid_request_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            BriefRequest(kind="noon", now=self.now)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            BriefRequest(kind="morning", now=self.now, dry_run="yes")  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
