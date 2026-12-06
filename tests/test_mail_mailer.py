from __future__ import annotations

import email
import logging
import os
import smtplib
import tempfile
import unittest
from datetime import datetime, timezone
from email import policy as email_policy
from pathlib import Path
from unittest import mock

import _support as support

from commodities.config import load_config
from commodities.mail.mailer import (
    MailResult,
    Mailer,
    MailerError,
    NullMailer,
    SmtpMailer,
    build_mailer,
)
from commodities.models import EmailMessage

UTC = timezone.utc
SENDER = "sender@example.com"
RECIPIENTS = ("recipient@example.com", "second-reader@example.com")
PASSWORD = "app-password-that-must-not-leak"


def message(subject: str = "[Commodities] Gold -1.4% in 30 min | driver: Fed statement") -> EmailMessage:
    return EmailMessage(
        kind="alert",
        subject=subject,
        body="MOVE\n- Gold -1.4% (30 min to 21:35 IST).\n",
        recipients=RECIPIENTS,
        sender=SENDER,
        analysis_id=7,
        status="draft",
    )


class FakeSMTP:
    def __init__(self, controller: "FakeController", host: str, port: int, timeout: float | None) -> None:
        self.controller = controller
        self.host = host
        self.port = port
        self.timeout = timeout
        self.calls: list[object] = []
        self.sent: list[object] = []
        self.closed = False

    def ehlo(self) -> None:
        self.calls.append("ehlo")

    def starttls(self) -> None:
        self.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.calls.append("login")
        self.controller.password_seen = password

    def send_message(self, mime) -> None:
        if self.controller.failures:
            self.controller.failures -= 1
            raise self.controller.error
        self.calls.append("send")
        self.sent.append(mime)

    def quit(self) -> None:
        self.calls.append("quit")

    def close(self) -> None:
        self.closed = True
        self.calls.append("close")


class FakeController:
    def __init__(self) -> None:
        self.instances: list[FakeSMTP] = []
        self.failures = 0
        self.error: Exception = smtplib.SMTPException("boom")
        self.sleeps: list[float] = []
        self.password_seen = ""

    def factory(self, host: str, port: int, timeout: float | None = None):
        instance = FakeSMTP(self, host, port, timeout)
        self.instances.append(instance)
        return instance

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def smtp_mailer(controller: FakeController, **overrides) -> SmtpMailer:
    values = dict(
        host="smtp.example.com",
        port=587,
        user="sender@example.com",
        password=PASSWORD,
        sender=SENDER,
        starttls=True,
        smtp_factory=controller.factory,
        sleep=controller.sleep,
        message_id_factory=lambda domain: f"<fixed@example.com>",
    )
    values.update(overrides)
    return SmtpMailer(**values)


class NullMailerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.outbox = self.tmp / "outbox"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_writes_exactly_one_valid_mime_file(self) -> None:
        mailer = NullMailer(self.outbox, sender=SENDER)
        incoming = message()
        incoming.sent_utc = datetime(2026, 11, 17, 16, 5, tzinfo=UTC)
        result = mailer.send(incoming)

        files = list(self.outbox.glob("*.eml"))
        self.assertEqual(len(files), 1)
        self.assertEqual(result.status, "dry_run")
        self.assertTrue(result.ok)
        self.assertEqual(result.path, files[0])
        self.assertEqual(result.attempts, 1)
        self.assertEqual(incoming.status, "dry_run")
        self.assertEqual(incoming.sent_utc, datetime(2026, 11, 17, 16, 5, tzinfo=UTC))

        parsed = email.message_from_bytes(files[0].read_bytes(), policy=email_policy.default)
        self.assertEqual(parsed["From"], SENDER)
        self.assertEqual(parsed["To"], ", ".join(RECIPIENTS))
        self.assertEqual(parsed["Subject"], "[Commodities] Gold -1.4% in 30 min | driver: Fed statement")
        self.assertEqual(parsed["X-Commodities-Kind"], "alert")
        self.assertEqual(parsed["X-Commodities-Dry-Run"], "true")
        self.assertEqual(parsed["X-Commodities-Analysis-Id"], "7")
        self.assertTrue(parsed["Message-ID"])
        self.assertEqual(parsed.get_content_type(), "text/plain")
        self.assertEqual(parsed.get_content_charset(), "utf-8")
        self.assertEqual(parsed.get_content().replace("\r\n", "\n"), incoming.body)

    def test_each_send_writes_one_new_file(self) -> None:
        mailer = NullMailer(self.outbox, sender=SENDER)
        mailer.send(message())
        mailer.send(message())
        mailer.send(message())
        self.assertEqual(len(list(self.outbox.glob("*.eml"))), 3)

    def test_filename_is_deterministic_for_the_same_clock_and_subject(self) -> None:
        when = datetime(2026, 11, 17, 16, 5, tzinfo=UTC)
        first = message()
        first.sent_utc = when
        second = message()
        second.sent_utc = when
        name_one = NullMailer(self.tmp / "one", sender=SENDER).send(first).path.name
        name_two = NullMailer(self.tmp / "two", sender=SENDER).send(second).path.name
        self.assertEqual(name_one, name_two)
        self.assertTrue(name_one.startswith("20261117T160500Z-alert-"))

    def test_never_opens_a_socket(self) -> None:
        with mock.patch("smtplib.SMTP", side_effect=AssertionError("network used")):
            result = NullMailer(self.outbox, sender=SENDER).send(message())
        self.assertEqual(result.status, "dry_run")

    def test_utf8_body_round_trips(self) -> None:
        incoming = message()
        incoming.body = "Gold fell ₹1,200 — a café in Mumbai would notice.\n"
        result = NullMailer(self.outbox, sender=SENDER).send(incoming)
        parsed = email.message_from_bytes(result.path.read_bytes(), policy=email_policy.default)
        self.assertEqual(parsed.get_content().replace("\r\n", "\n"), incoming.body)

    def test_header_injection_is_scrubbed(self) -> None:
        incoming = message(subject="Hello\nBcc: evil@example.com")
        result = NullMailer(self.outbox, sender=SENDER).send(incoming)
        parsed = email.message_from_bytes(result.path.read_bytes(), policy=email_policy.default)
        self.assertNotIn("\n", str(parsed["Subject"]))
        self.assertIsNone(parsed["Bcc"])


class SmtpMailerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.controller = FakeController()

    def test_successful_send_uses_starttls_login_and_quit(self) -> None:
        mailer = smtp_mailer(self.controller)
        incoming = message()
        result = mailer.send(incoming)

        self.assertIsInstance(result, MailResult)
        self.assertEqual(result.status, "sent")
        self.assertTrue(result.ok)
        self.assertEqual(result.attempts, 1)
        self.assertEqual(result.message_id, "<fixed@example.com>")
        self.assertEqual(incoming.status, "sent")
        self.assertIsNotNone(incoming.sent_utc)
        self.assertIsNone(incoming.error)

        self.assertEqual(len(self.controller.instances), 1)
        instance = self.controller.instances[0]
        self.assertEqual(instance.host, "smtp.example.com")
        self.assertEqual(instance.port, 587)
        self.assertEqual(instance.timeout, 30.0)
        self.assertIn("starttls", instance.calls)
        self.assertIn("login", instance.calls)
        self.assertIn("send", instance.calls)
        self.assertIn("quit", instance.calls)
        self.assertEqual(self.controller.password_seen, PASSWORD)

        mime = instance.sent[0]
        self.assertEqual(mime["From"], SENDER)
        self.assertEqual(mime["To"], ", ".join(RECIPIENTS))
        self.assertEqual(mime["X-Commodities-Dry-Run"], "false")
        self.assertEqual(mime.get_content_type(), "text/plain")

    def test_succeeds_on_the_second_attempt(self) -> None:
        self.controller.failures = 1
        result = smtp_mailer(self.controller).send(message())
        self.assertEqual(result.status, "sent")
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(self.controller.instances), 2)
        self.assertEqual(self.controller.sleeps, [1.0])

    def test_fails_after_three_attempts(self) -> None:
        self.controller.failures = 99
        incoming = message()
        result = smtp_mailer(self.controller).send(incoming)
        self.assertEqual(result.status, "failed")
        self.assertFalse(result.ok)
        self.assertEqual(result.attempts, 3)
        self.assertEqual(len(self.controller.instances), 3)
        self.assertEqual(self.controller.sleeps, [1.0, 2.0])
        self.assertEqual(incoming.status, "failed")
        self.assertTrue(incoming.error)
        self.assertIn("boom", incoming.error)

    def test_custom_attempt_count_and_no_starttls(self) -> None:
        self.controller.failures = 99
        result = smtp_mailer(self.controller, attempts=2, starttls=False).send(message())
        self.assertEqual(result.attempts, 2)
        self.assertNotIn("starttls", self.controller.instances[0].calls)
        self.assertEqual(self.controller.sleeps, [1.0])

    def test_password_never_appears_in_result_logs_or_repr(self) -> None:
        self.controller.error = smtplib.SMTPAuthenticationError(
            535, f"bad credentials: password={PASSWORD}".encode("utf-8")
        )
        self.controller.failures = 99
        records: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        mailer = smtp_mailer(self.controller)
        handler = Capture()
        target = logging.getLogger("commodities.mail.smtp")
        target.addHandler(handler)
        old_level = target.level
        target.setLevel(logging.DEBUG)
        try:
            result = mailer.send(message())
        finally:
            target.removeHandler(handler)
            target.setLevel(old_level)

        self.assertEqual(result.status, "failed")
        self.assertNotIn(PASSWORD, result.error)
        self.assertIn("***", result.error)
        self.assertNotIn(PASSWORD, repr(mailer))
        rendered = "\n".join(record.getMessage() for record in records)
        self.assertNotIn(PASSWORD, rendered)
        self.assertIn("smtp send attempt", rendered)

    def test_header_injection_is_scrubbed(self) -> None:
        mime = smtp_mailer(self.controller).build_mime(
            message(subject="Hello\nBcc: evil@example.com\r\nX-Evil: 1"),
            sent_utc=datetime(2026, 11, 17, 16, 5, tzinfo=UTC),
        )
        self.assertNotIn("\n", str(mime["Subject"]))
        self.assertIsNone(mime["Bcc"])
        self.assertIsNone(mime["X-Evil"])

    def test_invalid_recipient_fails_before_connecting(self) -> None:
        incoming = message()
        incoming.recipients = ("victim@example.com\nBcc: evil@example.com",)
        with self.assertRaises(MailerError):
            smtp_mailer(self.controller).send(incoming)
        self.assertEqual(self.controller.instances, [])

    def test_missing_sender_is_refused(self) -> None:
        incoming = message()
        incoming.sender = ""
        with self.assertRaises(MailerError):
            smtp_mailer(self.controller, sender="").send(incoming)

    def test_quit_failure_does_not_turn_a_send_into_a_failure(self) -> None:
        class QuitFails(FakeSMTP):
            def quit(self) -> None:
                raise smtplib.SMTPServerDisconnected("already gone")

        self.controller.factory = lambda host, port, timeout=None: QuitFails(  # type: ignore[assignment]
            self.controller, host, port, timeout
        )
        mailer = smtp_mailer(self.controller)
        result = mailer.send(message())
        self.assertEqual(result.status, "sent")


class BuildMailerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        data = support.base_config()
        data["mail"] = {"provider": "smtp", "smtp": {}, "imap": {}}
        self.config = load_config(support.write_config(self.tmp, data))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_provider_module_reexports_the_new_transports(self) -> None:
        from commodities.providers import mail as provider_mail

        self.assertIs(provider_mail.NullMailer, NullMailer)
        self.assertIs(provider_mail.SmtpMailer, SmtpMailer)
        from commodities.providers import build_mailer as package_build_mailer

        self.assertTrue(callable(package_build_mailer))

    def test_dry_run_always_returns_null_mailer(self) -> None:
        mailer = build_mailer(self.config, dry_run=True)
        self.assertIsInstance(mailer, NullMailer)
        self.assertIsInstance(mailer, Mailer)
        self.assertEqual(mailer.outbox_dir, self.config.paths.outbox_dir)

    def test_provider_null_returns_null_mailer(self) -> None:
        data = support.base_config()
        data["mail"] = {"provider": "null", "smtp": {}, "imap": {}}
        config = load_config(support.write_config(self.tmp, data))
        self.assertIsInstance(build_mailer(config, dry_run=False), NullMailer)

    def test_smtp_with_environment_returns_smtp_mailer_without_connecting(self) -> None:
        env = {"GMAIL_USER": "sender@example.com", "GMAIL_APP_PASSWORD": PASSWORD}
        with mock.patch.dict(os.environ, env):
            mailer = build_mailer(self.config, dry_run=False)
        self.assertIsInstance(mailer, SmtpMailer)
        assert isinstance(mailer, SmtpMailer)
        self.assertEqual(mailer.host, "smtp.gmail.com")
        self.assertEqual(mailer.port, 587)
        self.assertTrue(mailer.starttls)
        self.assertNotIn(PASSWORD, repr(mailer))

    def test_smtp_uses_the_configured_sender_and_not_the_login(self) -> None:
        env = {
            "GMAIL_USER": "different-login@example.com",
            "GMAIL_APP_PASSWORD": PASSWORD,
        }
        with mock.patch.dict(os.environ, env):
            mailer = build_mailer(self.config, dry_run=False)
        self.assertIsInstance(mailer, SmtpMailer)
        assert isinstance(mailer, SmtpMailer)
        self.assertEqual(mailer.user, env["GMAIL_USER"])
        self.assertEqual(mailer.sender, self.config.recipients.sender)
        self.assertNotEqual(mailer.sender, env["GMAIL_USER"])

        # GMAIL_USER is only the SMTP login.  When a message has no sender of
        # its own, From is the configured recipients.sender.
        incoming = message()
        incoming.sender = ""
        mime = mailer.build_mime(
            incoming, sent_utc=datetime(2026, 11, 17, 16, 5, tzinfo=UTC)
        )
        self.assertEqual(mime["From"], self.config.recipients.sender)

    def test_smtp_missing_environment_names_the_variable_not_a_value(self) -> None:
        env = {"GMAIL_USER": "", "GMAIL_APP_PASSWORD": ""}
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(MailerError) as caught:
                build_mailer(self.config, dry_run=False)
        text = str(caught.exception)
        self.assertIn("GMAIL_USER", text)
        self.assertIn("GMAIL_APP_PASSWORD", text)
        self.assertNotIn(PASSWORD, text)


if __name__ == "__main__":
    unittest.main()
