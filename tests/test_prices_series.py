from __future__ import annotations

import unittest
from datetime import timedelta
import _support as support

from commodities.config import InstrumentConfig, SessionConfig
from commodities.models import Bar
from commodities.prices.series import (
    continuous_series,
    drop_outside_session,
    group_by_source,
    merge_bars,
    prepare_bars,
    rolling_return,
    session_breaks,
)
from commodities.prices.sessions import same_session
from commodities.prices.triggers import detect_for_instrument
from commodities.providers.prices import CsvReplayProvider
from commodities.timeutil import parse_utc

FIXTURES = support.ROOT / "fixtures"
MCX = SessionConfig(start="09:00", end="23:30", timezone="Asia/Kolkata")
GOLD_CFG = InstrumentConfig(
    name="gold",
    kite_symbol="GOLD_FRONT",
    floor_pct=0.6,
    cooldown_minutes=60,
    session=MCX,
    display_name="Gold",
)


def make_bars(
    source: str,
    start: str,
    prices: list[float],
    *,
    instrument: str = "gold",
    minutes: int = 5,
) -> list[Bar]:
    first = parse_utc(start)
    return [
        Bar(
            instrument=instrument,
            ts_utc=first + timedelta(minutes=minutes * index),
            open=price,
            high=price,
            low=price,
            close=price,
            volume=1.0,
            source=source,
        )
        for index, price in enumerate(prices)
    ]


def rollover_bars() -> list[Bar]:
    directory = FIXTURES / "prices" / "rollover"
    front = CsvReplayProvider(
        directory,
        files={"gold": directory / "front_5m.csv"},
        source="kite:GOLD26DECFUT",
    )
    following = CsvReplayProvider(
        directory,
        files={"gold": directory / "next_5m.csv"},
        source="kite:GOLD27FEBFUT",
    )
    return front.bars("gold") + following.bars("gold")


class MergeTests(unittest.TestCase):
    def test_merge_sorts_and_deduplicates_same_source_timestamp(self) -> None:
        bars = make_bars("a", "2026-11-10T04:00:00Z", [1.0, 2.0])
        duplicate = Bar(
            instrument="gold",
            ts_utc=bars[0].ts_utc,
            open=9.0,
            high=9.0,
            low=9.0,
            close=9.0,
            source="a",
        )
        merged = merge_bars([bars[0], duplicate, bars[1]])
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0].close, 9.0)  # later occurrence wins

    def test_same_timestamp_different_sources_are_kept(self) -> None:
        left = make_bars("front", "2026-11-10T04:00:00Z", [100.0])
        right = make_bars("next", "2026-11-10T04:00:00Z", [110.0])
        self.assertEqual(len(merge_bars(left + right)), 2)

    def test_drop_outside_session(self) -> None:
        bars = (
            make_bars("s", "2026-11-10T02:00:00Z", [100.0])  # 07:30 IST
            + make_bars("s", "2026-11-10T04:00:00Z", [100.0])  # 09:30 IST
            + make_bars("s", "2026-11-10T18:30:00Z", [100.0])  # 00:00 IST next day
        )
        kept = drop_outside_session(bars, GOLD_CFG)
        self.assertEqual([bar.ts_utc for bar in kept], [parse_utc("2026-11-10T04:00:00Z")])

    def test_group_by_source_keeps_contracts_separate(self) -> None:
        bars = rollover_bars()
        grouped = group_by_source(bars)
        self.assertEqual(set(grouped), {"kite:GOLD26DECFUT", "kite:GOLD27FEBFUT"})
        self.assertEqual(sum(len(value) for value in grouped.values()), len(bars))

    def test_continuous_series_keeps_source_tags(self) -> None:
        stream = continuous_series(rollover_bars(), GOLD_CFG)
        self.assertEqual(len(stream), 50)
        self.assertEqual(
            {bar.source for bar in stream},
            {"kite:GOLD26DECFUT", "kite:GOLD27FEBFUT"},
        )
        self.assertTrue(all(bar.ts_utc.date() == parse_utc("2026-11-10T00:00:00Z").date() for bar in stream))


class RollingReturnTests(unittest.TestCase):
    def test_thirty_minute_return_uses_six_intervals(self) -> None:
        bars = make_bars("s", "2026-11-10T04:00:00Z", [100, 101, 102, 103, 104, 105, 106])
        windows = rolling_return(bars, 30, instrument_cfg=GOLD_CFG)
        self.assertEqual(len(windows), 1)
        window = windows[0]
        self.assertEqual(window.start_utc, parse_utc("2026-11-10T04:00:00Z"))
        self.assertEqual(window.end_utc, parse_utc("2026-11-10T04:30:00Z"))
        self.assertAlmostEqual(window.return_pct, 6.0)
        self.assertEqual(window.source, "s")
        self.assertEqual(tuple(window), (window.start_utc, window.end_utc, window.return_pct, window.source))

    def test_one_missing_bar_is_tolerated(self) -> None:
        bars = make_bars("s", "2026-11-10T04:00:00Z", [100, 101, 102, 103, 104, 105, 106])
        del bars[2]  # missing 04:10; the 04:00-04:30 window still has a 10-minute internal gap
        windows = rolling_return(bars, 30, instrument_cfg=GOLD_CFG)
        self.assertEqual(len(windows), 1)
        self.assertAlmostEqual(windows[0].return_pct, 6.0)

    def test_two_missing_bars_break_the_window(self) -> None:
        bars = make_bars("s", "2026-11-10T04:00:00Z", [100, 101, 102, 103, 104, 105, 106])
        del bars[2]  # 04:10
        del bars[2]  # 04:15
        windows = rolling_return(bars, 30, instrument_cfg=GOLD_CFG)
        self.assertEqual(windows, [])

    def test_session_break_window_is_ignored(self) -> None:
        monday = make_bars("s", "2026-11-09T17:20:00Z", [100.0, 100.1])  # 22:50, 22:55 IST
        tuesday = make_bars("s", "2026-11-10T03:30:00Z", [200.0 + i for i in range(7)])
        windows = rolling_return(monday + tuesday, 30, instrument_cfg=GOLD_CFG)
        self.assertTrue(windows)
        for window in windows:
            self.assertTrue(same_session(window.start_utc, window.end_utc, GOLD_CFG))
            self.assertEqual(window.start_utc.date(), parse_utc("2026-11-10T03:30:00Z").date())
        self.assertFalse(any(window.return_pct > 50.0 for window in windows))

    def test_bar_at_session_end_is_dropped_before_returns(self) -> None:
        bars = (
            make_bars("s", "2026-11-09T17:20:00Z", [100, 101, 102, 103, 104, 105, 106])
            + make_bars("s", "2026-11-09T18:00:00Z", [107.0])  # 23:30 IST, exclusive
        )
        prepared = prepare_bars(bars, GOLD_CFG)
        self.assertNotIn(parse_utc("2026-11-09T18:00:00Z"), [bar.ts_utc for bar in prepared])

    def test_cross_source_window_never_created(self) -> None:
        front = make_bars("front", "2026-11-10T04:00:00Z", [100, 100, 100, 100, 100, 100, 100])
        following = make_bars("next", "2026-11-10T04:00:00Z", [110, 110, 110, 110, 110, 110, 110])
        windows = rolling_return(front + following, 30, instrument_cfg=GOLD_CFG)
        self.assertEqual(len(windows), 2)
        for window in windows:
            self.assertEqual(window.return_pct, 0.0)
            self.assertIn(window.source, {"front", "next"})


class RolloverFixtureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bars = rollover_bars()
        self.assertGreater(len(self.bars), 40)

    def test_level_jump_between_contracts_creates_no_return(self) -> None:
        windows = rolling_return(self.bars, 30, instrument_cfg=GOLD_CFG)
        self.assertTrue(windows)
        self.assertLess(max(abs(window.return_pct) for window in windows), 0.5)

    def test_no_window_spans_the_roll(self) -> None:
        windows = rolling_return(self.bars, 30, instrument_cfg=GOLD_CFG)
        sources = {window.source for window in windows}
        self.assertEqual(sources, {"kite:GOLD26DECFUT", "kite:GOLD27FEBFUT"})
        for window in windows:
            self.assertTrue(same_session(window.start_utc, window.end_utc, GOLD_CFG))
            # A window is one contract by construction; no 10% splice exists.
            self.assertLess(abs(window.return_pct), 0.5)

    def test_detect_returns_no_trigger_on_rollover(self) -> None:
        trigger = detect_for_instrument(
            GOLD_CFG,
            self.bars,
            now=parse_utc("2026-11-10T05:35:00Z"),
            candidate_start_utc=parse_utc("2026-11-10T03:30:00Z"),
            stale_tick_minutes=15,
        )
        self.assertIsNone(trigger)

    def test_session_breaks_reports_close_to_open(self) -> None:
        bars = make_bars("s", "2026-11-09T17:20:00Z", [100, 101]) + make_bars(
            "s", "2026-11-10T03:30:00Z", [102, 103]
        )
        breaks = session_breaks(bars, GOLD_CFG)
        self.assertEqual(len(breaks), 1)
        self.assertEqual(breaks[0].gap_minutes, 605.0)
        self.assertEqual(breaks[0].previous_ts_utc, parse_utc("2026-11-09T17:25:00Z"))


if __name__ == "__main__":
    unittest.main()
