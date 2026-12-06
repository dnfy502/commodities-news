from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import _support as support


class CliSmokeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.config_path = support.write_config(self.tmp)

        # A cycle config with every network source disabled.  The pinned clock
        # is before the MCX open, and prices fall back to the CSV provider, so
        # this test never opens a socket even if the clock or session changes.
        job_data = support.config_dict()
        job_data["feeds"][0]["enabled"] = False
        job_data["prices"] = {
            "provider": "csv",
            "fixtures_dir": str(support.ROOT / "fixtures" / "prices"),
            "initial_lookback_days": 30,
            "overlap_minutes": 60,
        }
        self.job_config = support.write_config(self.tmp / "job", job_data)

        self.db_path = self.tmp / "var" / "test.db"
        self.env = support.clean_env({"ANTHROPIC_API_KEY": "super-secret-value-that-must-never-print"})

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, *args: str, env: dict[str, str] | None = None):
        return support.run_cli(*args, cwd=self.tmp, env=env or self.env)

    def _init(self):
        result = self._run("init-db", "--config", str(self.config_path))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_help(self) -> None:
        result = self._run("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        for command in (
            "init-db",
            "doctor",
            "cycle",
            "brief",
            "heartbeat",
            "replay",
            "backup",
            "kite-login",
            "demo",
            "eval",
        ):
            self.assertIn(command, result.stdout)
        self.assertIn("--dry-run", result.stdout)
        self.assertIn("--live", result.stdout)

    def test_init_db_creates_schema_and_is_idempotent(self) -> None:
        self._init()
        self.assertTrue(self.db_path.is_file())
        result = self._run("init-db", "--config", str(self.config_path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("schema v5", result.stdout)
        self.assertIn("journal=wal", result.stdout)
        connection = sqlite3.connect(self.db_path)
        try:
            version = connection.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(version, "5")

    def test_init_db_with_db_only_works_without_config(self) -> None:
        target = self.tmp / "standalone.db"
        with tempfile.TemporaryDirectory() as empty:
            env = support.clean_env({"COMMODITIES_CONFIG": str(Path(empty) / "missing.yaml")})
            result = support.run_cli("init-db", "--db", str(target), cwd=Path(empty), env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("config not loaded", result.stderr)
        self.assertTrue(target.is_file())

    def test_doctor_dry_run_reports_checks_without_secret_values(self) -> None:
        self._init()
        data = support.config_dict()
        data["llm"]["provider"] = "anthropic"
        data["llm"]["base_url"] = "https://api.anthropic.com"
        doctor_config = support.write_config(self.tmp, data)
        result = self._run("doctor", "--dry-run", "--config", str(doctor_config))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        output = result.stdout + result.stderr
        self.assertIn("ANTHROPIC_API_KEY", output)
        self.assertIn("set", output)
        self.assertNotIn("super-secret-value-that-must-never-print", output)
        self.assertIn("network", output)
        self.assertIn("1 enabled / 1 configured", output)
        self.assertIn("schema v5", output)
        self.assertIn("outbox", output)
        self.assertIn("kite token", output)

    def test_doctor_fails_when_database_is_missing(self) -> None:
        fresh = self.tmp / "fresh"
        config = support.write_config(fresh)
        result = support.run_cli("doctor", "--dry-run", "--config", str(config), cwd=fresh)
        self.assertEqual(result.returncode, 1)
        self.assertIn("does not exist", result.stdout)

    def test_cycle_dry_run_writes_one_ok_run_log(self) -> None:
        self._init()
        result = self._run(
            "cycle",
            "--dry-run",
            "--config",
            str(self.job_config),
            "--db",
            str(self.db_path),
            "--now",
            "2026-11-18T03:19:00Z",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("cycle ok", result.stdout)
        self.assertIn("dry-run", result.stdout)
        self.assertIn("8 steps", result.stdout)
        self.assertIn("skipped", result.stdout)

        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        try:
            rows = connection.execute("SELECT * FROM run_log").fetchall()
        finally:
            connection.close()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["component"], "cycle")
        self.assertEqual(row["ok"], 1)
        self.assertEqual(row["started_utc"], "2026-11-18T03:19:00Z")
        self.assertEqual(row["finished_utc"], "2026-11-18T03:19:00Z")
        detail = json.loads(row["detail"])
        self.assertTrue(detail["dry_run"])
        self.assertEqual(detail["step_count"], 8)
        self.assertEqual(len(detail["steps"]), 8)
        self.assertTrue(all(step["status"] == "skipped" for step in detail["steps"]))

    def test_global_dry_run_flag_before_subcommand(self) -> None:
        self._init()
        result = self._run(
            "--dry-run",
            "cycle",
            "--config",
            str(self.job_config),
            "--db",
            str(self.db_path),
            "--now",
            "2026-11-18T03:19:00Z",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("dry-run", result.stdout)

    def test_live_and_dry_run_together_exit_2(self) -> None:
        result = self._run("brief", "--kind", "morning", "--dry-run", "--live")
        self.assertEqual(result.returncode, 2)
        self.assertIn("mutually exclusive", result.stderr)

    def test_replay_help_and_missing_analysis(self) -> None:
        result = self._run("replay", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("context pack", result.stdout)
        self._init()
        result = self._run(
            "replay",
            "42",
            "--dry-run",
            "--config",
            str(self.job_config),
            "--db",
            str(self.db_path),
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("analysis 42 not found", result.stderr)

    def test_config_error_exits_2(self) -> None:
        result = self._run("cycle", "--config", str(self.tmp / "missing.yaml"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("config file not found", result.stderr)

    def test_invalid_now_exits_2(self) -> None:
        result = self._run("cycle", "--config", str(self.config_path), "--now", "not-a-date")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--now", result.stderr)

    def test_doctor_does_not_require_any_secret(self) -> None:
        self._init()
        env = support.clean_env()
        result = self._run("doctor", "--dry-run", "--config", str(self.config_path), env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("result: OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
