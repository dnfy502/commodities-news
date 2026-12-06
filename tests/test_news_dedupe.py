from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import _support  # noqa: F401

from commodities.config import FeedConfig
from commodities.db import init_db, insert_item, sync_feeds
from commodities.models import FeedItem
from commodities.news.dedupe import Deduper, jaccard, token_set
from commodities.timeutil import parse_utc

NOW = parse_utc("2026-11-18T04:00:00Z")


class DedupeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = init_db(self.tmp / "test.db")
        self.feed_ids = sync_feeds(
            self.conn,
            [
                FeedConfig(name="wire_a", url="https://example.com/a.xml", role="wire", enabled=True),
                FeedConfig(name="wire_b", url="https://example.com/b.xml", role="wire", enabled=True),
            ],
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def item(
        self,
        *,
        guid: str,
        link: str,
        title: str,
        pub: str | None = "2026-11-18T03:00:00Z",
    ) -> FeedItem:
        return FeedItem(
            feed_name="wire_a",
            guid=guid,
            link=link,
            title=title,
            description="synthetic",
            pub_utc=parse_utc(pub) if pub else None,
            first_seen_utc=NOW,
        )

    def insert(self, item: FeedItem, feed: str = "wire_a") -> int:
        row_id = insert_item(self.conn, self.feed_ids[feed], item, now=NOW)
        self.assertIsNotNone(row_id)
        return int(row_id)

    def test_guid_duplicate(self) -> None:
        self.insert(self.item(guid="g-1", link="https://example.com/one", title="Gold rises"))
        decision = Deduper(self.conn).check(
            self.item(guid="g-1", link="https://example.com/two", title="Completely different")
        )
        self.assertTrue(decision.duplicate)
        self.assertEqual(decision.reason, "guid")

    def test_link_duplicate_including_trailing_slash(self) -> None:
        self.insert(self.item(guid="g-1", link="https://example.com/story", title="Gold rises"))
        decision = Deduper(self.conn).check(
            self.item(guid="g-2", link="https://example.com/story/", title="Other title")
        )
        self.assertTrue(decision.duplicate)
        self.assertEqual(decision.reason, "link")

    def test_exact_normalised_title_across_feeds(self) -> None:
        self.insert(self.item(guid="g-1", link="https://example.com/one", title="Gold jumps, as Fed signals"))
        decision = Deduper(self.conn).check(
            self.item(guid="g-2", link="https://example.com/two", title="gold jumps as fed signals")
        )
        self.assertTrue(decision.duplicate)
        self.assertEqual(decision.reason, "title")
        self.assertIn("exact", decision.detail)

    def test_near_duplicate_jaccard_fallback(self) -> None:
        self.insert(
            self.item(
                guid="g-1",
                link="https://example.com/one",
                title="Gold jumps as Fed signals a slower path for rates",
            )
        )
        decision = Deduper(self.conn).check(
            self.item(
                guid="g-2",
                link="https://example.com/two",
                title="Gold jumps as Fed signals a slower path for rates today",
            )
        )
        self.assertTrue(decision.duplicate)
        self.assertEqual(decision.reason, "title")
        self.assertIn("jaccard", decision.detail)

    def test_generic_word_does_not_collapse_headlines(self) -> None:
        self.insert(self.item(guid="g-1", link="https://example.com/one", title="Gold gains as Fed signals slower path"))
        decision = Deduper(self.conn).check(
            self.item(guid="g-2", link="https://example.com/two", title="Silver gains as Fed signals slower path")
        )
        self.assertFalse(decision.duplicate)

    def test_title_dedupe_outside_window_is_unique(self) -> None:
        old = self.item(
            guid="g-1",
            link="https://example.com/one",
            title="Gold jumps as Fed signals",
            pub=(NOW - timedelta(hours=40)).isoformat().replace("+00:00", "Z"),
        )
        self.insert(old)
        decision = Deduper(self.conn).check(
            self.item(guid="g-2", link="https://example.com/two", title="Gold jumps as Fed signals")
        )
        self.assertFalse(decision.duplicate)

    def test_undated_title_dedupe_uses_first_seen_window(self) -> None:
        self.insert(self.item(guid="g-1", link="https://example.com/one", title="Undated headline", pub=None))
        decision = Deduper(self.conn).check(
            self.item(guid="g-2", link="https://example.com/two", title="Undated headline", pub=None)
        )
        self.assertTrue(decision.duplicate)
        self.assertEqual(decision.reason, "title")

    def test_in_run_remember(self) -> None:
        deduper = Deduper(self.conn)
        first = self.item(guid="g-1", link="https://example.com/one", title="Gold jumps as Fed signals")
        self.assertFalse(deduper.check(first).duplicate)
        deduper.remember(first)
        self.assertEqual(
            deduper.check(self.item(guid="g-1", link="https://example.com/x", title="Different")).reason,
            "guid",
        )
        self.assertEqual(
            deduper.check(self.item(guid="g-2", link="https://example.com/y", title="Gold jumps as Fed signals")).reason,
            "title",
        )

    def test_conflict_reason_after_insert(self) -> None:
        item = self.item(guid="g-1", link="https://example.com/one", title="Gold jumps")
        self.insert(item)
        deduper = Deduper(self.conn)
        self.assertEqual(deduper.conflict_reason(item), "guid")

    def test_jaccard_helpers(self) -> None:
        self.assertEqual(token_set("Gold, jumps!"), frozenset({"gold", "jumps"}))
        self.assertEqual(jaccard(frozenset({"a", "b"}), frozenset({"a", "b"})), 1.0)
        self.assertEqual(jaccard(frozenset({"a"}), frozenset({"b"})), 0.0)


if __name__ == "__main__":
    unittest.main()
