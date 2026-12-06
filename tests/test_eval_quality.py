"""Noise triggers, verifier rejections, cost and reader-value reporting."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import test_eval_support as kit

from commodities.eval.quality import analyse_quality


class QualityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = kit.make_db(self.tmp)
        self.start = kit.END - timedelta(days=14)
        self.end = kit.END

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _analysis_with_context(self, trigger_id: int, context: dict) -> None:
        self.conn.execute(
            """
            INSERT INTO analyses (
                trigger_id, context_json, model_analyst, model_verifier,
                verdict, retries, tokens_in, tokens_out, created_at
            ) VALUES (?, ?, 'synthetic-analyst', 'synthetic-verifier', 'pass', 0, 0, 0, ?)
            """,
            (trigger_id, json.dumps(context), kit.iso(kit.at(18, 5, 0))),
        )
        self.conn.commit()

    def test_false_trigger_share_and_unmeasured_triggers(self) -> None:
        base = kit.at(18, 4, 0)
        end = base + timedelta(minutes=30)
        with_news = kit.add_trigger(self.conn, "gold", base, end)
        self._analysis_with_context(
            with_news, kit.default_context("gold", base, end)
        )
        empty = kit.add_trigger(self.conn, "gold", base + timedelta(hours=1), end + timedelta(hours=1))
        self._analysis_with_context(
            empty,
            {
                "trigger": {
                    "instrument": "gold",
                    "move_pct": 1.0,
                    "window_utc": [
                        kit.iso(base + timedelta(hours=1)),
                        kit.iso(end + timedelta(hours=1)),
                    ],
                },
                "prices": [],
                "items": [],
                "events": [],
            },
        )
        kit.add_trigger(self.conn, "gold", base + timedelta(hours=2), end + timedelta(hours=2))

        report = analyse_quality(self.conn, start=self.start, end=self.end)
        false_triggers = report.false_triggers
        self.assertEqual(false_triggers.price_triggers, 3)
        self.assertEqual(false_triggers.measured, 2)
        self.assertEqual(false_triggers.noise, 1)
        self.assertEqual(false_triggers.unmeasured, 1)
        self.assertEqual(false_triggers.invalid_context, 0)
        self.assertAlmostEqual(false_triggers.noise_share_pct, 50.0)
        self.assertEqual(len(false_triggers.noise_trigger_ids), 1)

    def test_verifier_rejections_grouped_by_reason(self) -> None:
        base = kit.at(18, 4, 0)
        end = base + timedelta(minutes=30)
        kit.add_analysis(self.conn, "gold", base, end, verdict="pass")
        kit.add_analysis(
            self.conn,
            "gold",
            base + timedelta(hours=1),
            end + timedelta(hours=1),
            verdict="fail",
            verifier={
                "verdict": "fail",
                "issues": [{"claim": "x", "problem": "claim not supported"}],
                "bullets": [],
            },
        )
        kit.add_analysis(
            self.conn,
            "gold",
            base + timedelta(hours=2),
            end + timedelta(hours=2),
            verdict="fail",
            fallback=True,
            verifier={
                "verdict": "fail",
                "issues": [{"claim": "y", "problem": "missing source"}],
                "bullets": [],
            },
        )
        kit.add_analysis(
            self.conn,
            "gold",
            base + timedelta(hours=3),
            end + timedelta(hours=3),
            verdict="",
        )

        report = analyse_quality(self.conn, start=self.start, end=self.end)
        verifier = report.verifier
        self.assertEqual(verifier.total, 4)
        self.assertEqual(verifier.passed, 1)
        self.assertEqual(verifier.failed, 2)
        self.assertEqual(verifier.fallback, 1)
        self.assertEqual(verifier.unknown, 1)
        self.assertEqual(verifier.rejected, 2)
        self.assertAlmostEqual(verifier.rejection_share_pct, 50.0)
        self.assertEqual(
            dict(verifier.reasons),
            {"claim not supported": 1, "missing source": 1},
        )

    def test_cost_is_not_recorded_in_v1(self) -> None:
        # Simulate a v1 analyses table explicitly: the repository schema has
        # moved to v2, but the harness must still answer "not recorded" when
        # the cost columns are absent.
        path = self.tmp / "v1.db"
        v1 = sqlite3.connect(path)
        v1.execute(
            """
            CREATE TABLE analyses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trigger_id INTEGER,
                context_json TEXT NOT NULL,
                analyst_json TEXT,
                verifier_json TEXT,
                model_analyst TEXT NOT NULL,
                model_verifier TEXT NOT NULL,
                verdict TEXT,
                retries INTEGER NOT NULL DEFAULT 0,
                tokens_in INTEGER NOT NULL DEFAULT 0,
                tokens_out INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
            """
        )
        v1.execute(
            """
            INSERT INTO analyses (
                context_json, model_analyst, model_verifier, verdict, created_at
            ) VALUES ('{}', 'a', 'v', 'pass', '2026-11-18T04:05:00Z')
            """
        )
        v1.commit()
        try:
            report = analyse_quality(v1, start=self.start, end=self.end)
        finally:
            v1.close()
        self.assertFalse(report.cost.available)
        self.assertFalse(report.cost.recorded)
        self.assertEqual(report.cost.status, "not recorded")
        self.assertIn("not recorded", report.cost.message)
        self.assertIsNone(report.cost.total_cost_usd)
        self.assertEqual(report.cost.per_analysis, ())

    def test_cost_reads_v2_columns_per_analysis_and_per_day(self) -> None:
        columns = {
            str(row["name"]).casefold()
            for row in self.conn.execute("PRAGMA table_info(analyses)").fetchall()
        }
        for name, declaration in (
            ("cost_usd", "REAL"),
            ("allowance_usd", "REAL"),
            ("billing_source", "TEXT"),
        ):
            if name not in columns:
                self.conn.execute(f"ALTER TABLE analyses ADD COLUMN {name} {declaration}")
        rows = [
            ("2026-11-17T04:00:00Z", 0.50, 5.0, "anthropic"),
            ("2026-11-17T05:00:00Z", 0.25, 5.0, "anthropic"),
            ("2026-11-18T04:00:00Z", 0.75, 5.0, "openai_compatible"),
        ]
        for created, cost, allowance, billing in rows:
            self.conn.execute(
                """
                INSERT INTO analyses (
                    trigger_id, context_json, model_analyst, model_verifier,
                    verdict, retries, tokens_in, tokens_out, created_at,
                    cost_usd, allowance_usd, billing_source
                ) VALUES (NULL, '{}', 'a', 'v', 'pass', 0, 0, 0, ?, ?, ?, ?)
                """,
                (created, cost, allowance, billing),
            )
        self.conn.commit()

        report = analyse_quality(self.conn, start=self.start, end=self.end)
        cost = report.cost
        self.assertTrue(cost.available)
        self.assertTrue(cost.recorded)
        self.assertEqual(cost.analyses_with_cost, 3)
        self.assertEqual(cost.analyses_without_cost, 0)
        self.assertAlmostEqual(cost.total_cost_usd, 1.5)
        self.assertAlmostEqual(cost.mean_cost_per_analysis_usd, 0.5)
        self.assertAlmostEqual(cost.max_daily_allowance_usd, 5.0)
        self.assertEqual(cost.days_with_cost, 2)
        self.assertEqual([row["day"] for row in cost.per_day], ["2026-11-17", "2026-11-18"])
        self.assertAlmostEqual(cost.per_day[0]["cost_usd"], 0.75)
        self.assertEqual(cost.per_day[0]["analyses"], 2)
        self.assertEqual(cost.per_analysis[0]["billing_source"], "anthropic")

    def test_reader_value_is_not_captured_in_v1(self) -> None:
        report = analyse_quality(self.conn, start=self.start, end=self.end)
        self.assertEqual(report.reader_value.status, "not_captured")
        self.assertIn("not captured in v1", report.reader_value.message)
        self.assertIsNone(report.reader_value.bad_share_pct)

    def test_reader_value_reads_a_feedback_table_when_present(self) -> None:
        kit.add_feedback_table(
            self.conn, ["useful", "not_useful", "already_known", "useful"]
        )
        report = analyse_quality(self.conn, start=self.start, end=self.end)
        reader = report.reader_value
        self.assertEqual(reader.status, "captured")
        self.assertEqual(reader.total, 4)
        self.assertEqual(reader.useful, 2)
        self.assertEqual(reader.not_useful, 1)
        self.assertEqual(reader.already_known, 1)
        self.assertAlmostEqual(reader.bad_share_pct, 50.0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
