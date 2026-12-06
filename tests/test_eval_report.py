"""EvaluationReport composition, kill criteria and deterministic output."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import test_eval_support as kit

from commodities.eval.report import build_report


class KillCriteriaTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = kit.make_db(self.tmp)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _criteria(self, report):
        return {criterion.key: criterion for criterion in report.kill_criteria}

    def test_move_coverage_kill(self) -> None:
        kit.seed_ten_moves(
            self.conn, covered=5, news_gap_seconds=300, lag_seconds=3600
        )
        report = build_report(self.conn, days=14, now=kit.END)
        criteria = self._criteria(report)
        self.assertEqual(report.moves.covered, 5)
        self.assertEqual(report.moves.denominator, 10)
        self.assertEqual(criteria["move_coverage"].status, "KILL")
        self.assertEqual(report.decision, "KILL")
        self.assertIn("5/10", criteria["move_coverage"].value)

    def test_move_coverage_pass_and_overall_not_measured_without_feedback(self) -> None:
        kit.seed_ten_moves(
            self.conn, covered=6, news_gap_seconds=7200, lag_seconds=300
        )
        report = build_report(self.conn, days=14, now=kit.END)
        criteria = self._criteria(report)
        self.assertEqual(criteria["move_coverage"].status, "PASS")
        self.assertEqual(criteria["reader_value"].status, "NOT MEASURED")
        self.assertEqual(criteria["reader_value"].value, "not captured in v1")
        self.assertEqual(criteria["lateness_vs_news_gap"].status, "PASS")
        self.assertEqual(report.decision, "NOT MEASURED")

    def test_all_measured_criteria_pass(self) -> None:
        kit.seed_ten_moves(
            self.conn, covered=6, news_gap_seconds=7200, lag_seconds=300
        )
        kit.add_feedback_table(self.conn, ["useful"] * 10)
        report = build_report(self.conn, days=14, now=kit.END)
        criteria = self._criteria(report)
        self.assertEqual(
            [criteria[key].status for key in sorted(criteria)],
            ["PASS", "PASS", "PASS"],
        )
        self.assertEqual(report.decision, "PASS")

    def test_reader_value_kill(self) -> None:
        kit.seed_ten_moves(
            self.conn, covered=6, news_gap_seconds=7200, lag_seconds=300
        )
        kit.add_feedback_table(
            self.conn,
            ["not_useful"] * 2 + ["already_known"] * 2 + ["useful"] * 6,
        )
        report = build_report(self.conn, days=14, now=kit.END)
        criteria = self._criteria(report)
        self.assertEqual(criteria["reader_value"].status, "KILL")
        self.assertEqual(report.decision, "KILL")

    def test_too_few_moves_is_inconclusive_and_no_moves_is_not_measured(self) -> None:
        empty = build_report(self.conn, days=14, now=kit.END)
        empty_criteria = self._criteria(empty)
        self.assertEqual(empty_criteria["move_coverage"].status, "NOT MEASURED")
        self.assertEqual(empty_criteria["reader_value"].status, "NOT MEASURED")
        self.assertEqual(empty_criteria["lateness_vs_news_gap"].status, "INCONCLUSIVE")
        self.assertEqual(empty.decision, "INCONCLUSIVE")

        for index, day in enumerate((16, 17, 18)):
            kit.insert_move(self.conn, "gold", kit.at(day, 4, 0), 5.0 + index)
        partial = build_report(self.conn, days=14, now=kit.END)
        criteria = self._criteria(partial)
        self.assertEqual(criteria["move_coverage"].status, "INCONCLUSIVE")
        self.assertIn("3", criteria["move_coverage"].value)
        self.assertEqual(partial.decision, "INCONCLUSIVE")

    def test_fallback_only_coverage_cannot_pass_the_kill_gate(self) -> None:
        moves = kit.seed_ten_moves(self.conn, covered=0)
        for move in moves[:6]:
            kit.add_analysis(
                self.conn,
                "gold",
                move["start"],
                move["end"],
                verdict="fail",
                fallback=True,
            )
        report = build_report(self.conn, days=14, now=kit.END)
        criteria = self._criteria(report)
        self.assertEqual(report.moves.covered, 6, "diagnostic coverage should still count fallback")
        self.assertEqual(report.moves.pass_only, 0)
        self.assertEqual(criteria["move_coverage"].status, "KILL")
        self.assertIn("0/10 verified", criteria["move_coverage"].value)
        self.assertIn("pass-or-fallback coverage is 6/10", criteria["move_coverage"].detail)
        self.assertEqual(report.decision, "KILL")

    def test_missing_news_makes_lateness_inconclusive(self) -> None:
        kit.seed_ten_moves(self.conn, covered=6)
        report = build_report(self.conn, days=14, now=kit.END)
        criteria = self._criteria(report)
        self.assertEqual(criteria["lateness_vs_news_gap"].status, "INCONCLUSIVE")
        self.assertEqual(report.decision, "INCONCLUSIVE")


class OutputTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = kit.make_db(self.tmp)
        kit.seed_ten_moves(
            self.conn,
            covered=6,
            news_gap_seconds=7200,
            lag_seconds=300,
        )
        kit.add_feedback_table(self.conn)
        kit.add_feed(self.conn, "quiet_feed", role="context", status="dead")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_json_and_markdown_are_deterministic(self) -> None:
        database = self.tmp / "eval.db"
        before = hashlib.sha256(database.read_bytes()).hexdigest()
        first = build_report(self.conn, days=14, now=kit.END)
        second = build_report(self.conn, days=14, now=kit.END)
        after = hashlib.sha256(database.read_bytes()).hexdigest()
        self.assertEqual(before, after, "build_report wrote to the database")
        self.assertEqual(first.to_json(), second.to_json())
        self.assertEqual(first.to_markdown(), second.to_markdown())

        payload = json.loads(first.to_json())
        for key in (
            "decision",
            "kill_criteria",
            "move_coverage",
            "timing",
            "lateness",
            "false_triggers",
            "verifier_rejections",
            "cost",
            "reader_value",
            "bakeoff",
        ):
            self.assertIn(key, payload)
        self.assertEqual(payload["decision"], first.decision)

        markdown = first.to_markdown()
        for line in markdown.splitlines():
            self.assertLessEqual(len(line), 100, line)
        self.assertIn("# Commodities evaluation report", markdown)
        self.assertIn("## Kill criteria", markdown)
        self.assertIn("n=", markdown)

    def test_report_dict_carries_sample_sizes(self) -> None:
        report = build_report(self.conn, days=14, now=kit.END)
        payload = report.to_dict()
        self.assertEqual(payload["moves"]["denominator"], 10)
        self.assertEqual(payload["move_coverage"]["covered"], 6)
        self.assertEqual(payload["lateness"]["item_count"], 10)
        self.assertEqual(payload["timing"]["analyses_total"], 6)
        self.assertEqual(payload["bakeoff"]["moves_sample"], 10)
        self.assertIn("analyses_columns", payload["schema"])
        has_cost_column = payload["schema"]["optional_analyses_columns"]["cost_usd"]
        self.assertEqual(payload["cost"]["available"], has_cost_column)

    def test_invalid_days_raises(self) -> None:
        with self.assertRaises(ValueError):
            build_report(self.conn, days=0, now=kit.END)
        with self.assertRaises(ValueError):
            build_report(self.conn, days=True, now=kit.END)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
