from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import _support  # noqa: F401
from test_context_common import FOUR_INSTRUMENTS, add_ticks, context_config, make_conn

from commodities.context.prices import (
    CURRENCY_MATERIAL_PCT,
    USDINR_INSTRUMENT,
    compute_other_moves,
    currency_note,
)
from commodities.timeutil import parse_utc

WINDOW_START = "2026-11-10T05:00:00Z"
WINDOW_END = "2026-11-10T05:30:00Z"


class OtherMoveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = make_conn(self.tmp)
        self.config = context_config(self.tmp)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _moves(self, *, instrument: str = "gold", start: str = WINDOW_START, end: str = WINDOW_END):
        return compute_other_moves(
            self.conn,
            instrument=instrument,
            window_start_utc=parse_utc(start),
            window_end_utc=parse_utc(end),
            config=self.config,
        )

    def test_same_window_returns_and_trigger_exclusion(self) -> None:
        add_ticks(
            self.conn,
            [
                ("gold", "2026-11-10T05:00:00Z", 60000.0, "kite:GOLD25DECFUT"),
                ("gold", "2026-11-10T05:30:00Z", 50000.0, "kite:GOLD25DECFUT"),
                ("silver", "2026-11-10T05:00:00Z", 100000.0, "kite:SILVER25DECFUT"),
                ("silver", "2026-11-10T05:30:00Z", 98000.0, "kite:SILVER25DECFUT"),
                ("copper", "2026-11-10T05:00:00Z", 800.0, "kite:COPPER25DECFUT"),
                ("copper", "2026-11-10T05:30:00Z", 796.0, "kite:COPPER25DECFUT"),
                ("crude", "2026-11-10T05:00:00Z", 5000.0, "kite:CRUDE25NOVFUT"),
                ("crude", "2026-11-10T05:28:00Z", 5025.0, "kite:CRUDE25NOVFUT"),
                ("platinum", "2026-11-10T05:00:00Z", 1000.0, "kite:PLATINUM25DECFUT"),
                ("platinum", "2026-11-10T05:30:00Z", 900.0, "kite:PLATINUM25DECFUT"),
            ],
        )
        moves = self._moves()
        self.assertEqual([move.instrument for move in moves], ["copper", "crude", "silver"])
        by_name = {move.instrument: move for move in moves}
        self.assertAlmostEqual(by_name["silver"].move_pct, -2.0)
        self.assertAlmostEqual(by_name["copper"].move_pct, -0.5)
        self.assertAlmostEqual(by_name["crude"].move_pct, 0.5)
        self.assertEqual(by_name["silver"].source, "kite:SILVER25DECFUT")
        self.assertEqual(by_name["silver"].start_utc, parse_utc("2026-11-10T05:00:00Z"))
        self.assertEqual(by_name["silver"].end_utc, parse_utc("2026-11-10T05:30:00Z"))
        self.assertNotIn("gold", by_name)

    def test_contract_roll_across_sources_is_omitted(self) -> None:
        add_ticks(
            self.conn,
            [
                ("copper", "2026-11-10T05:00:00Z", 800.0, "kite:COPPER25NOVFUT"),
                ("copper", "2026-11-10T05:30:00Z", 900.0, "kite:COPPER25DECFUT"),
            ],
        )
        self.assertEqual(self._moves(), ())

    def test_two_sources_never_mix_but_a_complete_source_wins(self) -> None:
        add_ticks(
            self.conn,
            [
                ("silver", "2026-11-10T05:00:00Z", 100000.0, "kite:SILVER25DECFUT_A"),
                ("silver", "2026-11-10T05:00:00Z", 100000.0, "kite:SILVER25DECFUT_B"),
                ("silver", "2026-11-10T05:30:00Z", 97000.0, "kite:SILVER25DECFUT_B"),
            ],
        )
        moves = self._moves()
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0].source, "kite:SILVER25DECFUT_B")
        self.assertAlmostEqual(moves[0].move_pct, -3.0)

    def test_stale_baseline_or_missing_endpoint_is_omitted(self) -> None:
        add_ticks(
            self.conn,
            [
                ("silver", "2026-11-10T04:50:00Z", 100000.0, "kite:SILVER25DECFUT"),
                ("silver", "2026-11-10T05:30:00Z", 97000.0, "kite:SILVER25DECFUT"),
                ("copper", "2026-11-10T05:00:00Z", 800.0, "kite:COPPER25DECFUT"),
                ("copper", "2026-11-10T05:20:00Z", 760.0, "kite:COPPER25DECFUT"),
            ],
        )
        self.assertEqual(self._moves(), ())

    def test_tick_after_window_end_is_not_used(self) -> None:
        add_ticks(
            self.conn,
            [
                ("silver", "2026-11-10T05:00:00Z", 100000.0, "kite:SILVER25DECFUT"),
                ("silver", "2026-11-10T05:31:00Z", 90000.0, "kite:SILVER25DECFUT"),
            ],
        )
        self.assertEqual(self._moves(), ())

    def test_session_break_is_omitted_even_within_tolerance(self) -> None:
        # 03:29 UTC is 08:59 IST, one minute before the configured open.
        add_ticks(
            self.conn,
            [
                ("silver", "2026-11-10T03:29:00Z", 100000.0, "kite:SILVER25DECFUT"),
                ("silver", "2026-11-10T04:00:00Z", 97000.0, "kite:SILVER25DECFUT"),
            ],
        )
        moves = self._moves(start="2026-11-10T03:30:00Z", end="2026-11-10T04:00:00Z")
        self.assertEqual(moves, ())

    def test_out_of_session_window_is_omitted(self) -> None:
        # A full window before the MCX open: no source can form a session pair.
        add_ticks(
            self.conn,
            [
                ("silver", "2026-11-10T02:00:00Z", 100000.0, "kite:SILVER25DECFUT"),
                ("silver", "2026-11-10T02:30:00Z", 97000.0, "kite:SILVER25DECFUT"),
            ],
        )
        moves = self._moves(start="2026-11-10T02:00:00Z", end="2026-11-10T02:30:00Z")
        self.assertEqual(moves, ())

    def test_reduced_config_falls_back_to_known_observed_instrument(self) -> None:
        reduced = context_config(self.tmp, instruments={"gold": FOUR_INSTRUMENTS["gold"]})
        add_ticks(
            self.conn,
            [
                ("silver", "2026-11-10T05:00:00Z", 100000.0, "kite:SILVER25DECFUT"),
                ("silver", "2026-11-10T05:30:00Z", 98000.0, "kite:SILVER25DECFUT"),
                ("usd_inr", "2026-11-10T05:00:00Z", 84.0, "kite:USDINR"),
                ("usd_inr", "2026-11-10T05:30:00Z", 84.5, "kite:USDINR"),
            ],
        )
        moves = compute_other_moves(
            self.conn,
            instrument="gold",
            window_start_utc=parse_utc(WINDOW_START),
            window_end_utc=parse_utc(WINDOW_END),
            config=reduced,
        )
        self.assertEqual(
            [move.instrument for move in moves], ["silver", USDINR_INSTRUMENT]
        )
        usd = next(move for move in moves if move.instrument == USDINR_INSTRUMENT)
        self.assertAlmostEqual(usd.move_pct, (84.5 / 84.0 - 1.0) * 100.0, places=3)

    def test_usdinr_reaches_every_commodity_pack(self) -> None:
        for instrument in ("gold", "silver", "copper", "crude"):
            add_ticks(
                self.conn,
                [
                    (instrument, "2026-11-10T05:00:00Z", 100.0, f"kite:{instrument.upper()}"),
                    (instrument, "2026-11-10T05:30:00Z", 101.0, f"kite:{instrument.upper()}"),
                ],
            )
        add_ticks(
            self.conn,
            [
                ("usdinr", "2026-11-10T05:00:00Z", 84.0, "kite:USDINR"),
                ("usdinr", "2026-11-10T05:30:00Z", 84.336, "kite:USDINR"),
            ],
        )
        for trigger in ("gold", "silver", "copper"):
            with self.subTest(trigger=trigger):
                moves = self._moves(instrument=trigger)
                by_name = {move.instrument: move for move in moves}
                self.assertIn(USDINR_INSTRUMENT, by_name)
                self.assertAlmostEqual(by_name[USDINR_INSTRUMENT].move_pct, 0.4, places=3)

    def test_currency_line_only_when_material(self) -> None:
        self.assertEqual(currency_note(None), "")
        self.assertEqual(currency_note(CURRENCY_MATERIAL_PCT - 0.01), "")
        line = currency_note(0.4)
        self.assertIn("USD/INR +0.4%", line)
        self.assertIn("part of the rupee move may be currency", line)
        self.assertIn("USD/INR -0.4%", currency_note(-0.4))

    def test_overnight_session_is_supported(self) -> None:
        import copy

        instruments = copy.deepcopy(FOUR_INSTRUMENTS)
        instruments["silver"]["session"] = {
            "start": "21:00",
            "end": "02:00",
            "timezone": "Asia/Kolkata",
        }
        config = context_config(self.tmp, instruments=instruments)
        # 16:00-16:10 UTC is 21:30-21:40 IST, inside the overnight session.
        add_ticks(
            self.conn,
            [
                ("silver", "2026-11-10T16:00:00Z", 100000.0, "kite:SILVER25DECFUT"),
                ("silver", "2026-11-10T16:10:00Z", 98000.0, "kite:SILVER25DECFUT"),
            ],
        )
        moves = compute_other_moves(
            self.conn,
            instrument="gold",
            window_start_utc=parse_utc("2026-11-10T16:00:00Z"),
            window_end_utc=parse_utc("2026-11-10T16:10:00Z"),
            config=config,
        )
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0].instrument, "silver")
        self.assertAlmostEqual(moves[0].move_pct, -2.0)

    def test_deterministic_best_source(self) -> None:
        for source, end_price in (
            ("kite:SILVER25DECFUT_B", 97000.0),
            ("kite:SILVER25DECFUT_A", 98000.0),
        ):
            add_ticks(
                self.conn,
                [
                    ("silver", "2026-11-10T05:00:00Z", 100000.0, source),
                    ("silver", "2026-11-10T05:30:00Z", end_price, source),
                ],
            )
        first = self._moves()
        second = self._moves()
        self.assertEqual(first[0].source, "kite:SILVER25DECFUT_A")
        self.assertEqual([(m.instrument, m.source) for m in first], [(m.instrument, m.source) for m in second])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
