from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import _support  # noqa: F401

from commodities.config import FeedConfig
from commodities.db import init_db, insert_item, sync_feeds, update_feed_health
from commodities.models import FeedItem
from commodities.news.health import classify_verdict, feeds_stale_since
from commodities.timeutil import parse_utc

NOW = parse_utc("2026-11-18T04:00:00Z")


class VerdictTests(unittest.TestCase):
    def test_alive_and_stale(self) -> None:
        self.assertEqual(
            classify_verdict(now=NOW, http_status=200, item_count=3, newest_item_utc=parse_utc("2026-11-18T03:00:00Z")),
            "alive",
        )
        self.assertEqual(
            classify_verdict(now=NOW, http_status=200, item_count=3, newest_item_utc=parse_utc("2026-11-10T03:00:00Z")),
            "stale",
        )
        self.assertEqual(
            classify_verdict(now=NOW, http_status=200, item_count=3, newest_item_utc=None),
            "alive",
        )

    def test_blocked(self) -> None:
        self.assertEqual(classify_verdict(now=NOW, robots_allowed=False), "blocked")
        for status in (401, 403, 429, 451):
            self.assertEqual(classify_verdict(now=NOW, http_status=status), "blocked")

    def test_dead(self) -> None:
        for status in (404, 410):
            self.assertEqual(classify_verdict(now=NOW, http_status=status), "dead")
        self.assertEqual(classify_verdict(now=NOW, http_status=200, parse_ok=False), "dead")
        self.assertEqual(classify_verdict(now=NOW, http_status=200, item_count=0), "dead")

    def test_unreachable_never_dead(self) -> None:
        self.assertEqual(classify_verdict(now=NOW, network_error=True), "unreachable")
        self.assertEqual(classify_verdict(now=NOW, http_status=503), "unreachable")
        self.assertEqual(
            classify_verdict(now=NOW, http_status=None, network_error=True, error="DNS failed"),
            "unreachable",
        )
        # No status at all means no response; infer unreachable.
        self.assertEqual(classify_verdict(now=NOW, http_status=None, parse_ok=False), "unreachable")


class StaleFeedTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = init_db(self.tmp / "test.db")
        self.feed_ids = sync_feeds(
            self.conn,
            [
                FeedConfig(name="recent", url="https://example.com/a.xml", role="wire", enabled=True),
                FeedConfig(name="old", url="https://example.com/b.xml", role="wire", enabled=True),
                FeedConfig(name="never", url="https://example.com/c.xml", role="wire", enabled=True),
                FeedConfig(name="disabled", url="https://example.com/d.xml", role="wire", enabled=False),
            ],
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _item(self, feed: str, pub: str, guid: str) -> FeedItem:
        return FeedItem(
            feed_name=feed,
            guid=guid,
            link=f"https://example.com/{guid}",
            title=f"Headline {guid}",
            pub_utc=parse_utc(pub),
            first_seen_utc=parse_utc(pub),
        )

    def test_feeds_stale_since_uses_newest_item(self) -> None:
        insert_item(
            self.conn,
            self.feed_ids["recent"],
            self._item("recent", "2026-11-18T02:00:00Z", "recent-1"),
            now=NOW,
        )
        insert_item(
            self.conn,
            self.feed_ids["old"],
            self._item("old", "2026-11-16T02:00:00Z", "old-1"),
            now=NOW,
        )
        update_feed_health(
            self.conn,
            self.feed_ids["recent"],
            status="alive",
            checked_utc=NOW,
            http_status=200,
            newest_item_utc=parse_utc("2026-11-18T02:00:00Z"),
        )
        update_feed_health(
            self.conn,
            self.feed_ids["old"],
            status="alive",
            checked_utc=NOW,
            http_status=200,
            newest_item_utc=parse_utc("2026-11-16T02:00:00Z"),
        )
        stale = feeds_stale_since(self.conn, 24, now=NOW)
        names = [item.name for item in stale]
        self.assertIn("old", names)
        self.assertIn("never", names)
        self.assertNotIn("recent", names)
        self.assertNotIn("disabled", names)
        old = next(item for item in stale if item.name == "old")
        self.assertIsNotNone(old.age_hours)
        self.assertGreater(old.age_hours, 24)
        never = next(item for item in stale if item.name == "never")
        self.assertIsNone(never.age_hours)
        self.assertIn("no items", never.reason)
        self.assertEqual(never.to_dict()["name"], "never")

    def test_disabled_feed_is_not_reported(self) -> None:
        names = [item.name for item in feeds_stale_since(self.conn, 1, now=NOW)]
        self.assertNotIn("disabled", names)


if __name__ == "__main__":
    unittest.main()
