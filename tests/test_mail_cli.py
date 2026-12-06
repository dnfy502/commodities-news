from __future__ import annotations

import email
import subprocess
import sys
import tempfile
import unittest
from email import policy as email_policy
from pathlib import Path

import _support as support

from commodities.config import load_config

SECRET = "gmail-app-password-that-must-never-print"


def run_mail(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "commodities.mail", *args],
        cwd=str(support.ROOT),
        env=env or support.clean_env(),
        capture_output=True,
        text=True,
        timeout=90,
    )


class PreviewCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.outbox = self.tmp / "outbox"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_preview_alert_writes_one_eml_and_prints_body(self) -> None:
        result = run_mail(
            "--preview",
            "alert",
            "--fixture",
            "--outbox",
            str(self.outbox),
            "--now",
            "2026-11-17T16:05:00Z",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("MOVE\n- Gold -1.4% (30 min to 22:05 IST).", result.stdout)
        self.assertIn("LIKELY DRIVER", result.stdout)
        self.assertIn("Automated summary of public sources; not advice.", result.stdout)
        files = list(self.outbox.glob("*.eml"))
        self.assertEqual(len(files), 1)
        self.assertIn(str(files[0]), result.stderr)

        parsed = email.message_from_bytes(files[0].read_bytes(), policy=email_policy.default)
        configured = load_config(support.ROOT / "config" / "config.yaml", load_env=False)
        self.assertEqual(parsed["From"], configured.recipients.sender)
        self.assertEqual(
            parsed["To"],
            ", ".join(configured.recipients.to),
        )
        self.assertEqual(parsed["Subject"], "[Commodities] Gold -1.4% in 30 min | driver: Fed statement")
        self.assertEqual(parsed.get_content_type(), "multipart/alternative")
        text_part = parsed.get_body(preferencelist=("plain",))
        html_part = parsed.get_body(preferencelist=("html",))
        self.assertIsNotNone(text_part)
        self.assertIsNotNone(html_part)
        self.assertIn("MOVE", text_part.get_content())
        self.assertIn("COMMODITIES BRIEFING", html_part.get_content())

    def test_preview_brief_and_health(self) -> None:
        for kind, now, needle in (
            ("brief", "2026-11-17T03:00:00Z", "MOVES SINCE LAST BRIEF"),
            ("health", "2026-11-18T03:30:00Z", "HEALTH CHECK"),
        ):
            with self.subTest(kind=kind):
                target = self.outbox / kind
                result = run_mail(
                    "--preview", kind, "--fixture", "--outbox", str(target), "--now", now
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(needle, result.stdout)
                self.assertEqual(len(list(target.glob("*.eml"))), 1)

    def test_preview_requires_fixture(self) -> None:
        result = run_mail("--preview", "alert", "--outbox", str(self.outbox))
        self.assertEqual(result.returncode, 2)
        self.assertIn("--fixture", result.stderr)
        self.assertFalse(self.outbox.exists())


class SendTestCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_send_test_without_confirm_refuses_and_does_not_print_secret(self) -> None:
        env = support.clean_env(
            {"GMAIL_USER": "sender@example.com", "GMAIL_APP_PASSWORD": SECRET}
        )
        result = run_mail("--send-test", "--to", "reader@example.com", env=env)
        self.assertEqual(result.returncode, 2)
        self.assertIn("send-test plan", result.stdout)
        self.assertIn("smtp.gmail.com:587", result.stdout)
        self.assertIn("auth: GMAIL_USER=set, GMAIL_APP_PASSWORD=set", result.stdout)
        self.assertIn("--confirm", result.stderr)
        self.assertNotIn(SECRET, result.stdout)
        self.assertNotIn(SECRET, result.stderr)

    def test_send_test_with_confirm_but_missing_environment_refuses(self) -> None:
        result = run_mail(
            "--send-test",
            "--to",
            "reader@example.com",
            "--confirm",
            env=support.clean_env(),
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("GMAIL_APP_PASSWORD", result.stderr)
        self.assertIn("not configured", result.stderr)

    def test_send_test_needs_a_recipient(self) -> None:
        result = run_mail("--send-test", env=support.clean_env())
        self.assertEqual(result.returncode, 2)
        self.assertIn("--to", result.stderr)

    def test_send_test_rejects_an_injected_recipient(self) -> None:
        result = run_mail(
            "--send-test",
            "--to",
            "reader@example.com\nBcc: evil@example.com",
            env=support.clean_env(),
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("invalid recipient", result.stderr)


if __name__ == "__main__":
    unittest.main()
