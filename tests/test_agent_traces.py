"""Agent trace persistence and ``llm.verifier_enabled`` behaviour."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _support  # noqa: F401  (adds src/ to sys.path)
import test_llm_support as llm_support

from commodities.db import init_db, insert_analysis
from commodities.jobs.cycle import _spend_today
from commodities.llm.orchestrator import run_analysis
from commodities.llm.traces import TraceContext, record_agent_trace
from commodities.timeutil import parse_utc

NOW = parse_utc("2026-11-17T10:30:00+05:30")


class BombVerifier:
    name = "bomb"
    model = "bomb"

    def __init__(self) -> None:
        self.calls = 0

    def complete_json(self, request):
        self.calls += 1
        raise AssertionError("the verifier must not be called when disabled")


class TracePersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = init_db(self.tmp / "trace.db")
        self.log_dir = self.tmp / "log"

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _rows(self) -> list:
        return list(self.conn.execute("SELECT * FROM agent_traces ORDER BY id"))

    def test_record_agent_trace_writes_sqlite_and_redacted_jsonl(self) -> None:
        secret = "super-secret-api-key-value"
        with mock.patch.dict(os.environ, {"OPENCODE_API_KEY": secret}):
            trace_id = record_agent_trace(
                self.conn,
                agent_role="analyst",
                model="deepseek-v4.1-flash",
                prompt={"messages": [{"role": "user", "content": f"key={secret}"}]},
                attempt=2,
                response_text='{"summary": "ok"}',
                parsed={"summary": "ok"},
                verdict_or_ops="draft",
                input_tokens=100,
                output_tokens=20,
                reasoning_tokens=5,
                cost_usd=0.0004,
                latency_ms=321,
                ok=True,
                cycle_run_id=7,
                trigger_id=11,
                instrument="gold",
                log_dir=self.log_dir,
                now=NOW,
            )
        self.assertIsNotNone(trace_id)
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["agent_role"], "analyst")
        self.assertEqual(row["attempt"], 2)
        self.assertEqual(row["cycle_run_id"], 7)
        self.assertEqual(row["trigger_id"], 11)
        self.assertEqual(row["instrument"], "gold")
        self.assertEqual(row["input_tokens"], 100)
        self.assertEqual(row["output_tokens"], 20)
        self.assertEqual(row["reasoning_tokens"], 5)
        self.assertAlmostEqual(float(row["cost_usd"]), 0.0004)
        self.assertEqual(row["latency_ms"], 321)
        self.assertEqual(row["ok"], 1)
        self.assertEqual(row["verdict_or_ops"], "draft")
        self.assertEqual(json.loads(row["parsed_json"]), {"summary": "ok"})

        lines = (self.log_dir / "agent_traces.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertNotIn(secret, lines[0])
        self.assertIn("<REDACTED>", lines[0])
        payload = json.loads(lines[0])
        self.assertEqual(payload["agent_role"], "analyst")
        self.assertEqual(payload["attempt"], 2)
        self.assertEqual(payload["input_tokens"], 100)

    def test_trace_failure_is_fail_soft(self) -> None:
        # A missing table is a trace failure, never a cycle failure.
        raw = sqlite3.connect(":memory:")
        try:
            trace_id = record_agent_trace(
                raw, agent_role="analyst", model="m", prompt={}, ok=False, error="boom"
            )
            self.assertIsNone(trace_id)
        finally:
            raw.close()

    def test_analyst_and_verifier_retries_are_both_traced(self) -> None:
        config = llm_support.config()
        analyst = llm_support.QueueClient(
            [llm_support.draft_json(), llm_support.draft_json()],
            model=config.models.analyst,
        )
        verifier = llm_support.QueueClient(
            [
                llm_support.verifier_json(
                    verdict="fail",
                    bullets=(),
                    issues=[{"claim": "x", "problem": "unsupported"}],
                ),
                llm_support.verifier_json(),
            ],
            model=config.models.verifier,
        )
        trace = TraceContext(
            conn=self.conn,
            log_dir=self.log_dir,
            cycle_run_id=9,
            trigger_id=3,
            instrument="gold",
            now=NOW,
        )
        outcome = run_analysis(
            llm_support.pack(),
            config=config,
            analyst_client=analyst,
            verifier_client=verifier,
            session_id="ses_trace",
            trace=trace,
        )
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.retries, 1)
        rows = self._rows()
        self.assertEqual([row["agent_role"] for row in rows], ["analyst", "verifier", "analyst", "verifier"])
        self.assertEqual([row["attempt"] for row in rows], [1, 1, 2, 2])
        self.assertEqual([row["verdict_or_ops"] for row in rows], ["draft", "fail", "draft", "pass"])
        self.assertTrue(all(row["ok"] == 1 for row in rows))
        self.assertTrue(all(row["input_tokens"] > 0 for row in rows))
        self.assertTrue(all(float(row["cost_usd"]) > 0 for row in rows))
        self.assertTrue(all(row["cycle_run_id"] == 9 for row in rows))
        self.assertTrue(all(row["trigger_id"] == 3 for row in rows))
        lines = (self.log_dir / "agent_traces.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 4)

    def test_failed_attempts_are_traced_with_the_error(self) -> None:
        config = llm_support.config()
        analyst = llm_support.QueueClient(
            ["not json at all", "still not json"],
            model=config.models.analyst,
        )
        verifier = BombVerifier()
        trace = TraceContext(conn=self.conn, log_dir=self.log_dir, now=NOW)
        outcome = run_analysis(
            llm_support.pack(),
            config=config,
            analyst_client=analyst,
            verifier_client=verifier,  # type: ignore[arg-type]
            session_id="ses_trace_fail",
            trace=trace,
        )
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.failure_kind, "parse_error")
        rows = self._rows()
        self.assertEqual([row["agent_role"] for row in rows], ["analyst", "analyst"])
        self.assertTrue(all(row["ok"] == 0 for row in rows))
        self.assertTrue(all(row["verdict_or_ops"] == "parse_error" for row in rows))
        self.assertTrue(all(row["error"] for row in rows))
        self.assertEqual(verifier.calls, 0)

    def test_verifier_disabled_passes_the_draft_and_traces_the_skip(self) -> None:
        config = llm_support.config()
        config.llm.verifier_enabled = False
        analyst = llm_support.QueueClient([llm_support.draft_json()], model=config.models.analyst)
        verifier = BombVerifier()
        trace = TraceContext(conn=self.conn, log_dir=self.log_dir, now=NOW)
        outcome = run_analysis(
            llm_support.pack(),
            config=config,
            analyst_client=analyst,
            verifier_client=verifier,  # type: ignore[arg-type]
            session_id="ses_no_verifier",
            trace=trace,
        )
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.verdict, "pass")
        self.assertIsNone(outcome.verifier)
        self.assertEqual(verifier.calls, 0)
        self.assertTrue(outcome.bullets)
        self.assertIn("[H1]", outcome.bullets[0])

        rows = self._rows()
        self.assertEqual([row["agent_role"] for row in rows], ["analyst", "verifier"])
        analyst_row, verifier_row = rows
        self.assertEqual(analyst_row["verdict_or_ops"], "draft")
        self.assertEqual(verifier_row["verdict_or_ops"], "skipped_disabled")
        self.assertEqual(verifier_row["input_tokens"], 0)
        self.assertEqual(verifier_row["output_tokens"], 0)
        self.assertAlmostEqual(float(verifier_row["cost_usd"]), 0.0)
        self.assertEqual(verifier_row["ok"], 1)

    def test_daily_spend_counts_analyses_plus_memory_updater_traces_only(self) -> None:
        insert_analysis(
            self.conn,
            context_json={"trigger": "spend"},
            model_analyst="deepseek-v4.1-flash",
            model_verifier="deepseek-v4.1-flash",
            allowance_usd=0.02,
            now=NOW,
        )
        record_agent_trace(
            self.conn,
            agent_role="memory_updater",
            model="deepseek-v4.1-flash",
            prompt={},
            cost_usd=0.03,
            ok=True,
            now=NOW,
        )
        # Analyst/verifier traces mirror the analyses row and must not double-count.
        record_agent_trace(
            self.conn,
            agent_role="analyst",
            model="deepseek-v4.1-flash",
            prompt={},
            cost_usd=0.50,
            ok=True,
            now=NOW,
        )
        self.assertAlmostEqual(_spend_today(self.conn, NOW), 0.05, places=6)


if __name__ == "__main__":
    unittest.main()
