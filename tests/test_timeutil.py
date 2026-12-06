from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone

import _support  # noqa: F401  (adds src to sys.path)

from commodities.timeutil import (
    IST,
    TimeParseError,
    format_ist,
    in_session,
    parse_hhmm,
    parse_utc,
    resolve_now,
    session_window_utc,
    to_ist,
    to_utc_iso,
    utc_now,
)


class ParseTests(unittest.TestCase):
    def test_z_suffix(self) -> None:
        parsed = parse_utc("2026-11-18T03:19:00Z")
        self.assertEqual(parsed.tzinfo, timezone.utc)
        self.assertEqual(to_utc_iso(parsed), "2026-11-18T03:19:00Z")

    def test_offset_and_naive(self) -> None:
        self.assertEqual(parse_utc("2026-11-18T08:49:00+05:30"), parse_utc("2026-11-18T03:19:00Z"))
        self.assertEqual(parse_utc("2026-11-18T03:19:00"), parse_utc("2026-11-18T03:19:00Z"))

    def test_fractional_seconds_are_truncated_on_write(self) -> None:
        parsed = parse_utc("2026-11-18T03:19:00.987654Z")
        self.assertEqual(to_utc_iso(parsed), "2026-11-18T03:19:00Z")

    def test_date_only(self) -> None:
        parsed = parse_utc("2026-11-18")
        self.assertEqual(to_utc_iso(parsed), "2026-11-18T00:00:00Z")

    def test_invalid(self) -> None:
        with self.assertRaises(TimeParseError):
            parse_utc("18/11/2026")
        with self.assertRaises(TimeParseError):
            parse_utc("")

    def test_aware_datetime_and_now(self) -> None:
        aware = datetime(2026, 11, 18, 9, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
        self.assertEqual(to_utc_iso(aware), "2026-11-18T03:30:00Z")
        self.assertIsNotNone(utc_now().tzinfo)


class DisplayTests(unittest.TestCase):
    def test_ist_conversion(self) -> None:
        instant = parse_utc("2026-11-18T03:19:00Z")
        local = to_ist(instant)
        self.assertEqual(local.hour, 8)
        self.assertEqual(local.minute, 49)
        self.assertEqual(local.utcoffset(), timedelta(hours=5, minutes=30))
        self.assertEqual(local.tzinfo, IST)

    def test_format_ist(self) -> None:
        instant = parse_utc("2026-11-18T03:19:00Z")
        self.assertEqual(format_ist(instant), "18 Nov 2026 08:49 IST")
        self.assertEqual(format_ist(instant, with_date=False), "08:49 IST")
        self.assertEqual(
            format_ist(instant, with_utc=True),
            "18 Nov 2026 08:49 IST [2026-11-18T03:19:00Z]",
        )

    def test_resolve_now_override(self) -> None:
        pinned = resolve_now("2026-11-18T03:19:00Z")
        self.assertEqual(to_utc_iso(pinned), "2026-11-18T03:19:00Z")
        self.assertEqual(to_utc_iso(resolve_now(pinned)), "2026-11-18T03:19:00Z")


class SessionTests(unittest.TestCase):
    def test_parse_hhmm(self) -> None:
        self.assertEqual(parse_hhmm("09:00").hour, 9)
        with self.assertRaises(TimeParseError):
            parse_hhmm("9am")
        with self.assertRaises(TimeParseError):
            parse_hhmm("09:00:30")

    def test_standard_session(self) -> None:
        self.assertTrue(in_session(parse_utc("2026-11-18T03:30:00Z"), "09:00", "23:30"))
        self.assertTrue(in_session(parse_utc("2026-11-18T17:59:00Z"), "09:00", "23:30"))
        self.assertFalse(in_session(parse_utc("2026-11-18T18:00:00Z"), "09:00", "23:30"))
        self.assertFalse(in_session(parse_utc("2026-11-18T03:29:00Z"), "09:00", "23:30"))

    def test_overnight_session(self) -> None:
        self.assertTrue(in_session(parse_utc("2026-11-18T17:00:00Z"), "22:00", "02:00"))  # 22:30 IST
        self.assertTrue(in_session(parse_utc("2026-11-18T20:00:00Z"), "22:00", "02:00"))  # 01:30 IST
        self.assertFalse(in_session(parse_utc("2026-11-18T03:00:00Z"), "22:00", "02:00"))  # 08:30 IST

    def test_session_window_utc(self) -> None:
        start, end = session_window_utc(date(2026, 11, 18), "09:00", "23:30")
        self.assertEqual(to_utc_iso(start), "2026-11-18T03:30:00Z")
        self.assertEqual(to_utc_iso(end), "2026-11-18T18:00:00Z")
        start, end = session_window_utc(date(2026, 11, 18), "22:00", "02:00")
        self.assertEqual(to_utc_iso(start), "2026-11-18T16:30:00Z")
        self.assertEqual(to_utc_iso(end), "2026-11-18T20:30:00Z")


if __name__ == "__main__":
    unittest.main()
