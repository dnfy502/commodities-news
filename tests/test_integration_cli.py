"""CLI integration: demo, replay, brief, heartbeat, backup and doctor offline."""

from __future__ import annotations

import email
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import _support as support

PINNED_NOW = "2026-11-17T10:30:00+05:30"


class CliIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "demo.db"
        self.outbox = self.tmp / "demo-outbox"
        self.replay_outbox = self.tmp / "replay-outbox"
        self.env = support.clean_env()

        data = support.config_dict()
        data["feeds"][0]["enabled"] = False
        data["llm"]["provider"] = "stub"
        data["mail"]["provider"] = "null"
        data["prices"] = {
            "provider": "csv",
            "fixtures_dir": str(support.ROOT / "fixtures" / "prices"),
        }
        data["paths"]["outbox_dir"] = str(self.replay_outbox)
        data["paths"]["log_dir"] = str(self.tmp / "log")
        self.config_path = support.write_config(self.tmp / "job", data)

        key_data = support.config_dict()
        key_data["feeds"][0]["enabled"] = False
        key_data["llm"] = {
            "provider": "opencode_go",
            "base_url": "https://opencode.ai/inference/go",
            "model_analyst": key_data["models"]["analyst"],
            "model_verifier": key_data["models"]["verifier"],
        }
        key_data["mail"]["provider"] = "null"
        key_data["paths"]["outbox_dir"] = str(self.replay_outbox)
        key_data["paths"]["log_dir"] = str(self.tmp / "log")
        self.key_config = support.write_config(self.tmp / "key", key_data)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, *args: str) -> support.subprocess.CompletedProcess[str]:
        return support.run_cli(*args, cwd=self.tmp, env=self.env)

    def _demo(self) -> support.subprocess.CompletedProcess[str]:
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
        return result

    def test_demo_then_every_offline_command(self) -> None:
        demo = self._demo()
        self.assertIn("1 alert, 1 brief, 1 health", demo.stdout)
        eml_files = sorted(self.outbox.glob("*.eml"))
        self.assertGreaterEqual(len(eml_files), 3)

        alert_bodies = []
        alert_bodies.extend(
            path.read_text(encoding="utf-8", errors="replace")
            for path in eml_files
            if "-alert-" in path.name
        )
        self.assertTrue(alert_bodies, [path.name for path in eml_files])
        self.assertTrue(any("MOVE" in body for body in alert_bodies))
        self.assertTrue(any("LIKELY DRIVER" in body for body in alert_bodies))
        self.assertTrue(any("Automated summary of public sources" in body for body in alert_bodies))

        # replay: current stub clients, outbox copy, never a send
        replay = self._run(
            "replay",
            "1",
            "--dry-run",
            "--config",
            str(self.config_path),
            "--db",
            str(self.db_path),
        )
        self.assertEqual(replay.returncode, 0, replay.stdout + replay.stderr)
        self.assertIn("not sent", replay.stdout)
        self.assertTrue(list(self.replay_outbox.glob("*-alert-*.eml")))

        brief = self._run(
            "brief",
            "--kind",
            "morning",
            "--dry-run",
            "--config",
            str(self.config_path),
            "--db",
            str(self.db_path),
        )
        self.assertEqual(brief.returncode, 0, brief.stdout + brief.stderr)
        self.assertIn("brief morning:", brief.stdout)

        heartbeat = self._run(
            "heartbeat",
            "--dry-run",
            "--config",
            str(self.config_path),
            "--db",
            str(self.db_path),
        )
        self.assertEqual(heartbeat.returncode, 0, heartbeat.stdout + heartbeat.stderr)
        self.assertIn("heartbeat:", heartbeat.stdout)

        backups = self.tmp / "backups"
        backup = self._run(
            "backup",
            "--db",
            str(self.db_path),
            "--backup-dir",
            str(backups),
        )
        self.assertEqual(backup.returncode, 0, backup.stdout + backup.stderr)
        copies = list(backups.glob("commodities-*.db"))
        self.assertEqual(len(copies), 1)
        connection = sqlite3.connect(copies[0])
        try:
            self.assertEqual(
                connection.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )
        finally:
            connection.close()

        doctor = self._run(
            "doctor",
            "--dry-run",
            "--config",
            str(self.config_path),
            "--db",
            str(self.db_path),
        )
        self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)
        self.assertIn("result: OK", doctor.stdout)
        self.assertIn("schema v5", doctor.stdout)

    def test_replay_show_requests_prints_the_stored_audit(self) -> None:
        self._demo()
        result = self._run(
            "replay",
            "1",
            "--show-requests",
            "--config",
            str(self.config_path),
            "--db",
            str(self.db_path),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('"attempts"', result.stdout)
        self.assertIn('"system"', result.stdout)
        self.assertIn('"user"', result.stdout)
        self.assertIn('"response_sha256"', result.stdout)
        self.assertIn('"role": "analyst"', result.stdout)
        self.assertFalse(list(self.replay_outbox.glob("*.eml")))

    def test_replay_with_no_key_fails_and_writes_no_email(self) -> None:
        self._demo()
        before = {path.name for path in self.replay_outbox.glob("*.eml")}
        result = self._run(
            "replay",
            "1",
            "--dry-run",
            "--config",
            str(self.key_config),
            "--db",
            str(self.db_path),
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("OPENCODE_API_KEY", result.stderr)
        self.assertIn("No .eml was written", result.stderr)
        after = {path.name for path in self.replay_outbox.glob("*.eml")}
        self.assertEqual(after, before)

    def test_replay_refuses_a_model_change_without_the_override(self) -> None:
        self._demo()
        data = support.config_dict()
        data["feeds"][0]["enabled"] = False
        data["llm"]["provider"] = "stub"
        data["mail"]["provider"] = "null"
        data["models"] = {"analyst": "changed-analyst", "verifier": "changed-verifier"}
        data["paths"]["outbox_dir"] = str(self.replay_outbox)
        data["paths"]["log_dir"] = str(self.tmp / "log")
        changed = support.write_config(self.tmp / "changed", data)

        before = {path.name for path in self.replay_outbox.glob("*.eml")}
        refused = self._run(
            "replay",
            "1",
            "--config",
            str(changed),
            "--db",
            str(self.db_path),
        )
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("MODEL CHANGED", refused.stderr)
        self.assertEqual({path.name for path in self.replay_outbox.glob("*.eml")}, before)

        allowed = self._run(
            "replay",
            "1",
            "--allow-model-change",
            "--config",
            str(changed),
            "--db",
            str(self.db_path),
        )
        self.assertEqual(allowed.returncode, 0, allowed.stdout + allowed.stderr)
        self.assertIn("MODEL CHANGED", allowed.stderr)
        self.assertGreater(len(list(self.replay_outbox.glob("*.eml"))), len(before))

    def test_replay_labels_a_verifier_rejected_fallback(self) -> None:
        self._demo()
        outcome = SimpleNamespace(
            ok=False,
            verdict="fail",
            fallback_used=True,
            failure_kind="verifier_rejected",
            failure_reason="Verifier rejected the draft: claim — unsupported",
            bullets=(),
            draft=SimpleNamespace(unknowns=()),
        )
        from commodities import cli

        with mock.patch("commodities.providers.build_llm_clients", return_value=(object(), object())), mock.patch(
            "commodities.llm.run_analysis", return_value=outcome
        ):
            code = cli.main(
                [
                    "replay",
                    "1",
                    "--config",
                    str(self.config_path),
                    "--db",
                    str(self.db_path),
                ]
            )
        self.assertEqual(code, 0)
        files = sorted(self.replay_outbox.glob("*-alert-*.eml"))
        self.assertEqual(len(files), 1)
        message = email.message_from_bytes(files[0].read_bytes(), policy=email.policy.default)
        self.assertIn("driver: unclear", str(message.get("Subject")))
        body = message.get_body(preferencelist=("plain",)).get_content()
        self.assertIn("No supported driver was found", body)
        self.assertNotIn("LIKELY DRIVER", body)

    def test_doctor_missing_opencode_key_is_a_warning_not_a_crash(self) -> None:
        self._demo()
        result = self._run(
            "doctor",
            "--dry-run",
            "--config",
            str(self.key_config),
            "--db",
            str(self.db_path),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        output = result.stdout + result.stderr
        self.assertIn("OPENCODE_API_KEY", output)
        self.assertIn("MISSING", output)
        self.assertIn("result: OK", output)
        self.assertIn("warning", output)

    def test_demo_subject_is_short_and_health_counts_seeded_feeds(self) -> None:
        self._demo()
        alert_subject = ""
        alert_body = ""
        health_body = ""
        for path in sorted(self.outbox.glob("*.eml")):
            message = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
            if message.get("X-Commodities-Kind") == "alert":
                alert_subject = str(message.get("Subject") or "")
                alert_body = message.get_body(preferencelist=("plain",)).get_content()
            elif message.get("X-Commodities-Kind") == "health":
                health_body = message.get_body(preferencelist=("plain",)).get_content()

        self.assertLessEqual(len(alert_subject), 78)
        self.assertNotIn("\n", alert_subject)
        self.assertNotIn("\r", alert_subject)
        self.assertNotIn('"', alert_subject)
        self.assertTrue(alert_subject.startswith("[Commodities] Gold +0.9% in 25 min | driver: "))
        self.assertIn("dollar firms", alert_subject)
        # The demo trigger is a rise, so its own seeded story must agree.
        flat_body = " ".join(alert_body.split())
        self.assertIn("Gold rises as the dollar firms", flat_body)
        self.assertIn("Silver rises alongside gold", flat_body)
        self.assertNotIn("Gold slips", flat_body)
        self.assertNotIn("Silver follows gold lower", flat_body)
        self.assertIn("Feeds: 2 enabled, 2 alive", health_body)
        self.assertNotIn("Feeds: 0 enabled", health_body)

    def test_demo_is_deterministic_for_the_same_clock(self) -> None:
        self._demo()
        names = sorted(path.name for path in self.outbox.glob("*.eml"))
        subjects = []
        for path in sorted(self.outbox.glob("*.eml")):
            head = path.read_text(encoding="utf-8", errors="replace")
            for line in head.splitlines():
                if line.lower().startswith("subject:"):
                    subjects.append(line)
                    break
        self.assertEqual(len(names), 3)
        self.assertTrue(any("[Commodities] Gold" in subject for subject in subjects))
        self.assertTrue(any("[Brief] Morning 17 Nov" in subject for subject in subjects))
        self.assertTrue(any("[Health]" in subject for subject in subjects))

    def _eval(self, *args: str) -> support.subprocess.CompletedProcess[str]:
        return self._run(
            "eval",
            *args,
            "--config",
            str(self.config_path),
            "--db",
            str(self.db_path),
            "--now",
            PINNED_NOW,
        )

    def test_pollers_due_and_event_only_are_quiet_off_window(self) -> None:
        self._demo()
        pollers = self._run(
            "pollers",
            "--due",
            "--live",
            "--config",
            str(self.config_path),
            "--db",
            str(self.db_path),
            "--now",
            PINNED_NOW,
        )
        self.assertEqual(pollers.returncode, 0, pollers.stdout + pollers.stderr)
        self.assertIn("pollers:", pollers.stdout)

        before = sqlite3.connect(self.db_path).execute(
            "SELECT COUNT(*) FROM emails"
        ).fetchone()[0]
        event = self._run(
            "cycle",
            "--event-only",
            "--live",
            "--config",
            str(self.config_path),
            "--db",
            str(self.db_path),
            "--now",
            PINNED_NOW,
        )
        self.assertEqual(event.returncode, 0, event.stdout + event.stderr)
        after = sqlite3.connect(self.db_path).execute(
            "SELECT COUNT(*) FROM emails"
        ).fetchone()[0]
        self.assertEqual(after, before)

    def test_eval_defaults_to_the_report_mode(self) -> None:
        self._demo()
        result = self._eval("--days", "14")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("# Commodities evaluation report", result.stdout)

    def test_eval_explicit_report_mode(self) -> None:
        self._demo()
        result = self._eval("report", "--days", "14")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("# Commodities evaluation report", result.stdout)

    def test_eval_bakeoff_json(self) -> None:
        self._demo()
        result = self._eval("bakeoff", "--days", "14", "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertGreater(payload["moves_sample"], 0)
        self.assertIn(
            "synthetic_wire", [feed["feed"] for feed in payload["feeds"]]
        )

    def test_eval_missing_database_exits_2(self) -> None:
        absent = self.tmp / "absent.db"
        result = self._run(
            "eval",
            "report",
            "--config",
            str(self.config_path),
            "--db",
            str(absent),
            "--days",
            "14",
        )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("database not found", result.stderr)

    def test_eval_report_leaves_the_database_byte_identical(self) -> None:
        self._demo()
        before = hashlib.sha256(self.db_path.read_bytes()).hexdigest()
        result = self._eval("report", "--days", "14")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        after = hashlib.sha256(self.db_path.read_bytes()).hexdigest()
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
