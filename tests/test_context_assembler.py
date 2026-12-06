from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import _support  # noqa: F401
from test_context_common import add_event, add_item, add_observation, add_ticks, context_config, make_conn, seed_feed

from commodities.context.assembler import (
    AssembledContext,
    build_context_pack,
    estimate_pack_tokens,
    estimate_tokens,
    fit_to_token_cap,
)
from commodities.models import (
    ContextDataPoint,
    ContextEvent,
    ContextItem,
    ContextPack,
    ContextTrigger,
    Trigger,
)
from commodities.timeutil import parse_utc

WINDOW_START = "2026-11-10T05:00:00Z"
WINDOW_END = "2026-11-10T05:30:00Z"
NOW = "2026-11-10T05:36:00Z"


def _item(item_id: str, *, text: str = "body", title: str | None = None) -> ContextItem:
    return ContextItem(
        id=item_id,
        source="synthetic_wire",
        pub_utc=parse_utc("2026-11-10T05:10:00Z"),
        seen_utc=parse_utc("2026-11-10T05:11:00Z"),
        title=title or f"title {item_id}",
        text=text,
    )


def _base_pack(items: tuple[ContextItem, ...]) -> ContextPack:
    return ContextPack(
        trigger=ContextTrigger(
            instrument="gold",
            move_pct=-1.4,
            window_start_utc=parse_utc(WINDOW_START),
            window_end_utc=parse_utc(WINDOW_END),
        ),
        prices=(),
        items=items,
        data=(
            ContextDataPoint(
                id="D1",
                series="comex_gold_registered_oz",
                value=995000.0,
                as_of_utc=parse_utc("2026-11-09T23:00:00Z"),
                unit="oz",
                change=-10000.0,
                source="cme",
            ),
        ),
        events=(
            ContextEvent(
                id="E1",
                name="FOMC statement",
                time_utc=parse_utc("2026-11-10T05:20:00Z"),
                kind="fomc:just_passed",
            ),
        ),
    )


class TokenFitTests(unittest.TestCase):
    def test_estimator_formula(self) -> None:
        self.assertEqual(estimate_tokens(""), 0)
        self.assertEqual(estimate_tokens("abc"), 1)
        self.assertEqual(estimate_tokens("abcd"), 2)
        self.assertEqual(estimate_tokens("x" * 35), 10)
        self.assertEqual(estimate_tokens("x" * 36), 11)

    def test_exact_boundary_keeps_everything_and_one_under_drops(self) -> None:
        pack = _base_pack((_item("H1"), _item("H2"), _item("H3", text="x" * 400)))
        exact = estimate_pack_tokens(pack)
        at_cap = fit_to_token_cap(pack, token_cap=exact)
        self.assertEqual(at_cap.tokens_estimated, exact)
        self.assertEqual(at_cap.pack, pack)
        self.assertEqual(at_cap.dropped_ids, ())

        under = fit_to_token_cap(pack, token_cap=exact - 1)
        self.assertEqual(under.pack.items, (_item("H1"), _item("H2")))
        self.assertEqual(under.dropped_ids, ("H3",))
        self.assertLessEqual(under.tokens_estimated, exact - 1)

    def test_lowest_rank_is_dropped_first(self) -> None:
        items = tuple(_item(f"H{index}", text="y" * 300) for index in range(1, 6))
        pack = _base_pack(items)
        two_item_pack = _base_pack((items[0], items[1]))
        cap = estimate_pack_tokens(two_item_pack)

        fitted = fit_to_token_cap(pack, token_cap=cap)
        self.assertEqual([item.id for item in fitted.pack.items], ["H1", "H2"])
        self.assertEqual(fitted.dropped_ids, ("H5", "H4", "H3"))
        self.assertEqual(fitted.warnings, ())

    def test_fed_headlines_are_protected_until_no_non_fed_remains(self) -> None:
        items = (
            _item("H1", title="non-fed one"),
            _item("H2", title="non-fed two"),
            _item("H3", title="fed three", text="z" * 400),
            _item("H4", title="non-fed four"),
        )
        pack = _base_pack(items)
        target = _base_pack((items[0], replace(items[2], id="H2")))
        cap = estimate_pack_tokens(target)

        fitted = fit_to_token_cap(pack, token_cap=cap, protected_ids={"H3"})
        self.assertEqual([item.title for item in fitted.pack.items], ["non-fed one", "fed three"])
        self.assertEqual([item.id for item in fitted.pack.items], ["H1", "H2"])
        self.assertEqual(fitted.dropped_ids, ("H4", "H2"))

    def test_structured_data_is_never_truncated(self) -> None:
        pack = _base_pack((_item("H1"), _item("H2")))
        fitted = fit_to_token_cap(pack, token_cap=1)
        self.assertEqual(fitted.pack.items, ())
        self.assertEqual(fitted.pack.data, pack.data)
        self.assertEqual(fitted.pack.events, pack.events)
        self.assertEqual(fitted.pack.trigger, pack.trigger)
        self.assertGreater(fitted.tokens_estimated, 1)
        self.assertTrue(any("structured data" in warning for warning in fitted.warnings))


class AssemblerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = make_conn(self.tmp)
        self.wire = seed_feed(self.conn, "synthetic_wire", "wire")
        self.fed = seed_feed(self.conn, "fed_monetary", "official")
        self.config = context_config(self.tmp)

        add_item(
            self.conn,
            self.wire,
            guid="gold-1",
            title="Gold slips",
            description="Gold fell as the dollar firmed.",
            pub="2026-11-10T05:05:00Z",
            first_seen="2026-11-10T05:06:00Z",
            commodities=["gold"],
        )
        add_item(
            self.conn,
            self.fed,
            guid="fed-1",
            title="FOMC statement",
            description="Official statement.",
            pub="2026-11-10T05:18:00Z",
            first_seen="2026-11-10T05:19:00Z",
        )
        add_item(
            self.conn,
            self.wire,
            guid="undated-1",
            title="Undated item",
            description="No publication time.",
            pub=None,
            first_seen="2026-11-10T05:22:00Z",
            commodities=["gold"],
        )
        add_item(
            self.conn,
            self.wire,
            guid="backlog-1",
            title="Backlog item",
            description="Must be excluded.",
            pub="2026-11-10T05:10:00Z",
            first_seen="2026-11-10T05:11:00Z",
            commodities=["gold"],
            is_backlog=True,
        )
        add_observation(
            self.conn,
            series="comex_gold_registered_oz",
            as_of="2026-11-08T23:00:00Z",
            value=1005000.0,
            unit="oz",
            source="cme",
        )
        add_observation(
            self.conn,
            series="comex_gold_registered_oz",
            as_of="2026-11-09T23:00:00Z",
            value=995000.0,
            unit="oz",
            source="cme",
        )
        add_event(
            self.conn,
            name="FOMC statement",
            scheduled="2026-11-10T05:20:00Z",
            kind="fomc",
            instruments=["gold", "silver"],
        )
        add_ticks(
            self.conn,
            [
                ("silver", "2026-11-10T05:00:00Z", 100000.0, "kite:SILVER25DECFUT"),
                ("silver", "2026-11-10T05:30:00Z", 98000.0, "kite:SILVER25DECFUT"),
            ],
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

    def test_basic_pack_shape_ids_and_round_trip(self) -> None:
        assembled = build_context_pack(self.conn, self._trigger(), config=self.config, now=NOW)
        self.assertIsInstance(assembled, AssembledContext)
        pack = assembled.pack
        self.assertEqual(pack.trigger.instrument, "gold")
        self.assertEqual(pack.trigger.move_pct, -1.4)
        self.assertEqual(pack.trigger.window_start_utc, parse_utc(WINDOW_START))
        self.assertEqual([price.instrument for price in pack.prices], ["silver"])
        self.assertAlmostEqual(pack.prices[0].move_pct, -2.0)

        ids = [item.id for item in pack.items] + [d.id for d in pack.data] + [e.id for e in pack.events]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all(item.id.startswith("H") for item in pack.items))
        self.assertEqual([item.id for item in pack.items], [f"H{i + 1}" for i in range(len(pack.items))])
        self.assertEqual([d.id for d in pack.data], ["D1"])
        self.assertEqual([e.id for e in pack.events], ["E1"])
        self.assertEqual(pack.events[0].kind, "fomc:just_passed")

        restored = ContextPack.from_json(pack.to_json())
        self.assertEqual(restored, pack)
        self.assertEqual(restored.to_dict(), pack.to_dict())

        payload = assembled.to_dict()
        self.assertEqual(payload["pack"]["trigger"]["instrument"], "gold")
        self.assertEqual(payload["tokens_estimated"], assembled.tokens_estimated)
        self.assertEqual(payload["headlines_included"], len(pack.items))
        self.assertEqual(
            payload["items_dropped"],
            assembled.headlines_considered - assembled.headlines_included,
        )

    def test_headline_only_round_trips_through_the_stored_pack(self) -> None:
        pack = ContextPack(
            ContextTrigger("gold", -1.4, parse_utc(WINDOW_START), parse_utc(WINDOW_END)),
            items=(
                ContextItem(
                    "H1",
                    "Wire",
                    parse_utc(WINDOW_START),
                    parse_utc(WINDOW_START),
                    "Gold falls",
                    "",
                    True,
                ),
            ),
        )
        restored = ContextPack.from_json(pack.to_json())
        self.assertTrue(restored.items[0].headline_only)

    def test_undated_item_is_marked_in_text(self) -> None:
        assembled = build_context_pack(self.conn, self._trigger(), config=self.config, now=NOW)
        undated = next(item for item in assembled.pack.items if item.title == "Undated item")
        self.assertTrue(undated.text.startswith("[undated: no publish time; using first-seen time"))
        self.assertEqual(undated.pub_utc, parse_utc("2026-11-10T05:22:00Z"))
        self.assertEqual(undated.seen_utc, parse_utc("2026-11-10T05:22:00Z"))

    def test_dict_trigger_window_forms(self) -> None:
        shapes = [
            {
                "instrument": "gold",
                "kind": "price",
                "return_pct": -1.4,
                "window_utc": [WINDOW_START, WINDOW_END],
            },
            {
                "instrument": "gold",
                "move_pct": -1.4,
                "window": {"start": WINDOW_START, "end": WINDOW_END},
            },
            {
                "instrument": "gold",
                "return_pct": -1.4,
                "window_start_utc": WINDOW_START,
                "window_end_utc": WINDOW_END,
            },
        ]
        for trigger in shapes:
            with self.subTest(trigger=trigger):
                assembled = build_context_pack(self.conn, trigger, config=self.config, now=NOW)
                self.assertEqual(assembled.pack.trigger.instrument, "gold")
                self.assertEqual(assembled.pack.trigger.move_pct, -1.4)

    def test_backward_window_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            build_context_pack(
                self.conn,
                {
                    "instrument": "gold",
                    "return_pct": -1.4,
                    "window_start_utc": WINDOW_END,
                    "window_end_utc": WINDOW_START,
                },
                config=self.config,
                now=NOW,
            )

    def test_token_cap_truncates_only_headlines_and_reports(self) -> None:
        config = context_config(self.tmp, context_token_cap=1)
        assembled = build_context_pack(self.conn, self._trigger(), config=config, now=NOW)
        self.assertEqual(assembled.pack.items, ())
        self.assertEqual(len(assembled.pack.data), 1)
        self.assertEqual(len(assembled.pack.events), 1)
        self.assertEqual(assembled.pack.trigger.instrument, "gold")
        self.assertGreater(assembled.headlines_considered, 0)
        self.assertEqual(assembled.headlines_included, 0)
        self.assertEqual(assembled.items_dropped, assembled.headlines_considered)
        self.assertGreater(assembled.tokens_estimated, 1)
        self.assertTrue(any("context_token_cap" in warning for warning in assembled.warnings))

    def test_large_cap_keeps_headlines(self) -> None:
        assembled = build_context_pack(self.conn, self._trigger(), config=self.config, now=NOW)
        self.assertEqual(assembled.items_dropped, 0)
        self.assertLess(assembled.tokens_estimated, 24000)
        self.assertGreaterEqual(len(assembled.pack.items), 3)

    def test_build_is_read_only(self) -> None:
        from commodities.db import count_rows

        tables = ("items", "price_ticks", "observations", "events", "triggers", "analyses")
        before = {table: count_rows(self.conn, table) for table in tables}
        assembled = build_context_pack(self.conn, self._trigger(), config=self.config, now=NOW)
        after = {table: count_rows(self.conn, table) for table in tables}
        self.assertEqual(before, after)
        self.assertGreater(len(assembled.pack.items), 0)

    def test_fed_cap_warning_is_surfaced(self) -> None:
        for index in range(2):
            add_item(
                self.conn,
                self.fed,
                guid=f"fed-extra-{index}",
                title=f"Fed extra {index}",
                description="Official.",
                pub=f"2026-11-10T05:2{index}:00Z",
                first_seen=f"2026-11-10T05:2{index}:30Z",
            )
        config = context_config(self.tmp, max_headlines=1)
        assembled = build_context_pack(self.conn, self._trigger(), config=config, now=NOW)
        self.assertGreaterEqual(len(assembled.pack.items), 3)
        self.assertTrue(any("max_headlines=1 exceeded" in warning for warning in assembled.warnings))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
