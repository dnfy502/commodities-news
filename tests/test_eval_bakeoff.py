"""Feed bake-off: first-to-publish, labels and insufficient-data paths."""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import test_eval_support as kit

from commodities.eval.bakeoff import MIN_ITEMS_FOR_LABEL, run_bakeoff


class BakeoffTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = kit.make_db(self.tmp)
        self.start = kit.END - timedelta(days=14)
        self.end = kit.END

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_first_to_publish_relevance_coverage_and_labels(self) -> None:
        kit.seed_bakeoff_feeds(self.conn)
        report = run_bakeoff(
            self.conn,
            start=self.start,
            end=self.end,
            days=14,
        )
        self.assertEqual(report.moves_sample, 10)
        self.assertEqual(report.clusters, 20)
        self.assertEqual(report.tie_clusters, 0)
        self.assertTrue(report.sample_sufficient)

        feeds = {feed.feed: feed for feed in report.feeds}
        fast = feeds["fast_wire"]
        slow = feeds["slow_wire"]
        noise = feeds["noise_feed"]

        self.assertEqual(fast.item_count, 20)
        self.assertEqual(slow.item_count, 20)
        self.assertEqual(noise.item_count, 20)
        self.assertTrue(fast.available)
        self.assertTrue(slow.available)
        self.assertFalse(noise.available)

        self.assertEqual(fast.first_publish_clusters, 20)
        self.assertEqual(fast.first_publish_wins, 20)
        self.assertAlmostEqual(fast.first_publish_share, 1.0)
        self.assertEqual(slow.first_publish_clusters, 20)
        self.assertEqual(slow.first_publish_wins, 0)
        self.assertAlmostEqual(slow.first_publish_share, 0.0)
        self.assertIsNone(noise.first_publish_share)

        self.assertEqual(fast.tagged_items, 20)
        self.assertAlmostEqual(fast.relevance_rate, 1.0)
        self.assertAlmostEqual(noise.relevance_rate, 0.0)
        self.assertEqual(fast.move_hits, 10)
        self.assertEqual(slow.move_hits, 10)
        self.assertEqual(noise.move_hits, 0)
        self.assertAlmostEqual(fast.move_coverage, 1.0)
        self.assertAlmostEqual(noise.move_coverage, 0.0)

        self.assertEqual(fast.label, "trigger")
        self.assertEqual(slow.label, "headline")
        self.assertEqual(noise.label, "noise")
        self.assertEqual(report.trigger_feeds, ("fast_wire",))
        self.assertEqual(report.headline_feeds, ("slow_wire",))
        self.assertEqual(report.noise_feeds, ("noise_feed",))

    def test_insufficient_data_suppresses_the_label(self) -> None:
        feed = kit.add_feed(self.conn, "tiny_feed", role="wire", status="alive")
        pub = kit.at(18, 4, 0)
        kit.add_item(
            self.conn,
            feed,
            "Synthetic tiny item one",
            pub=pub,
            first_seen=pub + timedelta(minutes=1),
            commodities=("gold",),
            n=1,
        )
        kit.add_item(
            self.conn,
            feed,
            "Synthetic tiny item two",
            pub=pub + timedelta(minutes=10),
            first_seen=pub + timedelta(minutes=11),
            commodities=("gold",),
            n=2,
        )
        report = run_bakeoff(self.conn, start=self.start, end=self.end, days=14)
        self.assertEqual(report.moves_sample, 0)
        feed_report = report.feeds[0]
        self.assertFalse(feed_report.sample_sufficient)
        self.assertEqual(
            feed_report.label, f"insufficient data (n={feed_report.item_count})"
        )
        self.assertIn(f"items < {MIN_ITEMS_FOR_LABEL}", feed_report.label_reason)
        self.assertFalse(report.sample_sufficient)
        self.assertTrue(any("n=0" in warning for warning in report.warnings))

    def test_exact_first_seen_tie_credits_no_feed(self) -> None:
        left = kit.add_feed(self.conn, "left_wire", role="wire", status="alive")
        right = kit.add_feed(self.conn, "right_wire", role="wire", status="alive")
        pub = kit.at(18, 4, 0)
        seen = pub + timedelta(minutes=5)
        kit.add_item(
            self.conn,
            left,
            "Gold jumps on the same synthetic headline",
            pub=pub,
            first_seen=seen,
            commodities=("gold",),
            n=1,
        )
        kit.add_item(
            self.conn,
            right,
            "Gold jumps on the same synthetic headline",
            pub=pub,
            first_seen=seen,
            commodities=("gold",),
            n=2,
        )
        report = run_bakeoff(self.conn, start=self.start, end=self.end, days=14)
        self.assertEqual(report.clusters, 1)
        self.assertEqual(report.tie_clusters, 1)
        feeds = {feed.feed: feed for feed in report.feeds}
        self.assertEqual(feeds["left_wire"].first_publish_wins, 0)
        self.assertEqual(feeds["left_wire"].first_publish_ties, 1)
        self.assertEqual(feeds["right_wire"].first_publish_ties, 1)
        self.assertAlmostEqual(feeds["left_wire"].first_publish_share, 0.0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
