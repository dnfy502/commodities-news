"""Schedule and window arithmetic, including DST and the EIA holiday rule."""

from __future__ import annotations

import unittest
from datetime import date, datetime, timezone

from commodities.pollers.schedules import (
    Schedule,
    ScheduleError,
    parse_schedule_text,
    us_federal_holiday,
)

UTC = timezone.utc


def at(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


EIA = Schedule.weekly(
    2,
    "10:30",
    "America/New_York",
    duration_minutes=90,
    interval_minutes=2,
    holiday_shift="eia",
)
COT = Schedule.weekly(
    4,
    "15:30",
    "America/New_York",
    duration_minutes=90,
    interval_minutes=10,
)


class EiaWindowTests(unittest.TestCase):
    def test_summer_edt_window_is_1430_utc_and_2000_ist(self):
        start, end = EIA.window_on(date(2026, 7, 15))
        self.assertEqual(start, at(2026, 7, 15, 14, 30))
        self.assertEqual(end, at(2026, 7, 15, 16, 0))
        import zoneinfo

        ist = start.astimezone(zoneinfo.ZoneInfo("Asia/Kolkata"))
        self.assertEqual((ist.hour, ist.minute), (20, 0))

    def test_winter_est_window_is_1530_utc_and_2100_ist(self):
        start, end = EIA.window_on(date(2026, 11, 18))
        self.assertEqual(start, at(2026, 11, 18, 15, 30))
        self.assertEqual(end, at(2026, 11, 18, 17, 0))
        import zoneinfo

        ist = start.astimezone(zoneinfo.ZoneInfo("Asia/Kolkata"))
        self.assertEqual((ist.hour, ist.minute), (21, 0))

    def test_due_is_start_inclusive_and_end_exclusive(self):
        self.assertTrue(EIA.is_due(at(2026, 11, 18, 15, 30)))
        self.assertTrue(EIA.is_due(at(2026, 11, 18, 16, 59)))
        self.assertFalse(EIA.is_due(at(2026, 11, 18, 17, 0)))
        self.assertFalse(EIA.is_due(at(2026, 11, 18, 15, 29)))

    def test_wrong_weekday_is_not_due(self):
        self.assertFalse(EIA.is_due(at(2026, 11, 19, 15, 30)))

    def test_wednesday_holiday_shifts_to_thursday_noon_eastern(self):
        # 2029-07-04 is a Wednesday and Independence Day.  The window moves
        # to Thursday 12:00 ET (16:00 UTC in EDT) for 120 minutes.
        self.assertEqual(us_federal_holiday(date(2029, 7, 4)), "Independence Day")
        self.assertFalse(EIA.is_due(at(2029, 7, 4, 15, 30)))
        self.assertTrue(EIA.is_due(at(2029, 7, 5, 16, 0)))
        self.assertTrue(EIA.is_due(at(2029, 7, 5, 17, 59)))
        self.assertFalse(EIA.is_due(at(2029, 7, 5, 18, 0)))

    def test_christmas_holiday_shift_in_winter(self):
        # 2030-12-25 is a Wednesday; Thursday 12:00 EST is 17:00 UTC.
        self.assertEqual(us_federal_holiday(date(2030, 12, 25)), "Christmas Day")
        self.assertFalse(EIA.is_due(at(2030, 12, 25, 16, 30)))
        self.assertTrue(EIA.is_due(at(2030, 12, 26, 17, 0)))

    def test_normal_wednesday_has_no_shift(self):
        self.assertTrue(EIA.is_due(at(2026, 11, 18, 15, 30)))
        self.assertFalse(EIA.is_due(at(2026, 11, 19, 15, 30)))

    def test_observed_holidays(self):
        self.assertEqual(us_federal_holiday(date(2027, 12, 31)), "New Year's Day")
        self.assertEqual(us_federal_holiday(date(2026, 11, 26)), "Thanksgiving Day")
        self.assertIsNone(us_federal_holiday(date(2026, 11, 18)))


class CotWindowTests(unittest.TestCase):
    def test_friday_summer_release_is_0130_ist_saturday(self):
        start, end = COT.window_on(date(2026, 7, 17))
        self.assertEqual(start, at(2026, 7, 17, 19, 30))
        self.assertEqual(end, at(2026, 7, 17, 21, 0))
        import zoneinfo

        ist = start.astimezone(zoneinfo.ZoneInfo("Asia/Kolkata"))
        self.assertEqual(ist.date().isoformat(), "2026-07-18")
        self.assertEqual((ist.hour, ist.minute), (1, 0))

    def test_friday_winter_release_is_0200_ist_saturday(self):
        start, _ = COT.window_on(date(2026, 11, 20))
        self.assertEqual(start, at(2026, 11, 20, 20, 30))
        import zoneinfo

        ist = start.astimezone(zoneinfo.ZoneInfo("Asia/Kolkata"))
        self.assertEqual((ist.hour, ist.minute), (2, 0))

    def test_cot_due_window(self):
        self.assertTrue(COT.is_due(at(2026, 11, 20, 20, 30)))
        self.assertFalse(COT.is_due(at(2026, 11, 20, 22, 0)))
        self.assertFalse(COT.is_due(at(2026, 11, 19, 20, 30)))


class DailyScheduleTests(unittest.TestCase):
    def test_fred_0600_ist_window(self):
        schedule = Schedule.daily("06:00", "Asia/Kolkata")
        self.assertTrue(schedule.is_due(at(2026, 11, 18, 0, 30)))
        self.assertTrue(schedule.is_due(at(2026, 11, 18, 1, 29)))
        self.assertFalse(schedule.is_due(at(2026, 11, 18, 1, 30)))

    def test_lme_0915_london_across_dst(self):
        schedule = Schedule.daily("09:15", "Europe/London")
        summer_start, _ = schedule.window_on(date(2026, 7, 15))
        winter_start, _ = schedule.window_on(date(2026, 11, 18))
        self.assertEqual(summer_start, at(2026, 7, 15, 8, 15))
        self.assertEqual(winter_start, at(2026, 11, 18, 9, 15))

    def test_cme_1830_new_york_across_dst(self):
        schedule = Schedule.daily("18:30", "America/New_York")
        summer_start, _ = schedule.window_on(date(2026, 7, 15))
        winter_start, _ = schedule.window_on(date(2026, 11, 18))
        self.assertEqual(summer_start, at(2026, 7, 15, 22, 30))
        self.assertEqual(winter_start, at(2026, 11, 18, 23, 30))


class ScheduleTextTests(unittest.TestCase):
    def test_minimum_interval_matches_the_configured_cadence(self):
        self.assertEqual(EIA.minimum_interval_minutes, 2)
        self.assertEqual(COT.minimum_interval_minutes, 10)
        daily = parse_schedule_text("daily 06:00 Asia/Kolkata")
        self.assertEqual(daily.duration_minutes, 60)
        self.assertEqual(daily.minimum_interval_minutes, 24 * 60)

    def test_parses_eia_config_text(self):
        schedule = parse_schedule_text(
            "Wednesday 10:35 America/New_York, every 2 minutes for 45 minutes"
        )
        self.assertEqual(schedule.kind, "weekly_window")
        self.assertEqual(schedule.weekday, 2)
        self.assertEqual(schedule.clock, "10:35")
        self.assertEqual(schedule.duration_minutes, 45)
        self.assertEqual(schedule.interval_minutes, 2)

    def test_parses_daily_and_plain_weekly(self):
        daily = parse_schedule_text("daily 06:00 Asia/Kolkata")
        self.assertEqual(daily.kind, "daily")
        self.assertEqual(daily.timezone, "Asia/Kolkata")
        weekly = parse_schedule_text("Friday 16:00 America/New_York")
        self.assertEqual(weekly.kind, "weekly_window")
        self.assertEqual(weekly.weekday, 4)
        self.assertEqual(weekly.duration_minutes, 60)

    def test_invalid_text_raises(self):
        with self.assertRaises(ScheduleError):
            parse_schedule_text("sometime Wednesday")
        with self.assertRaises(ScheduleError):
            parse_schedule_text("daily 06:00 Not/AZone")

    def test_same_window_ignores_label(self):
        first = parse_schedule_text("Friday 16:00 America/New_York")
        second = Schedule.weekly(4, "16:00", "America/New_York")
        self.assertTrue(first.same_window(second))

    def test_describe_has_both_timezones_and_ist_day(self):
        text = COT.describe(at(2026, 11, 18, 15, 30))
        self.assertIn("America/New_York", text)
        self.assertIn("IST", text)
        self.assertIn("Sat", text)

    def test_next_window(self):
        start, end = COT.next_window(at(2026, 11, 18, 15, 30))
        self.assertEqual(start, at(2026, 11, 20, 20, 30))
        self.assertEqual(end, at(2026, 11, 20, 22, 0))


if __name__ == "__main__":
    unittest.main()
