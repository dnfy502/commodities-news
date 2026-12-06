"""Doctor in live mode: a directory write probe must never be a DB open."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import _support as support

PINNED_NOW = "2026-11-17T10:30:00+05:30"


class DoctorLiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "demo.db"
        self.outbox = self.tmp / "demo-outbox"
        self.env = support.clean_env()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, *args: str) -> support.subprocess.CompletedProcess[str]:
        return support.run_cli(*args, cwd=self.tmp, env=self.env)

    def _seed_demo(self) -> Path:
        result = self._run(
            "demo",
            "--db",
            str(self.db_path),
            "--outbox",
            str(self.outbox),
            "--now",
            PINNED_NOW,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return self.tmp / "demo-work" / "config" / "config.yaml"

    def _outbox_line(self, output: str) -> str:
        for line in output.splitlines():
            if line.strip().startswith("outbox"):
                return line
        self.fail(f"doctor did not report the outbox: {output}")

    def test_live_doctor_against_seeded_demo_db(self) -> None:
        config_path = self._seed_demo()
        result = self._run(
            "doctor",
            "--config",
            str(config_path),
            "--db",
            str(self.db_path),
        )
        output = result.stdout + result.stderr

        self.assertEqual(result.returncode, 0, output)
        self.assertNotIn("Traceback", output)
        self.assertNotIn("OperationalError", output)
        self.assertIn("result: OK", output)
        self.assertIn("schema v5", output)

        outbox_line = self._outbox_line(result.stdout)
        self.assertIn(str(self.outbox), outbox_line)
        self.assertIn("ok", outbox_line)
        self.assertIn("writable", outbox_line)

    def test_dry_run_doctor_against_seeded_demo_db(self) -> None:
        config_path = self._seed_demo()
        result = self._run(
            "doctor",
            "--dry-run",
            "--config",
            str(config_path),
            "--db",
            str(self.db_path),
        )
        output = result.stdout + result.stderr

        self.assertEqual(result.returncode, 0, output)
        self.assertIn("result: OK", output)
        self.assertIn("writable", self._outbox_line(result.stdout))


if __name__ == "__main__":
    unittest.main()
