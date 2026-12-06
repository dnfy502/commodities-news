"""ContextPack.background: assembler caps, M refs and replay compatibility."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import _support  # noqa: F401
from test_context_common import add_item, context_config, make_conn, seed_feed

from commodities.config import MemoryConfig
from commodities.context.assembler import build_context_pack
from commodities.memory.store import apply_memory_ops
from commodities.models import ContextMemory, ContextPack, Trigger
from commodities.timeutil import parse_utc

WINDOW_START = "2026-11-10T05:00:00Z"
WINDOW_END = "2026-11-10T05:30:00Z"
NOW = parse_utc("2026-11-10T05:36:00Z")


class MemoryContextTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = make_conn(self.tmp)
        self.wire = seed_feed(self.conn, "synthetic_wire", "wire")
        self.config = context_config(self.tmp)
        add_item(
            self.conn,
            self.wire,
            guid="gold-fresh",
            title="Gold slips",
            description="Gold fell as the dollar firmed.",
            pub="2026-11-10T05:05:00Z",
            first_seen="2026-11-10T05:06:00Z",
            commodities=["gold"],
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _trigger(self) -> Trigger:
        return Trigger(
            instrument="gold",
            kind="price",
            window_start_utc=parse_utc(WINDOW_START),
            window_end_utc=parse_utc(WINDOW_END),
            return_pct=-1.4,
            threshold_used=0.6,
        )

    def _fact(self, scope: str, horizon: str, summary: str, sentiment: str = "neutral") -> int:
        counts = apply_memory_ops(
            self.conn,
            [
                {
                    "op": "ADD",
                    "scope": scope,
                    "horizon": horizon,
                    "sentiment": sentiment,
                    "summary": summary,
                }
            ],
            valid_item_ids=[],
            item_pub_map={},
            now_utc=NOW,
        )
        self.assertEqual(counts["added"], 1, counts)
        return int(self.conn.execute("SELECT MAX(id) FROM memory_facts").fetchone()[0])

    def test_background_refs_come_from_the_instrument_and_macro_scopes(self) -> None:
        gold_structural = self._fact("gold", "structural", "Official-sector gold demand is firm.", "bullish")
        macro_structural = self._fact("MACRO", "structural", "The Fed has held rates high.", "bearish")
        gold_episodic = self._fact("gold", "episodic", "A mine strike is disrupting supply.", "bullish")
        self._fact("silver", "structural", "Silver supply is tight.", "bullish")

        pack = build_context_pack(self.conn, self._trigger(), config=self.config, now=NOW).pack

        # Refs are DB-backed and stable, not positional.
        self.assertEqual(
            [memory.ref for memory in pack.background],
            [f"M{gold_structural}", f"M{macro_structural}", f"M{gold_episodic}"],
        )
        self.assertEqual(
            {memory.scope for memory in pack.background},
            {"gold", "MACRO"},
        )
        self.assertEqual(pack.background[0].horizon, "structural")
        self.assertEqual(pack.background[-1].horizon, "episodic")
        # The fresh headline is still separate from the backdrop.
        self.assertEqual([item.id for item in pack.items], ["H1"])

    def test_unlimited_count_cap_includes_every_instrument_and_macro_fact(self) -> None:
        gold_ids = [
            self._fact("gold", "structural", "Central banks keep adding bullion to official reserves."),
            self._fact("gold", "structural", "South African mine output has fallen for a third year."),
            self._fact("gold", "structural", "Indian jewellery demand weakened after the festival."),
        ]
        macro_id = self._fact("MACRO", "structural", "The dollar remains firm against major peers.")
        episodic_id = self._fact("gold", "episodic", "A port strike is delaying refined shipments.")
        config = replace(self.config, memory=MemoryConfig(max_pack_facts=0, token_cap=20000))

        pack = build_context_pack(self.conn, self._trigger(), config=config, now=NOW).pack

        self.assertEqual(len(pack.background), 5)
        self.assertEqual(
            {memory.ref for memory in pack.background},
            {f"M{fact_id}" for fact_id in (*gold_ids, macro_id, episodic_id)},
        )
        self.assertEqual(
            {memory.scope for memory in pack.background},
            {"gold", "MACRO"},
        )
        self.assertEqual(
            [memory.horizon for memory in pack.background].count("episodic"), 1
        )

    def test_small_count_cap_still_reserves_macro_and_episodic(self) -> None:
        for summary in (
            "Central banks keep adding bullion to official reserves.",
            "South African mine output has fallen for a third year.",
            "Indian jewellery demand weakened after the festival.",
            "Recycling supply remains constrained by collection costs.",
            "Real yields stayed elevated through the quarter.",
            "Exchange-traded fund holdings declined steadily.",
        ):
            self._fact("gold", "structural", summary)
        self._fact("MACRO", "structural", "The Fed has held policy rates high.")
        self._fact("gold", "episodic", "A mine strike is disrupting supply.")
        config = replace(self.config, memory=MemoryConfig(max_pack_facts=3, token_cap=20000))

        pack = build_context_pack(self.conn, self._trigger(), config=config, now=NOW).pack

        self.assertEqual(len(pack.background), 3)
        self.assertEqual(
            {(memory.scope, memory.horizon) for memory in pack.background},
            {("gold", "structural"), ("MACRO", "structural"), ("gold", "episodic")},
        )

    def test_max_pack_facts_caps_the_background(self) -> None:
        for summary in (
            "Central banks keep adding bullion to official reserves.",
            "South African mine output has fallen for a third year.",
            "Indian jewellery demand weakened after the festival.",
            "Recycling supply remains constrained by collection costs.",
        ):
            self._fact("gold", "structural", summary)
        config = replace(self.config, memory=MemoryConfig(max_pack_facts=2, token_cap=20000))
        pack = build_context_pack(self.conn, self._trigger(), config=config, now=NOW).pack
        self.assertEqual(len(pack.background), 2)

    def test_token_cap_drops_background_without_dropping_fresh_evidence(self) -> None:
        for summary in (
            "Central banks keep adding bullion to official reserves.",
            "South African mine output has fallen for a third year.",
            "Indian jewellery demand weakened after the festival.",
            "Recycling supply remains constrained by collection costs.",
        ):
            self._fact("gold", "structural", summary)
        config = replace(self.config, memory=MemoryConfig(max_pack_facts=0, token_cap=1))
        pack = build_context_pack(self.conn, self._trigger(), config=config, now=NOW).pack
        self.assertEqual(pack.background, ())
        self.assertEqual(len(pack.items), 1)

    def test_background_survives_the_headline_token_fit(self) -> None:
        self._fact("gold", "structural", "Official-sector gold demand is firm.")
        config = replace(
            self.config,
            memory=MemoryConfig(max_pack_facts=0, token_cap=20000),
        )
        config = replace(config, limits=replace(config.limits, context_token_cap=1))
        assembled = build_context_pack(self.conn, self._trigger(), config=config, now=NOW)
        self.assertEqual(assembled.pack.items, ())
        self.assertEqual(len(assembled.pack.background), 1)
        self.assertTrue(any("context_token_cap" in warning for warning in assembled.warnings))

    def test_pack_round_trip_keeps_background(self) -> None:
        self._fact("gold", "structural", "Official-sector gold demand is firm.", "bullish")
        pack = build_context_pack(self.conn, self._trigger(), config=self.config, now=NOW).pack
        restored = ContextPack.from_json(pack.to_json())
        self.assertEqual(restored, pack)
        self.assertEqual(restored.to_dict(), pack.to_dict())
        self.assertEqual(restored.background[0].fact_id, pack.background[0].fact_id)

    def test_historical_v4_context_json_without_background_still_parses(self) -> None:
        pack = build_context_pack(self.conn, self._trigger(), config=self.config, now=NOW).pack
        payload = json.loads(pack.to_json())
        payload.pop("background", None)
        old = json.dumps(payload, ensure_ascii=False, sort_keys=True)

        restored = ContextPack.from_json(old)
        self.assertEqual(restored.background, ())
        self.assertEqual(restored.items, pack.items)
        self.assertEqual(restored.trigger, pack.trigger)
        self.assertEqual(restored.to_dict()["background"], [])

    def test_context_memory_dataclass_validates_and_serialises(self) -> None:
        memory = ContextMemory(
            ref="M1",
            fact_id=3,
            scope="gold",
            horizon="structural",
            sentiment="bullish",
            summary="Official-sector demand is firm.",
            status="active",
            first_seen_utc=parse_utc("2026-11-01T00:00:00Z"),
            last_confirmed_utc=parse_utc("2026-11-10T00:00:00Z"),
        )
        self.assertIsNone(memory.to_dict()["expires_at_utc"])
        restored = ContextMemory.from_dict(memory.to_dict())
        self.assertEqual(restored, memory)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
