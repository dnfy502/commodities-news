from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import _support  # noqa: F401
from test_context_common import add_item, context_config, make_conn, seed_feed

from commodities.context.ranking import news_window, select_headlines
from commodities.timeutil import parse_utc

WINDOW_START = "2026-11-10T05:00:00Z"
WINDOW_END = "2026-11-10T05:30:00Z"


class RankingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = make_conn(self.tmp)
        self.wire = seed_feed(self.conn, "synthetic_wire", "wire")
        self.fed = seed_feed(self.conn, "fed_monetary", "official")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _select(self, config, instrument: str = "gold"):
        return select_headlines(
            self.conn,
            instrument=instrument,
            window_start_utc=parse_utc(WINDOW_START),
            window_end_utc=parse_utc(WINDOW_END),
            config=config,
        )

    def test_window_is_inclusive_and_prefers_pub_time(self) -> None:
        config = context_config(self.tmp)
        add_item(self.conn, self.wire, guid="at-start", title="at lookback boundary",
                 pub="2026-11-10T02:00:00Z", first_seen="2026-11-10T02:01:00Z", commodities=["gold"])
        add_item(self.conn, self.wire, guid="too-old", title="one second too old",
                 pub="2026-11-10T01:59:59Z", first_seen="2026-11-10T02:00:01Z", commodities=["gold"])
        add_item(self.conn, self.wire, guid="at-end", title="at lookahead boundary",
                 pub="2026-11-10T06:00:00Z", first_seen="2026-11-10T06:01:00Z", commodities=["gold"])
        add_item(self.conn, self.wire, guid="too-new", title="one second too new",
                 pub="2026-11-10T06:00:01Z", first_seen="2026-11-10T06:00:02Z", commodities=["gold"])
        add_item(self.conn, self.wire, guid="backlog", title="backlog row",
                 pub="2026-11-10T05:10:00Z", first_seen="2026-11-10T05:11:00Z",
                 commodities=["gold"], is_backlog=True)
        # pub_utc is preferred: a pub outside the window is excluded even when
        # first_seen_utc is inside it.
        add_item(self.conn, self.wire, guid="pub-outside", title="pub outside first seen inside",
                 pub="2026-11-10T01:00:00Z", first_seen="2026-11-10T05:05:00Z", commodities=["gold"])
        add_item(self.conn, self.wire, guid="undated", title="undated but seen in window",
                 pub=None, first_seen="2026-11-10T05:12:00Z", commodities=["gold"])

        selection = self._select(config)
        titles = {item.title for item in selection.items}
        self.assertEqual(
            titles,
            {"at lookback boundary", "at lookahead boundary", "undated but seen in window"},
        )
        undated = next(item for item in selection.items if item.title.startswith("undated"))
        self.assertTrue(undated.undated)
        self.assertEqual(undated.effective_utc, parse_utc("2026-11-10T05:12:00Z"))
        self.assertEqual(undated.pub_utc, None)

    def test_backlog_excluded_even_for_official_feed(self) -> None:
        config = context_config(self.tmp)
        add_item(self.conn, self.fed, guid="fed-backlog", title="Fed backlog must go",
                 pub="2026-11-10T05:10:00Z", first_seen="2026-11-10T05:11:00Z",
                 commodities=[], is_backlog=True)
        self.assertEqual(self._select(config).items, ())

    def test_cap_keeps_fed_and_drops_lowest_non_fed(self) -> None:
        config = context_config(self.tmp, max_headlines=3)
        for index in range(5):
            add_item(
                self.conn,
                self.wire,
                guid=f"gold-{index}",
                title=f"gold item {index}",
                pub=f"2026-11-10T05:0{index + 1}:00Z",
                first_seen=f"2026-11-10T05:0{index + 1}:30Z",
                commodities=["gold"],
            )
        add_item(self.conn, self.fed, guid="fed-a", title="fed A",
                 pub="2026-11-10T05:20:00Z", first_seen="2026-11-10T05:21:00Z")
        add_item(self.conn, self.fed, guid="fed-b", title="fed B",
                 pub="2026-11-10T05:22:00Z", first_seen="2026-11-10T05:23:00Z")

        selection = self._select(config)
        self.assertEqual(len(selection.items), 3)
        self.assertEqual(selection.fed_count, 2)
        self.assertFalse(selection.cap_exceeded_by_fed)
        titles = [item.title for item in selection.items]
        self.assertIn("fed A", titles)
        self.assertIn("fed B", titles)
        self.assertIn("gold item 4", titles)
        self.assertNotIn("gold item 3", titles)
        self.assertNotIn("gold item 2", titles)

    def test_fed_can_exceed_the_cap_when_it_alone_is_larger(self) -> None:
        config = context_config(self.tmp, max_headlines=2)
        for index in range(3):
            add_item(self.conn, self.fed, guid=f"fed-{index}", title=f"fed {index}",
                     pub=f"2026-11-10T05:1{index}:00Z", first_seen=f"2026-11-10T05:1{index}:30Z")
        for index in range(2):
            add_item(self.conn, self.wire, guid=f"wire-{index}", title=f"wire {index}",
                     pub=f"2026-11-10T05:0{index}:00Z", first_seen=f"2026-11-10T05:0{index}:30Z",
                     commodities=["gold"])

        selection = self._select(config)
        self.assertEqual(len(selection.items), 3)
        self.assertEqual(selection.fed_count, 3)
        self.assertTrue(selection.cap_exceeded_by_fed)
        self.assertTrue(all(item.is_fed for item in selection.items))

    def test_tag_match_beats_recency_then_recency_then_id(self) -> None:
        config = context_config(self.tmp)
        add_item(self.conn, self.wire, guid="gold-old", title="gold old",
                 pub="2026-11-10T05:01:00Z", first_seen="2026-11-10T05:01:10Z", commodities=["gold"])
        add_item(self.conn, self.wire, guid="silver-new", title="silver new",
                 pub="2026-11-10T05:20:00Z", first_seen="2026-11-10T05:20:10Z", commodities=["silver"])
        add_item(self.conn, self.wire, guid="gold-new", title="gold new",
                 pub="2026-11-10T05:05:00Z", first_seen="2026-11-10T05:05:10Z", commodities=["gold"])
        add_item(self.conn, self.wire, guid="gold-tie-a", title="gold tie a",
                 pub="2026-11-10T05:05:00Z", first_seen="2026-11-10T05:05:20Z", commodities=["gold"])
        add_item(self.conn, self.wire, guid="gold-tie-b", title="gold tie b",
                 pub="2026-11-10T05:05:00Z", first_seen="2026-11-10T05:05:30Z", commodities=["gold"])

        titles = [item.title for item in self._select(config).items]
        self.assertEqual(
            titles,
            ["gold new", "gold tie a", "gold tie b", "gold old", "silver new"],
        )

    def test_theme_match_beats_untagged_wire_copy(self) -> None:
        config = context_config(self.tmp)
        add_item(self.conn, self.wire, guid="generic-new", title="generic wire copy",
                 pub="2026-11-10T05:20:00Z", first_seen="2026-11-10T05:20:30Z")
        add_item(self.conn, self.wire, guid="fed-old", title="Fed policy backdrop",
                 pub="2026-11-10T05:02:00Z", first_seen="2026-11-10T05:02:30Z", themes=["fed"])
        add_item(self.conn, self.wire, guid="opec-old", title="OPEC supply talk",
                 pub="2026-11-10T05:03:00Z", first_seen="2026-11-10T05:03:30Z", themes=["opec"])
        add_item(self.conn, self.wire, guid="gold-untagged-new", title="gold untagged latest",
                 pub="2026-11-10T05:25:00Z", first_seen="2026-11-10T05:25:30Z", commodities=["gold"])
        add_item(self.conn, self.wire, guid="gold-themed-old", title="gold themed older",
                 pub="2026-11-10T05:01:00Z", first_seen="2026-11-10T05:01:30Z",
                 commodities=["gold"], themes=["dollar"])

        titles = [item.title for item in self._select(config).items]
        self.assertEqual(
            titles,
            [
                "gold themed older",
                "gold untagged latest",
                "OPEC supply talk",
                "Fed policy backdrop",
                "generic wire copy",
            ],
        )

    def test_selection_is_deterministic(self) -> None:
        config = context_config(self.tmp, max_headlines=4)
        for index in range(8):
            add_item(self.conn, self.wire, guid=f"item-{index}", title=f"item {index}",
                     pub=f"2026-11-10T05:0{index}:00Z", first_seen=f"2026-11-10T05:0{index}:30Z",
                     commodities=["gold"] if index % 2 == 0 else ["silver"])
        first = [item.item_id for item in self._select(config).items]
        second = [item.item_id for item in self._select(config).items]
        self.assertEqual(first, second)

    def test_lookback_and_lookahead_are_configurable(self) -> None:
        config = context_config(self.tmp, news_lookback_hours=1, context_lookahead_minutes=10)
        add_item(self.conn, self.wire, guid="in-one-hour", title="in one hour",
                 pub="2026-11-10T04:00:00Z", first_seen="2026-11-10T04:00:30Z", commodities=["gold"])
        add_item(self.conn, self.wire, guid="out-one-hour", title="out one hour",
                 pub="2026-11-10T03:59:00Z", first_seen="2026-11-10T03:59:30Z", commodities=["gold"])
        add_item(self.conn, self.wire, guid="in-ten-min", title="in ten minutes",
                 pub="2026-11-10T05:40:00Z", first_seen="2026-11-10T05:40:30Z", commodities=["gold"])
        add_item(self.conn, self.wire, guid="out-ten-min", title="out ten minutes",
                 pub="2026-11-10T05:41:00Z", first_seen="2026-11-10T05:41:30Z", commodities=["gold"])

        self.assertEqual(
            {item.title for item in self._select(config).items},
            {"in one hour", "in ten minutes"},
        )
        window = news_window(parse_utc(WINDOW_START), parse_utc(WINDOW_END), config)
        self.assertEqual(window[0], parse_utc("2026-11-10T04:00:00Z"))
        self.assertEqual(window[1], parse_utc("2026-11-10T05:40:00Z"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
