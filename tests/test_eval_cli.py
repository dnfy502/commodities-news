"""CLI behaviour: rc=0 reports, rc=2 for missing/uninitialized databases."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import test_eval_support as kit


class EvalCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_missing_database_exits_2(self) -> None:
        completed = kit.run_eval_cli(
            "report", "--db", str(self.tmp / "absent.db"), "--days", "14"
        )
        self.assertEqual(completed.returncode, 2)
        self.assertIn("database not found", completed.stderr)

    def test_uninitialized_database_exits_2(self) -> None:
        empty = self.tmp / "empty.db"
        empty.write_text("", encoding="utf-8")
        completed = kit.run_eval_cli("report", "--db", str(empty), "--days", "14")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("not initialized", completed.stderr)

    def test_report_json_to_file_and_markdown_to_stdout(self) -> None:
        conn = kit.make_db(self.tmp)
        try:
            kit.seed_ten_moves(
                conn, covered=6, news_gap_seconds=7200, lag_seconds=300
            )
        finally:
            conn.close()

        out = self.tmp / "report.json"
        completed = kit.run_eval_cli(
            "report",
            "--db",
            str(self.tmp / "eval.db"),
            "--days",
            "14",
            "--now",
            kit.iso(kit.END),
            "--json",
            "--out",
            str(out),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("wrote", completed.stdout)
        payload = json.loads(out.read_text(encoding="utf-8"))
        self.assertIn("decision", payload)
        self.assertEqual(payload["moves"]["denominator"], 10)
        self.assertEqual(payload["move_coverage"]["covered"], 6)

        markdown = kit.run_eval_cli(
            "report",
            "--db",
            str(self.tmp / "eval.db"),
            "--days",
            "14",
            "--now",
            kit.iso(kit.END),
        )
        self.assertEqual(markdown.returncode, 0, markdown.stderr)
        self.assertIn("# Commodities evaluation report", markdown.stdout)
        self.assertIn("n=", markdown.stdout)
        for line in markdown.stdout.splitlines():
            self.assertLessEqual(len(line), 100, line)

    def test_bakeoff_runs(self) -> None:
        conn = kit.make_db(self.tmp)
        try:
            kit.seed_bakeoff_feeds(conn)
        finally:
            conn.close()
        completed = kit.run_eval_cli(
            "bakeoff",
            "--db",
            str(self.tmp / "eval.db"),
            "--days",
            "14",
            "--now",
            kit.iso(kit.END),
            "--json",
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["moves_sample"], 10)
        self.assertIn("fast_wire", [feed["feed"] for feed in payload["feeds"]])

    def test_bad_days_exits_2(self) -> None:
        completed = kit.run_eval_cli(
            "report", "--db", str(self.tmp / "absent.db"), "--days", "0"
        )
        self.assertEqual(completed.returncode, 2)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
