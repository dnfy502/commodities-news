"""CLI tests for ``python -m commodities.pollers`` (offline, no secrets)."""

from __future__ import annotations

import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import _support as support


def run_pollers(*args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = support.clean_env(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "commodities.pollers", *args],
        cwd=str(support.ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )


class PollersCliTests(unittest.TestCase):
    def test_list_shows_all_five_with_status(self):
        result = run_pollers("--list")
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in (
            "eia_weekly_petroleum",
            "cftc_cot",
            "fred_release_calendar",
            "lme_stocks",
            "comex_registered_stocks",
        ):
            self.assertIn(name, result.stdout)
        self.assertIn("blocked", result.stdout)
        self.assertIn("Cloudflare", result.stdout)
        self.assertIn("CME", result.stdout)
        self.assertIn("America/New_York", result.stdout)
        self.assertIn("IST", result.stdout)
        self.assertIn("canonical window used", result.stdout)

    def test_eia_fixture_uses_temp_db_and_reports_value(self):
        result = run_pollers("--poll", "eia", "--fixture")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("414417", result.stdout)
        match = re.search(r"^database: (.+)$", result.stdout, re.MULTILINE)
        self.assertIsNotNone(match)
        db_path = Path(match.group(1).strip())
        self.assertTrue(db_path.is_file(), db_path)
        connection = sqlite3.connect(db_path)
        try:
            count = connection.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
            row = connection.execute(
                "SELECT as_of_utc, value, unit, source, published_utc FROM observations ORDER BY as_of_utc DESC LIMIT 1"
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(count, 3)
        self.assertEqual(row[0], "2026-11-06T00:00:00Z")
        self.assertEqual(row[1], 414417.0)
        self.assertEqual(row[2], "MBBL")
        self.assertEqual(row[3], "eia")
        self.assertIsNotNone(row[4])

    def test_fixture_with_db_override_writes_there(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "polls.db"
            result = run_pollers("--poll", "eia", "--fixture", "--db", str(db_path))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(db_path.is_file())
            connection = sqlite3.connect(db_path)
            try:
                count = connection.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
            finally:
                connection.close()
            self.assertEqual(count, 3)

    def test_dry_run_fixture_writes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "polls.db"
            result = run_pollers("--poll", "eia", "--fixture", "--db", str(db_path), "--dry-run")
            self.assertEqual(result.returncode, 0, result.stderr)
            connection = sqlite3.connect(db_path)
            try:
                count = connection.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
            finally:
                connection.close()
            self.assertEqual(count, 0)
            self.assertIn("dry-run", result.stdout)

    def test_fred_fixture_writes_events(self):
        result = run_pollers("--poll", "fred", "--fixture")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("events=8", result.stdout)
        self.assertIn("fred_release", result.stdout)

    def test_cme_fixture_reports_blocked(self):
        result = run_pollers("--poll", "cme", "--fixture")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("blocked", result.stdout)
        self.assertIn("CME anti-scraping", result.stdout)

    def test_live_without_key_is_a_clear_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "live.db"
            result = run_pollers("--poll", "eia", "--live", "--db", str(db_path))
        self.assertEqual(result.returncode, 2)
        self.assertIn("EIA_API_KEY is not set", result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_due_uses_config_and_reports_every_poller(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "due.db"
            result = run_pollers("--due", "--now", "2026-11-18T15:30:00Z", "--db", str(db_path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("summary: 5 configured", result.stdout)
        self.assertIn("disabled in config", result.stdout)
        self.assertIn("now: 2026-11-18T15:30:00Z", result.stdout)

    def test_unknown_poller_is_rejected(self):
        result = run_pollers("--poll", "nope", "--fixture")
        self.assertEqual(result.returncode, 2)
        self.assertIn("unknown poller", result.stderr)

    def test_poll_without_mode_is_rejected(self):
        result = run_pollers("--poll", "eia")
        self.assertEqual(result.returncode, 2)
        self.assertIn("needs --fixture", result.stderr)

    def test_bad_now_is_rejected(self):
        result = run_pollers("--due", "--now", "not-a-date")
        self.assertEqual(result.returncode, 2)
        self.assertIn("not valid ISO 8601", result.stderr)


if __name__ == "__main__":
    unittest.main()
