"""Fixture-driven end-to-end heartbeat render (NullMailer, no network)."""

from __future__ import annotations

import email
import tempfile
import unittest
from pathlib import Path

import test_brief_common as kit

from commodities.jobs.heartbeat import run_heartbeat
from commodities.mail.templates import FOOTER, MAX_WIDTH


class FixtureHeartbeatTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.config = kit.load_test_config(self.tmp)
        self.conn = kit.make_db(self.tmp)
        self.seed = kit.read_seed("heartbeat_seed.json")
        kit.load_heartbeat_seed(self.conn, self.seed)
        self.now = kit.parse_utc(self.seed["now"])
        self.result = run_heartbeat(self.config, self.conn, now=self.now)
        self.body = self.conn.execute(
            "SELECT body FROM emails WHERE id = ?", (self.result.email_id,)
        ).fetchone()["body"]

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_seed_produces_one_readable_health_email(self) -> None:
        self.assertEqual(self.result.status, "dry_run")
        self.assertEqual(self.result.subject, "[Health]")
        files = sorted(self.config.paths.outbox_dir.glob("*.eml"))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].parent, self.config.paths.outbox_dir)

        parsed = email.message_from_bytes(files[0].read_bytes(), policy=email.policy.default)
        self.assertEqual(parsed["Subject"], "[Health]")
        self.assertEqual(parsed["From"], kit.SENDER)
        self.assertIn(kit.READERS[0], parsed["To"])
        self.assertIn(kit.READERS[1], parsed["To"])
        self.assertEqual(parsed["X-Commodities-Kind"], "health")
        mime_body = parsed.get_body(preferencelist=("plain",)).get_content()
        self.assertIn("HEALTH CHECK", mime_body)
        self.assertIn(FOOTER, mime_body)
        html_body = parsed.get_body(preferencelist=("html",)).get_content()
        self.assertIn("HEALTH CHECK", html_body)
        self.assertIn(FOOTER, html_body)

    def test_problem_sections_come_before_the_all_clear_notes(self) -> None:
        flat = " ".join(self.body.split())
        self.assertIn("STALE FEEDS", self.body)
        self.assertIn("stale_wire", self.body)
        self.assertIn("PRICES STOPPED", self.body)
        self.assertIn("Silver", self.body)
        self.assertIn("SEND FAILURES", self.body)
        self.assertIn("[Commodities] Silver -1.5%", flat)
        self.assertIn("NOTES", self.body)
        self.assertIn("cycle run failed", flat)
        self.assertIn("LLM spend has reached or exceeded the daily cap", flat)
        self.assertIn("$12.00 of $5.00 CAP REACHED", flat)
        self.assertIn("Last email: brief '[Brief] Morning 18 Nov'", flat)
        self.assertLess(self.body.index("STALE FEEDS"), self.body.index("NOTES"))
        self.assertLess(self.body.index("PRICES STOPPED"), self.body.index("NOTES"))
        self.assertLess(self.body.index("SEND FAILURES"), self.body.index("NOTES"))

    def test_failure_text_does_not_leak_secrets(self) -> None:
        self.assertNotIn("hunter2", self.body)
        self.assertNotIn("abc123", self.body)
        self.assertIn("***", self.body)

    def test_body_is_phone_readable(self) -> None:
        for line in self.body.splitlines():
            if line == FOOTER:
                continue
            self.assertLessEqual(len(line), MAX_WIDTH, line)

    def test_second_run_at_the_same_instant_is_suppressed(self) -> None:
        second = run_heartbeat(self.config, self.conn, now=self.now)
        self.assertEqual(second.status, "suppressed")
        self.assertIn("already sent", second.reason)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM emails WHERE kind='health'"
            ).fetchone()[0],
            1,
        )


if __name__ == "__main__":
    unittest.main()
