"""Largest-move selection, roll/gap rejection and coverage arithmetic."""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import test_eval_support as kit

from commodities.eval.moves import analyse_moves, find_largest_moves
from commodities.models import Tick
from commodities.db import insert_price_ticks


class MoveSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = kit.make_db(self.tmp)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_roll_and_gap_windows_are_rejected(self) -> None:
        # A clean +10% gold move.
        kit.insert_move(self.conn, "gold", kit.at(18, 4, 0), 10.0)

        # A roll: source A ends at 04:25, source B starts at 04:25 at a 100%
        # higher price.  Neither source has a 30-minute window, so the jump is
        # never turned into a return.
        start = kit.at(18, 4, 0)
        insert_price_ticks(
            self.conn,
            [
                Tick("silver", start + timedelta(minutes=5 * index), 100.0, "synthetic:front")
                for index in range(6)
            ],
            now=start,
        )
        insert_price_ticks(
            self.conn,
            [
                Tick("silver", start + timedelta(minutes=25), 200.0, "synthetic:next"),
                Tick("silver", start + timedelta(minutes=55), 200.0, "synthetic:next"),
            ],
            now=start,
        )

        # A gap: the 04:00-04:30 copper window has a 15-minute hole.
        copper = start
        points = [
            (copper, 100.0),
            (copper + timedelta(minutes=5), 101.0),
            (copper + timedelta(minutes=20), 120.0),
            (copper + timedelta(minutes=25), 121.0),
            (copper + timedelta(minutes=30), 122.0),
        ]
        insert_price_ticks(
            self.conn,
            [Tick("copper", when, price, "synthetic:front") for when, price in points],
            now=start,
        )

        report = analyse_moves(
            self.conn,
            start=kit.END - timedelta(days=14),
            end=kit.END,
        )
        self.assertEqual(report.denominator, 1)
        self.assertEqual([move.instrument for move in report.top], ["gold"])
        self.assertAlmostEqual(report.top[0].return_pct, 10.0, places=5)
        self.assertEqual(report.top[0].source, "synthetic:front")
        self.assertFalse(any(move.instrument == "silver" for move in report.top))
        self.assertFalse(any(move.instrument == "copper" for move in report.top))

    def test_largest_moves_are_ordered_across_instruments(self) -> None:
        kit.insert_move(self.conn, "gold", kit.at(18, 4, 0), 10.0)
        kit.insert_move(self.conn, "silver", kit.at(18, 5, 0), 5.0)
        kit.insert_move(self.conn, "copper", kit.at(18, 6, 0), 7.0)

        report = analyse_moves(
            self.conn,
            start=kit.END - timedelta(days=14),
            end=kit.END,
        )
        self.assertEqual(report.denominator, 3)
        self.assertEqual(
            [move.instrument for move in report.top],
            ["gold", "copper", "silver"],
        )
        # Per-instrument lists stay separate and carry one move each.
        self.assertEqual(sorted(report.by_instrument), ["copper", "gold", "silver"])
        self.assertEqual(len(report.by_instrument["gold"]), 1)
        self.assertEqual(report.by_instrument["gold"][0].return_pct, 10.0)

    def test_overlapping_windows_are_not_double_counted(self) -> None:
        # A continuous two-hour ramp produces many overlapping 30-minute
        # windows.  The top list must count the largest once, not five times.
        start = kit.at(18, 4, 0)
        ticks = [
            Tick(
                "gold",
                start + timedelta(minutes=5 * index),
                100.0 + float(index),
                "synthetic:front",
            )
            for index in range(25)
        ]
        insert_price_ticks(self.conn, ticks, now=start)
        report = analyse_moves(
            self.conn,
            start=kit.END - timedelta(days=14),
            end=kit.END,
        )
        gold = report.by_instrument["gold"]
        self.assertGreaterEqual(len(gold), 3)
        for left, right in zip(gold, gold[1:]):
            self.assertFalse(
                left.start_utc < right.end_utc and left.end_utc > right.start_utc,
                "overlapping gold windows were both selected",
            )
        self.assertEqual(report.top[0].return_pct, max(move.return_pct for move in gold))

    def test_empty_window_reports_n_zero(self) -> None:
        report = analyse_moves(
            self.conn,
            start=kit.END - timedelta(days=14),
            end=kit.END,
        )
        self.assertEqual(report.denominator, 0)
        self.assertEqual(report.covered, 0)
        self.assertIsNone(report.coverage_pct)
        self.assertEqual(find_largest_moves(self.conn, start=kit.END - timedelta(days=14), end=kit.END), [])
        self.assertTrue(any("n=0" in warning for warning in report.warnings))


class MoveCoverageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = kit.make_db(self.tmp)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_coverage_counts_pass_and_fallback_with_pass_only_shown(self) -> None:
        moves = kit.seed_ten_moves(self.conn, covered=5)
        # The sixth-largest move is covered only by a fallback analysis.
        sixth = moves[5]
        kit.add_analysis(
            self.conn,
            "gold",
            sixth["start"],
            sixth["end"],
            verdict="fail",
            fallback=True,
        )

        report = analyse_moves(
            self.conn,
            start=kit.END - timedelta(days=14),
            end=kit.END,
        )
        self.assertEqual(report.denominator, 10)
        self.assertEqual(report.covered, 6)
        self.assertEqual(report.pass_only, 5)
        self.assertEqual(report.numerator, 6)
        self.assertAlmostEqual(report.coverage_pct, 60.0)
        self.assertEqual(
            [move.covered for move in report.top],
            [True] * 6 + [False] * 4,
        )
        self.assertEqual(report.top[5].coverage, "fallback")
        self.assertEqual(report.top[0].coverage, "pass")
        self.assertTrue(report.top[0].covered_by)

    def test_analysis_with_a_non_overlapping_window_does_not_cover(self) -> None:
        moves = kit.seed_ten_moves(self.conn, covered=0)
        move = moves[0]
        # Same instrument, but one hour before the move.
        kit.add_analysis(
            self.conn,
            "gold",
            move["start"] - timedelta(hours=1, minutes=30),
            move["start"] - timedelta(hours=1),
        )
        report = analyse_moves(
            self.conn,
            start=kit.END - timedelta(days=14),
            end=kit.END,
        )
        self.assertEqual(report.covered, 0)
        self.assertEqual(report.pass_only, 0)

    def test_failed_verdict_without_fallback_does_not_cover(self) -> None:
        moves = kit.seed_ten_moves(self.conn, covered=0)
        move = moves[0]
        kit.add_analysis(
            self.conn,
            "gold",
            move["start"],
            move["end"],
            verdict="fail",
            fallback=False,
        )
        report = analyse_moves(
            self.conn,
            start=kit.END - timedelta(days=14),
            end=kit.END,
        )
        self.assertEqual(report.covered, 0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
