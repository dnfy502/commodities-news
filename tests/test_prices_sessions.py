from __future__ import annotations

import unittest
from datetime import date, timedelta

import _support  # noqa: F401 - configures sys.path for the src layout

from commodities.config import SessionConfig
from commodities.prices.sessions import (
    DEFAULT_SESSION,
    expected_bar_gap,
    is_bar_in_session,
    is_market_open,
    is_trading_day,
    minutes_since_session_start,
    same_session,
    session_bounds_utc,
    session_break_between,
    session_for_instant,
    trading_date_ist,
)
from commodities.timeutil import parse_utc

MCX = SessionConfig(start="09:00", end="23:30", timezone="Asia/Kolkata")


def ts(value: str):
    return parse_utc(value)


class SessionBoundsTests(unittest.TestCase):
    def test_monday_bounds_are_ist_minus_530(self) -> None:
        start, end = session_bounds_utc(date(2026, 11, 16), MCX)
        self.assertEqual(start, ts("2026-11-16T03:30:00Z"))
        self.assertEqual(end, ts("2026-11-16T18:00:00Z"))

    def test_default_session_matches_the_spec(self) -> None:
        self.assertEqual(DEFAULT_SESSION.start, "09:00")
        self.assertEqual(DEFAULT_SESSION.end, "23:30")
        self.assertEqual(DEFAULT_SESSION.timezone, "Asia/Kolkata")

    def test_overnight_session_ends_next_local_day(self) -> None:
        overnight = SessionConfig(start="23:30", end="02:30", timezone="Asia/Kolkata")
        start, end = session_bounds_utc(date(2026, 11, 16), overnight)
        self.assertEqual(start, ts("2026-11-16T18:00:00Z"))
        self.assertEqual(end, ts("2026-11-16T21:00:00Z"))

    def test_full_day_synthetic_session(self) -> None:
        full = SessionConfig(start="00:00", end="00:00", timezone="UTC")
        start, end = session_bounds_utc(date(2026, 11, 10), full)
        self.assertEqual(start, ts("2026-11-10T00:00:00Z"))
        self.assertEqual(end, ts("2026-11-11T00:00:00Z"))


class MarketOpenTests(unittest.TestCase):
    def test_open_at_0900_ist_and_closed_one_second_before(self) -> None:
        self.assertFalse(is_market_open(ts("2026-11-18T03:29:59Z"), MCX))
        self.assertTrue(is_market_open(ts("2026-11-18T03:30:00Z"), MCX))

    def test_closed_at_2330_ist_and_open_one_minute_before(self) -> None:
        self.assertTrue(is_market_open(ts("2026-11-18T17:59:00Z"), MCX))
        self.assertFalse(is_market_open(ts("2026-11-18T18:00:00Z"), MCX))

    def test_weekend_is_closed(self) -> None:
        self.assertFalse(is_market_open(ts("2026-11-14T04:00:00Z"), MCX))  # Saturday 09:30 IST
        self.assertFalse(is_market_open(ts("2026-11-15T04:00:00Z"), MCX))  # Sunday

    def test_friday_closes_and_monday_opens(self) -> None:
        self.assertTrue(is_market_open(ts("2026-11-13T04:00:00Z"), MCX))  # Friday 09:30 IST
        self.assertFalse(is_market_open(ts("2026-11-13T18:00:00Z"), MCX))  # Friday 23:30 IST
        self.assertFalse(is_market_open(ts("2026-11-14T03:30:00Z"), MCX))  # Saturday 09:00 IST
        self.assertTrue(is_market_open(ts("2026-11-16T03:30:00Z"), MCX))  # Monday 09:00 IST

    def test_ist_utc_date_boundary(self) -> None:
        # 20:00 UTC is 01:30 IST on the next calendar day, still closed.
        self.assertFalse(is_market_open(ts("2026-11-18T20:00:00Z"), MCX))
        self.assertEqual(trading_date_ist(ts("2026-11-18T20:00:00Z")), date(2026, 11, 19))
        self.assertEqual(trading_date_ist(ts("2026-11-18T18:29:59Z")), date(2026, 11, 18))
        self.assertEqual(trading_date_ist(ts("2026-11-18T18:30:00Z")), date(2026, 11, 19))

    def test_session_for_instant_returns_session_start_date(self) -> None:
        self.assertEqual(session_for_instant(ts("2026-11-18T04:00:00Z"), MCX), date(2026, 11, 18))
        self.assertIsNone(session_for_instant(ts("2026-11-18T02:00:00Z"), MCX))

    def test_trading_day_helper(self) -> None:
        self.assertTrue(is_trading_day(date(2026, 11, 16), MCX))
        self.assertFalse(is_trading_day(date(2026, 11, 14), MCX))


class SameSessionTests(unittest.TestCase):
    def test_two_intraday_times_are_same_session(self) -> None:
        self.assertTrue(same_session(ts("2026-11-18T04:00:00Z"), ts("2026-11-18T05:00:00Z"), MCX))

    def test_close_to_open_break_is_not_same_session(self) -> None:
        self.assertFalse(same_session(ts("2026-11-18T17:50:00Z"), ts("2026-11-19T03:30:00Z"), MCX))

    def test_friday_to_monday_is_not_same_session(self) -> None:
        self.assertFalse(same_session(ts("2026-11-13T17:50:00Z"), ts("2026-11-16T03:30:00Z"), MCX))

    def test_outside_times_are_not_a_session(self) -> None:
        self.assertFalse(same_session(ts("2026-11-18T02:00:00Z"), ts("2026-11-18T02:30:00Z"), MCX))
        self.assertTrue(session_break_between(ts("2026-11-18T17:50:00Z"), ts("2026-11-19T03:30:00Z"), MCX))

    def test_same_instant_inside_a_session(self) -> None:
        self.assertTrue(same_session(ts("2026-11-18T04:00:00Z"), ts("2026-11-18T04:00:00Z"), MCX))


class HelperTests(unittest.TestCase):
    def test_expected_bar_gap(self) -> None:
        self.assertEqual(expected_bar_gap(5), timedelta(minutes=5))
        self.assertEqual(expected_bar_gap(15), timedelta(minutes=15))
        with self.assertRaises(ValueError):
            expected_bar_gap(0)

    def test_minutes_since_session_start(self) -> None:
        self.assertEqual(minutes_since_session_start(ts("2026-11-18T03:30:00Z"), MCX), 0)
        self.assertEqual(minutes_since_session_start(ts("2026-11-18T03:35:00Z"), MCX), 5)
        self.assertIsNone(minutes_since_session_start(ts("2026-11-18T02:00:00Z"), MCX))

    def test_bar_at_session_end_is_outside(self) -> None:
        self.assertTrue(is_bar_in_session(ts("2026-11-18T17:55:00Z"), MCX))
        self.assertFalse(is_bar_in_session(ts("2026-11-18T18:00:00Z"), MCX))


if __name__ == "__main__":
    unittest.main()
