from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import _support as support

from commodities.db import init_db
from commodities.runlog import recent_runs, run_log


class RunLogTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.conn = init_db(Path(self._tmp.name) / "test.db")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _row(self):
        return self.conn.execute("SELECT * FROM run_log ORDER BY id DESC LIMIT 1").fetchone()

    def test_success_writes_one_complete_row(self) -> None:
        with run_log(self.conn, "cycle", now="2026-11-18T03:19:00Z") as entry:
            entry.add("dry_run", True)
            entry.update({"steps": 6})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM run_log").fetchone()[0], 1)
        row = self._row()
        self.assertEqual(row["component"], "cycle")
        self.assertEqual(row["ok"], 1)
        self.assertEqual(row["started_utc"], "2026-11-18T03:19:00Z")
        self.assertEqual(row["finished_utc"], "2026-11-18T03:19:00Z")
        detail = json.loads(row["detail"])
        self.assertTrue(detail["dry_run"])
        self.assertEqual(detail["steps"], 6)
        self.assertEqual(detail["duration_seconds"], 0.0)
        self.assertTrue(row["created_at"].endswith("Z"))
        self.assertEqual(entry.id, row["id"])

    def test_exception_records_failure_and_reraises(self) -> None:
        with self.assertRaises(RuntimeError):
            with run_log(self.conn, "news", now="2026-11-18T03:19:00Z") as entry:
                entry.add("feeds", 3)
                raise RuntimeError("boom")
        row = self._row()
        self.assertEqual(row["ok"], 0)
        self.assertIsNotNone(row["finished_utc"])
        detail = json.loads(row["detail"])
        self.assertEqual(detail["feeds"], 3)
        self.assertEqual(detail["error"]["type"], "RuntimeError")
        self.assertEqual(detail["error"]["message"], "boom")

    def test_mark_failed_without_exception(self) -> None:
        with run_log(self.conn, "cycle", now="2026-11-18T03:19:00Z") as entry:
            entry.mark_failed("one step failed")
        row = self._row()
        self.assertEqual(row["ok"], 0)
        self.assertEqual(json.loads(row["detail"])["failure_reason"], "one step failed")

    def test_recent_runs(self) -> None:
        for component in ("cycle", "news", "cycle"):
            with run_log(self.conn, component, now="2026-11-18T03:19:00Z"):
                pass
        self.assertEqual(len(recent_runs(self.conn, component="cycle")), 2)
        self.assertEqual(len(recent_runs(self.conn, limit=2)), 2)
        self.assertEqual(recent_runs(self.conn, limit=1)[0]["component"], "cycle")

    def test_invalid_component_rejected(self) -> None:
        with self.assertRaises(ValueError):
            with run_log(self.conn, " ", now="2026-11-18T03:19:00Z"):
                pass

    def test_run_record_model(self) -> None:
        with run_log(self.conn, "cycle", now="2026-11-18T03:19:00Z"):
            pass
        from commodities.models import RunRecord

        record = RunRecord.from_row(self._row())
        self.assertEqual(record.component, "cycle")
        self.assertTrue(record.ok)
        self.assertEqual(record.started_utc, record.finished_utc)


if __name__ == "__main__":
    unittest.main()
