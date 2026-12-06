"""Memory-fact lifecycle: TTL sweep, confirm/supersede/expire and safety."""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import _support  # noqa: F401
from test_context_common import add_item, make_conn, seed_feed

from commodities.memory.store import (
    apply_memory_ops,
    get_active_facts,
    get_last_processed_item_id,
    set_last_processed_item_id,
    sweep_memory_facts,
)
from commodities.timeutil import parse_utc, to_utc_iso

NOW = parse_utc("2026-11-20T00:00:00Z")


class MemoryStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = make_conn(self.tmp)
        self.feed = seed_feed(self.conn, "synthetic_wire")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _item(self, guid: str, *, days_ago: int) -> int:
        published = NOW - timedelta(days=days_ago)
        item_id = add_item(
            self.conn,
            self.feed,
            guid=guid,
            title=guid,
            pub=to_utc_iso(published),
            first_seen=to_utc_iso(published),
            commodities=["gold"],
        )
        assert item_id is not None
        return item_id

    def _add(
        self,
        *,
        scope: str,
        horizon: str,
        summary: str,
        sentiment: str = "neutral",
        days_ago: int = 0,
    ) -> int:
        item_id = self._item(f"item-{summary[:20]}-{scope}-{horizon}", days_ago=days_ago)
        counts = apply_memory_ops(
            self.conn,
            [
                {
                    "op": "ADD",
                    "scope": scope,
                    "horizon": horizon,
                    "sentiment": sentiment,
                    "summary": summary,
                    "source_item_id": item_id,
                }
            ],
            valid_item_ids=[item_id],
            item_pub_map={item_id: to_utc_iso(NOW - timedelta(days=days_ago))},
            now_utc=NOW,
        )
        self.assertEqual(counts["added"], 1, counts)
        return int(self.conn.execute("SELECT MAX(id) FROM memory_facts").fetchone()[0])

    def _status(self, fact_id: int) -> tuple[str, str | None]:
        row = self.conn.execute(
            "SELECT status, superseded_by FROM memory_facts WHERE id = ?", (fact_id,)
        ).fetchone()
        return str(row["status"]), row["superseded_by"]

    def test_ttl_expires_episodic_and_transient_but_only_stales_structural(self) -> None:
        episodic = self._add(
            scope="gold", horizon="episodic", summary="Strike at a major mine.", days_ago=15
        )
        transient = self._add(
            scope="crude", horizon="transient", summary="Rumour of a small outage.", days_ago=4
        )
        old_structural = self._add(
            scope="MACRO", horizon="structural", summary="Fed policy rate held high.", days_ago=60
        )
        fresh_structural = self._add(
            scope="gold", horizon="structural", summary="Official sector demand is firm.", days_ago=10
        )

        changed = sweep_memory_facts(self.conn, NOW, structural_stale_days=45)

        self.assertEqual(changed, 3)
        self.assertEqual(self._status(episodic)[0], "expired")
        self.assertEqual(self._status(transient)[0], "expired")
        self.assertEqual(self._status(old_structural)[0], "stale")
        self.assertEqual(self._status(fresh_structural)[0], "active")

    def test_structural_fact_is_never_auto_expired(self) -> None:
        fact_id = self._add(
            scope="MACRO",
            horizon="structural",
            summary="Tariff regime remains in force.",
            days_ago=1000,
        )
        self.assertEqual(sweep_memory_facts(self.conn, NOW, structural_stale_days=45), 1)
        status = self._status(fact_id)[0]
        self.assertEqual(status, "stale")
        self.assertNotEqual(status, "expired")

    def test_confirm_refreshes_unstales_and_extends_the_ttl(self) -> None:
        stale = self._add(
            scope="MACRO", horizon="structural", summary="Central bank balance sheet is large.", days_ago=60
        )
        episodic = self._add(
            scope="gold", horizon="episodic", summary="Port congestion is easing.", days_ago=13
        )
        sweep_memory_facts(self.conn, NOW, structural_stale_days=45)
        self.assertEqual(self._status(stale)[0], "stale")
        self.assertEqual(self._status(episodic)[0], "active")

        counts = apply_memory_ops(
            self.conn,
            [{"op": "CONFIRM", "id": stale}, {"op": "CONFIRM", "fact_id": f"M{episodic}"}],
            valid_item_ids=[],
            item_pub_map={},
            now_utc=NOW,
        )
        self.assertEqual(counts["confirmed"], 2, counts)

        stale_row = self.conn.execute("SELECT * FROM memory_facts WHERE id = ?", (stale,)).fetchone()
        self.assertEqual(stale_row["status"], "active")
        self.assertEqual(stale_row["last_confirmed_utc"], to_utc_iso(NOW))
        self.assertIsNone(stale_row["expires_at_utc"])

        episodic_row = self.conn.execute(
            "SELECT * FROM memory_facts WHERE id = ?", (episodic,)
        ).fetchone()
        self.assertEqual(episodic_row["status"], "active")
        self.assertEqual(
            episodic_row["expires_at_utc"], to_utc_iso(NOW + timedelta(days=14))
        )

    def test_supersede_chain_keeps_both_rows_and_points_forward(self) -> None:
        old_id = self._add(
            scope="crude",
            horizon="episodic",
            summary="OPEC+ kept its existing production quotas.",
            days_ago=2,
        )
        new_item = self._item("new-opec-item", days_ago=0)
        counts = apply_memory_ops(
            self.conn,
            [
                {
                    "op": "SUPERSEDE",
                    "id": old_id,
                    "scope": "crude",
                    "horizon": "episodic",
                    "sentiment": "bearish",
                    "summary": "OPEC+ announced higher production quotas.",
                    "source_item_id": new_item,
                }
            ],
            valid_item_ids=[new_item],
            item_pub_map={new_item: to_utc_iso(NOW)},
            now_utc=NOW,
        )
        self.assertEqual(counts["superseded"], 1, counts)
        old_status, superseded_by = self._status(old_id)
        self.assertEqual(old_status, "superseded")
        self.assertIsNotNone(superseded_by)
        new_row = self.conn.execute(
            "SELECT * FROM memory_facts WHERE id = ?", (superseded_by,)
        ).fetchone()
        self.assertEqual(new_row["status"], "active")
        self.assertEqual(new_row["summary"], "OPEC+ announced higher production quotas.")
        self.assertEqual(
            int(self.conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0]), 2
        )

    def test_expire_marks_the_fact_without_deleting_it(self) -> None:
        fact_id = self._add(
            scope="silver", horizon="episodic", summary="Industrial demand was temporarily weak."
        )
        counts = apply_memory_ops(
            self.conn, [{"op": "EXPIRE", "id": fact_id}], valid_item_ids=[], item_pub_map={}, now_utc=NOW
        )
        self.assertEqual(counts["expired"], 1, counts)
        self.assertEqual(self._status(fact_id)[0], "expired")
        self.assertEqual(
            int(self.conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0]), 1
        )

    def test_duplicate_active_summary_is_skipped(self) -> None:
        first = self._add(
            scope="gold", horizon="structural", summary="Real yields remain elevated."
        )
        item = self._item("duplicate-item", days_ago=0)
        counts = apply_memory_ops(
            self.conn,
            [
                {
                    "op": "ADD",
                    "scope": "gold",
                    "horizon": "structural",
                    "sentiment": "bearish",
                    "summary": "  real   YIELDS remain elevated. ",
                    "source_item_id": item,
                }
            ],
            valid_item_ids=[item],
            item_pub_map={item: to_utc_iso(NOW)},
            now_utc=NOW,
        )
        self.assertEqual(counts["added"], 0, counts)
        self.assertEqual(counts["skipped"], 1, counts)
        self.assertEqual(
            int(self.conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0]), 1
        )
        self.assertEqual(self._status(first)[0], "active")

    def test_paraphrase_near_duplicate_is_skipped_and_refreshed(self) -> None:
        fact_id = self._add(
            scope="copper",
            horizon="episodic",
            summary="A major mine strike is disrupting copper supply.",
            days_ago=5,
        )
        newer = self._item("paraphrase-item", days_ago=0)
        with self.assertLogs("commodities.memory.store", level="WARNING") as captured:
            counts = apply_memory_ops(
                self.conn,
                [
                    {
                        "op": "ADD",
                        "scope": "copper",
                        "horizon": "episodic",
                        "sentiment": "bullish",
                        "summary": "A major mine strike disrupts copper supply.",
                        "source_item_id": newer,
                    }
                ],
                valid_item_ids=[newer],
                item_pub_map={newer: to_utc_iso(NOW)},
                now_utc=NOW + timedelta(hours=1),
            )
        self.assertEqual(counts["added"], 0, counts)
        self.assertEqual(counts["skipped"], 1, counts)
        self.assertEqual(
            int(self.conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0]), 1
        )
        self.assertTrue(any(f"fact {fact_id}" in line for line in captured.output))
        row = self.conn.execute(
            "SELECT * FROM memory_facts WHERE id = ?", (fact_id,)
        ).fetchone()
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["last_confirmed_utc"], to_utc_iso(NOW))
        self.assertEqual(
            row["expires_at_utc"], to_utc_iso(NOW + timedelta(days=14))
        )

    def test_identical_event_across_macro_and_commodity_is_skipped(self) -> None:
        self._add(
            scope="MACRO",
            horizon="episodic",
            summary="Strait of Hormuz tanker attacks disrupt crude shipping.",
            days_ago=1,
        )
        item = self._item("cross-scope-item", days_ago=0)
        counts = apply_memory_ops(
            self.conn,
            [
                {
                    "op": "ADD",
                    "scope": "crude",
                    "horizon": "episodic",
                    "sentiment": "bearish",
                    "summary": "Strait of Hormuz tanker attacks disrupt crude shipping.",
                    "source_item_id": item,
                }
            ],
            valid_item_ids=[item],
            item_pub_map={item: to_utc_iso(NOW)},
            now_utc=NOW,
        )
        self.assertEqual(counts["added"], 0, counts)
        self.assertEqual(
            int(self.conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0]), 1
        )

    def test_malformed_ops_are_skipped_never_fatal(self) -> None:
        counts = apply_memory_ops(
            self.conn,
            [
                None,
                "ADD",
                {"op": "ADD", "scope": "platinum", "horizon": "structural", "sentiment": "bullish", "summary": "x"},
                {"op": "ADD", "scope": "gold", "horizon": "weekly", "sentiment": "bullish", "summary": "x"},
                {"op": "ADD", "scope": "gold", "horizon": "structural", "sentiment": "up", "summary": "x"},
                {"op": "ADD", "scope": "gold", "horizon": "structural", "sentiment": "bullish", "summary": ""},
                {"op": "ADD", "scope": "gold", "horizon": "structural", "sentiment": "bullish", "summary": "ok", "source_item_id": 99999},
                {"op": "CONFIRM"},
                {"op": "CONFIRM", "id": 99999},
                {"op": "SUPERSEDE"},
                {"op": "EXPIRE", "id": "not-a-fact"},
                {"op": "NOPE"},
                {},
            ],
            valid_item_ids=[1],
            item_pub_map={1: to_utc_iso(NOW)},
            now_utc=NOW,
        )
        self.assertEqual(counts["total"], 13)
        self.assertEqual(counts["applied"], 0)
        self.assertEqual(counts["skipped"], 13)
        self.assertEqual(
            int(self.conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0]), 0
        )

        # A non-list payload is also a clean no-op.
        self.assertEqual(
            apply_memory_ops(self.conn, {"op": "ADD"}, [], {}, NOW)["skipped"], 1
        )

    def test_get_active_facts_filters_orders_and_limits(self) -> None:
        self._add(scope="gold", horizon="transient", summary="Transient blip.", days_ago=1)
        self._add(scope="gold", horizon="episodic", summary="Episodic strike.", days_ago=2)
        self._add(scope="MACRO", horizon="structural", summary="Structural policy.", days_ago=30)
        self._add(scope="silver", horizon="structural", summary="Silver supply.", days_ago=3)
        sweep_memory_facts(self.conn, NOW, structural_stale_days=10)

        gold = get_active_facts(self.conn, scopes=("gold", "MACRO"), now_utc=NOW)
        self.assertEqual(
            [fact["horizon"] for fact in gold],
            ["structural", "episodic", "transient"],
        )
        self.assertTrue(all(fact["scope"] in ("gold", "MACRO") for fact in gold))
        self.assertEqual(len(get_active_facts(self.conn, now_utc=NOW, limit=2)), 2)

    def test_confirm_can_reactivate_an_expired_fact(self) -> None:
        fact_id = self._add(
            scope="gold", horizon="transient", summary="Minor rumour was dismissed.", days_ago=5
        )
        sweep_memory_facts(self.conn, NOW, structural_stale_days=45)
        self.assertEqual(self._status(fact_id)[0], "expired")
        counts = apply_memory_ops(
            self.conn, [{"op": "CONFIRM", "id": fact_id}], [], {}, NOW
        )
        self.assertEqual(counts["confirmed"], 1, counts)
        self.assertEqual(self._status(fact_id)[0], "active")

    def test_get_active_facts_accepts_a_single_scope_string(self) -> None:
        self._add(scope="gold", horizon="structural", summary="Gold-specific fact.")
        self._add(scope="MACRO", horizon="structural", summary="Macro fact.")
        facts = get_active_facts(self.conn, scopes="gold", now_utc=NOW)
        self.assertEqual([fact["scope"] for fact in facts], ["gold"])

    def test_cursor_helpers_round_trip(self) -> None:
        self.assertIsNone(get_last_processed_item_id(self.conn))
        set_last_processed_item_id(self.conn, 42, NOW)
        self.assertEqual(get_last_processed_item_id(self.conn), 42)
        set_last_processed_item_id(self.conn, 43, NOW)
        self.assertEqual(get_last_processed_item_id(self.conn), 43)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
