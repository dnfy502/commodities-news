from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import _support as support

from commodities.config import load_config
from commodities.db import init_db, insert_email, insert_trigger
from commodities.models import Bar, EmailMessage, Trigger
from commodities.prices.series import ReturnWindow, rolling_return
from commodities.prices.triggers import (
    compute_threshold,
    detect_for_instrument,
    detect_triggers,
    in_cooldown,
    threshold_from_values,
    trailing_windows,
)
from commodities.providers.prices import CsvReplayProvider
from commodities.timeutil import parse_utc

FIXTURES = support.ROOT / "fixtures"


def ts(value: str):
    return parse_utc(value)


def make_bars(
    start: str,
    prices: list[float],
    *,
    source: str = "csv_replay",
    instrument: str = "gold",
) -> list[Bar]:
    first = ts(start)
    return [
        Bar(
            instrument=instrument,
            ts_utc=first + timedelta(minutes=5 * index),
            open=price,
            high=price,
            low=price,
            close=price,
            source=source,
        )
        for index, price in enumerate(prices)
    ]


def move_bars() -> list[Bar]:
    """A flat series ending in a +1.5% 30-minute move."""

    prices = [100.0] * 34 + [100.25, 100.5, 100.75, 101.0, 101.25, 101.5]
    return make_bars("2026-11-10T03:35:00Z", prices)


def larger_move_bars() -> list[Bar]:
    """A +1.0% move and a later +2.0% move; the 2.0% one must win."""

    prices = [100.0] * 20 + [101.0] * 20
    prices += [103.02] * 5
    return make_bars("2026-11-10T03:35:00Z", prices)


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


class TriggerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.config = load_config(
            support.write_config(self.root, support.config_dict()),
            load_env=False,
        )
        self.gold = self.config.instruments["gold"]
        self.conn = init_db(":memory:")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()


class ThresholdTests(unittest.TestCase):
    def test_floor_wins_when_sigma_is_small(self) -> None:
        values = [0.05 if index % 2 else -0.05 for index in range(40)]
        result = threshold_from_values(
            values,
            floor_pct=0.6,
            sigma_multiplier=3.0,
            trading_days=5,
        )
        self.assertEqual(result.source, "floor")
        self.assertEqual(result.threshold_pct, 0.6)
        self.assertIsNotNone(result.sigma_pct)
        self.assertLess(result.sigma_threshold_pct, 0.6)

    def test_sigma_wins_when_volatility_is_high(self) -> None:
        values = [1.0 if index % 2 else -1.0 for index in range(40)]
        result = threshold_from_values(
            values,
            floor_pct=0.6,
            sigma_multiplier=3.0,
            trading_days=5,
        )
        self.assertEqual(result.source, "sigma")
        self.assertGreater(result.threshold_pct, 0.6)
        self.assertAlmostEqual(result.sigma_pct, (40.0 / 39.0) ** 0.5, places=6)

    def test_cold_start_falls_back_to_floor(self) -> None:
        result = threshold_from_values(
            [0.1, -0.1, 0.2],
            floor_pct=0.6,
            min_samples=30,
            trading_days=5,
        )
        self.assertEqual(result.source, "floor_cold_start")
        self.assertEqual(result.threshold_pct, 0.6)
        self.assertIn("insufficient history", result.detail)

    def test_one_day_never_creates_a_sigma(self) -> None:
        values = [0.1 if index % 2 else -0.1 for index in range(100)]
        result = threshold_from_values(
            values,
            floor_pct=0.6,
            min_samples=30,
            min_days=2,
            trading_days=1,
        )
        self.assertEqual(result.source, "floor_cold_start")

    def test_sample_stdev_uses_n_minus_1(self) -> None:
        values = [0.0, 1.0]
        result = threshold_from_values(
            values,
            floor_pct=0.01,
            sigma_multiplier=1.0,
            min_samples=2,
            min_days=1,
            trading_days=2,
        )
        self.assertAlmostEqual(result.sigma_pct, 0.70710678, places=6)

    def test_trailing_lookback_uses_last_n_trading_dates(self) -> None:
        windows = []
        start = ts("2026-11-01T04:00:00Z")
        for day in range(25):
            for slot in range(2):
                end = start + timedelta(days=day, minutes=30 * slot)
                windows.append(ReturnWindow(end - timedelta(minutes=30), end, 0.1, "s"))
        selected = trailing_windows(windows, as_of=ts("2026-11-30T00:00:00Z"), lookback_days=20)
        self.assertEqual(len(selected), 40)
        result = compute_threshold(
            windows,
            floor_pct=0.6,
            lookback_days=20,
            as_of=ts("2026-11-30T00:00:00Z"),
        )
        self.assertEqual(result.sample_count, 40)
        self.assertEqual(result.trading_days, 20)


class DetectionTests(TriggerTestCase):
    def test_detects_the_largest_qualifying_move(self) -> None:
        bars = larger_move_bars()
        trigger = detect_for_instrument(
            self.gold,
            bars,
            now=ts("2026-11-10T07:25:00Z"),
            candidate_start_utc=ts("2026-11-10T03:30:00Z"),
        )
        self.assertIsNotNone(trigger)
        assert trigger is not None
        self.assertEqual(trigger.instrument, "gold")
        self.assertAlmostEqual(trigger.return_pct, 2.0, places=2)
        self.assertEqual(trigger.threshold_used, 0.6)
        self.assertEqual(trigger.threshold.source, "floor_cold_start")

    def test_at_most_one_trigger_per_instrument(self) -> None:
        detected = detect_triggers(
            self.config,
            self.conn,
            now=ts("2026-11-10T07:25:00Z"),
            bars_by_instrument={"gold": larger_move_bars()},
            candidate_start_utc=ts("2026-11-10T03:30:00Z"),
        )
        self.assertEqual(len(detected), 1)

    def test_first_thirty_minutes_of_a_session_can_trigger(self) -> None:
        # 09:00-09:30 IST (03:30-04:00 UTC) is the session open in the config.
        bars = make_bars("2026-11-10T03:30:00Z", [100.0] * 6 + [101.5])
        trigger = detect_for_instrument(
            self.gold,
            bars,
            now=ts("2026-11-10T04:00:00Z"),
            candidate_start_utc=ts("2026-11-10T03:30:00Z"),
        )
        self.assertIsNotNone(trigger)
        assert trigger is not None
        self.assertAlmostEqual(trigger.return_pct, 1.5, places=3)

    def test_configured_opening_skip_is_still_honoured(self) -> None:
        bars = make_bars("2026-11-10T03:30:00Z", [100.0] * 6 + [101.5])
        trigger = detect_for_instrument(
            self.gold,
            bars,
            now=ts("2026-11-10T04:00:00Z"),
            candidate_start_utc=ts("2026-11-10T03:30:00Z"),
            skip_session_open_minutes=5,
        )
        self.assertIsNone(trigger)

    def test_stale_tick_suppresses(self) -> None:
        trigger = detect_for_instrument(
            self.gold,
            move_bars(),
            now=ts("2026-11-10T07:15:00Z"),  # 20 minutes after the last bar
            candidate_start_utc=ts("2026-11-10T03:30:00Z"),
            stale_tick_minutes=15,
        )
        self.assertIsNone(trigger)

    def test_market_closed_suppresses(self) -> None:
        trigger = detect_for_instrument(
            self.gold,
            move_bars(),
            now=ts("2026-11-14T04:00:00Z"),  # Saturday 09:30 IST
            candidate_start_utc=ts("2026-11-10T03:30:00Z"),
        )
        self.assertIsNone(trigger)

    def test_quiet_series_has_no_trigger(self) -> None:
        bars = make_bars("2026-11-10T03:35:00Z", [100.0] * 20)
        trigger = detect_for_instrument(
            self.gold,
            bars,
            now=ts("2026-11-10T05:15:00Z"),
            candidate_start_utc=ts("2026-11-10T03:30:00Z"),
        )
        self.assertIsNone(trigger)

    def test_rollover_level_jump_has_no_trigger(self) -> None:
        trigger = detect_for_instrument(
            self.gold,
            rollover_bars(),
            now=ts("2026-11-10T05:35:00Z"),
            candidate_start_utc=ts("2026-11-10T03:30:00Z"),
        )
        self.assertIsNone(trigger)

    def test_windows_across_session_break_are_ignored(self) -> None:
        monday = make_bars("2026-11-09T17:20:00Z", [100, 100, 100, 100, 100, 100, 100])
        tuesday = make_bars("2026-11-10T03:30:00Z", [200, 200.1, 200.2, 200.3, 200.4, 200.5, 201.8])
        windows = rolling_return(monday + tuesday, 30, instrument_cfg=self.gold.session)
        for window in windows:
            self.assertEqual(window.start_utc.date(), window.end_utc.date())


class CooldownTests(TriggerTestCase):
    def _insert_trigger(self, created_at: datetime) -> None:
        insert_trigger(
            self.conn,
            Trigger(
                instrument="gold",
                kind="price",
                window_start_utc=ts("2026-11-10T05:00:00Z"),
                window_end_utc=ts("2026-11-10T05:30:00Z"),
                return_pct=1.0,
                threshold_used=0.6,
            ),
            now=created_at,
        )

    def test_cooldown_suppresses_a_second_trigger(self) -> None:
        now = ts("2026-11-10T07:25:00Z")
        self._insert_trigger(now - timedelta(minutes=30))
        self.assertIsNotNone(in_cooldown(self.conn, "gold", now, 60))
        detected = detect_triggers(
            self.config,
            self.conn,
            now=now,
            bars_by_instrument={"gold": larger_move_bars()},
            candidate_start_utc=ts("2026-11-10T03:30:00Z"),
        )
        self.assertEqual(detected, [])

    def test_cooldown_expires(self) -> None:
        now = ts("2026-11-10T07:25:00Z")
        self._insert_trigger(now - timedelta(minutes=90))
        self.assertIsNone(in_cooldown(self.conn, "gold", now, 60))
        detected = detect_triggers(
            self.config,
            self.conn,
            now=now,
            bars_by_instrument={"gold": larger_move_bars()},
            candidate_start_utc=ts("2026-11-10T03:30:00Z"),
        )
        self.assertEqual(len(detected), 1)

    def test_cooldown_does_not_read_email_subjects(self) -> None:
        insert_email(
            self.conn,
            EmailMessage(
                kind="alert",
                subject="[Commodities] Gold +1.5% in 30 min",
                body="synthetic",
                recipients=("reader@example.com",),
            ),
            now=ts("2026-11-10T07:20:00Z"),
        )
        detected = detect_triggers(
            self.config,
            self.conn,
            now=ts("2026-11-10T07:25:00Z"),
            bars_by_instrument={"gold": larger_move_bars()},
            candidate_start_utc=ts("2026-11-10T03:30:00Z"),
        )
        self.assertEqual(len(detected), 1)


if __name__ == "__main__":
    unittest.main()
