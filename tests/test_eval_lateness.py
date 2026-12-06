"""Per-feed lateness, backlog exclusion and n=0 behaviour."""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import test_eval_support as kit

from commodities.eval.lateness import analyse_lateness


class LatenessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = kit.make_db(self.tmp)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_median_p90_items_per_day_and_backlog_exclusion(self) -> None:
        wire = kit.add_feed(self.conn, "wire_a", role="wire", status="alive")
        base = kit.at(18, 4, 0)
        for index, lag in enumerate((15, 50, 10)):
            pub = base + timedelta(minutes=index)
            kit.add_item(
                self.conn,
                wire,
                f"Synthetic dated item {index}",
                pub=pub,
                first_seen=pub + timedelta(minutes=lag),
                commodities=("gold",),
                n=index,
            )
        kit.add_item(
            self.conn,
            wire,
            "Synthetic undated item",
            pub=None,
            first_seen=base + timedelta(minutes=30),
            n=10,
        )
        # Backlog rows are stored but must not enter the lag or volume metrics.
        kit.add_item(
            self.conn,
            wire,
            "Synthetic backlog item",
            pub=base - timedelta(hours=6),
            first_seen=base + timedelta(minutes=40),
            backlog=True,
            n=11,
        )
        silent = kit.add_feed(self.conn, "silent_feed", role="context", status="dead")

        report = analyse_lateness(
            self.conn,
            start=kit.END - timedelta(days=14),
            end=kit.END,
        )
        wire_metric = report.per_feed["wire_a"]
        self.assertEqual(wire_metric.item_count, 4)
        self.assertEqual(wire_metric.dated_count, 3)
        self.assertEqual(wire_metric.undated_count, 1)
        self.assertAlmostEqual(wire_metric.undated_share, 0.25)
        self.assertAlmostEqual(wire_metric.median_lag_seconds, 900.0)  # 15 min
        self.assertAlmostEqual(wire_metric.p90_lag_seconds, 3000.0)  # nearest rank
        self.assertAlmostEqual(wire_metric.items_per_day, 4 / 14.0, places=4)
        self.assertEqual(wire_metric.backlog_excluded, 1)
        self.assertEqual(wire_metric.last_status, "alive")

        silent_metric = report.per_feed["silent_feed"]
        self.assertEqual(silent_metric.item_count, 0)
        self.assertIsNone(silent_metric.median_lag_seconds)
        self.assertIsNone(silent_metric.p90_lag_seconds)
        self.assertIsNone(silent_metric.undated_share)
        self.assertEqual(silent_metric.items_per_day, 0.0)
        self.assertEqual(silent_metric.last_status, "dead")

        self.assertEqual(report.item_count, 4)
        self.assertEqual(report.dated_count, 3)
        self.assertEqual(report.backlog_excluded, 1)
        self.assertEqual(report.feeds_without_items, 1)
        self.assertEqual(report.wire_n, 3)
        self.assertAlmostEqual(report.wire_median_lag_seconds, 900.0)
        self.assertEqual(report.health_counts, {"alive": 1, "dead": 1})

    def test_no_items_reports_n_zero(self) -> None:
        kit.add_feed(self.conn, "empty_feed", role="wire", status="unknown")
        report = analyse_lateness(
            self.conn,
            start=kit.END - timedelta(days=14),
            end=kit.END,
        )
        self.assertEqual(report.item_count, 0)
        self.assertEqual(len(report.feeds), 1)
        self.assertIsNone(report.median_lag_seconds)
        self.assertIsNone(report.p90_lag_seconds)
        self.assertIsNone(report.undated_share)
        self.assertEqual(report.feeds_without_items, 1)
        self.assertTrue(any("n=0" in warning for warning in report.warnings))

    def test_invalid_end_raises(self) -> None:
        with self.assertRaises(ValueError):
            analyse_lateness(self.conn, start=kit.END, end=kit.END)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
