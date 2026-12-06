"""Deterministic Markdown snapshot for the durable memory."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import _support  # noqa: F401
from test_context_common import add_item, make_conn, seed_feed

from commodities.memory.render import render_memory_markdown
from commodities.memory.store import apply_memory_ops, sweep_memory_facts
from commodities.timeutil import parse_utc, to_utc_iso

NOW = parse_utc("2026-11-20T00:00:00Z")


class MemoryRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = make_conn(self.tmp)
        self.feed = seed_feed(self.conn, "synthetic_wire")
        self.path = self.tmp / "var" / "state" / "memory.md"

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _add(self, *, scope: str, horizon: str, summary: str, sentiment: str = "neutral", guid: str) -> None:
        item = add_item(
            self.conn,
            self.feed,
            guid=guid,
            title=guid,
            pub=to_utc_iso(NOW),
            first_seen=to_utc_iso(NOW),
            commodities=["gold"],
        )
        counts = apply_memory_ops(
            self.conn,
            [
                {
                    "op": "ADD",
                    "scope": scope,
                    "horizon": horizon,
                    "sentiment": sentiment,
                    "summary": summary,
                    "source_item_id": item,
                }
            ],
            valid_item_ids=[item],
            item_pub_map={item: to_utc_iso(NOW)},
            now_utc=NOW,
        )
        self.assertEqual(counts["added"], 1, counts)

    def test_render_is_idempotent_and_human_readable(self) -> None:
        self._add(
            scope="MACRO",
            horizon="structural",
            sentiment="bullish",
            summary="The Fed has held policy rates at a high level.",
            guid="macro-1",
        )
        self._add(
            scope="gold",
            horizon="episodic",
            sentiment="bearish",
            summary="A major mine strike is disrupting supply.",
            guid="gold-1",
        )
        self._add(
            scope="crude",
            horizon="structural",
            sentiment="bearish",
            summary="OPEC+ quotas are being unwound slowly.",
            guid="crude-1",
        )
        # Force the crude fact stale (last confirmed 60 days ago).
        self.conn.execute(
            "UPDATE memory_facts SET last_confirmed_utc = ? WHERE scope = 'crude'",
            (to_utc_iso(NOW.replace(month=9, day=21)),),
        )
        self.conn.commit()
        sweep_memory_facts(self.conn, NOW, structural_stale_days=45)

        first = render_memory_markdown(self.conn, NOW, self.path)
        text = first.read_text(encoding="utf-8")
        second = render_memory_markdown(self.conn, NOW, self.path)
        self.assertEqual(text, second.read_text(encoding="utf-8"))

        self.assertIn(f"as_of: {to_utc_iso(NOW)}", text)
        self.assertIn("active:", text)
        self.assertIn("stale:", text)
        for scope in ("MACRO", "gold", "silver", "copper", "crude"):
            self.assertIn(f"## {scope}", text)
        self.assertIn("[STALE]", text)
        self.assertIn("The Fed has held policy rates", text)
        self.assertIn("A major mine strike", text)
        self.assertRegex(text, r"\[M\d+\]")
        self.assertIn("first seen", text)
        self.assertIn("confirmed", text)

    def test_empty_memory_still_renders_every_scope(self) -> None:
        render_memory_markdown(self.conn, NOW, self.path)
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("active: 0", text)
        self.assertIn("stale: 0", text)
        self.assertEqual(text.count("_No active facts._"), 5)

    def test_render_creates_parent_directories(self) -> None:
        self.assertFalse(self.path.parent.exists())
        render_memory_markdown(self.conn, NOW, self.path)
        self.assertTrue(self.path.is_file())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
