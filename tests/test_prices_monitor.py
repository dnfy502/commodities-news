from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import _support as support

from commodities.config import load_config
from commodities.db import init_db
from commodities.models import Bar, Tick
from commodities.prices.monitor import PriceMonitorResult, run_price_monitor
from commodities.providers.prices import CsvReplayProvider
from commodities.timeutil import parse_utc

FIXTURES = support.ROOT / "fixtures"


def ts(value: str):
    return parse_utc(value)


def make_bars(
    prices: list[float],
    *,
    start: str = "2026-11-10T03:35:00Z",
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
    return make_bars([100.0] * 34 + [100.25, 100.5, 100.75, 101.0, 101.25, 101.5])


def quiet_bars() -> list[Bar]:
    return make_bars([100.0] * 20)


class FakeProvider:
    name = "fake"

    def __init__(self, bars: list[Bar]) -> None:
        self.bars_list = list(bars)
        self.calls = 0

    def bars(self, instrument, start_utc=None, end_utc=None, interval_minutes=5):
        self.calls += 1
        return [
            bar
            for bar in self.bars_list
            if (start_utc is None or bar.ts_utc >= start_utc)
            and (end_utc is None or bar.ts_utc <= end_utc)
        ]

    def latest_ticks(self, instruments):
        return [bar.to_tick() for bar in self.bars_list[-len(instruments) :]]


class FailingProvider:
    name = "failing"

    def bars(self, *args, **kwargs):
        raise RuntimeError("synthetic provider outage")

    def latest_ticks(self, instruments):
        raise RuntimeError("synthetic provider outage")


class UsdInrProvider(FakeProvider):
    def __init__(self, bars: list[Bar], *, tick: Tick | None = None, fail: bool = False) -> None:
        super().__init__(bars)
        self._tick = tick
        self._fail = fail

    def quote_usdinr(self):
        if self._fail:
            raise RuntimeError("usdinr unavailable")
        return self._tick


class RollProvider:
    name = "roll"

    def __init__(self, front: list[Bar], following: list[Bar]) -> None:
        self.front = front
        self.following = following

    def _filter(self, bars, start_utc, end_utc):
        return [
            bar
            for bar in bars
            if (start_utc is None or bar.ts_utc >= start_utc)
            and (end_utc is None or bar.ts_utc <= end_utc)
        ]

    def bars(self, instrument, start_utc=None, end_utc=None, interval_minutes=5):
        return self._filter(self.front + self.following, start_utc, end_utc)

    def bars_by_contract(self, instrument, start_utc=None, end_utc=None, interval_minutes=5):
        return {
            "kite:GOLD26DECFUT": self._filter(self.front, start_utc, end_utc),
            "kite:GOLD27FEBFUT": self._filter(self.following, start_utc, end_utc),
        }


def rollover_provider() -> RollProvider:
    directory = FIXTURES / "prices" / "rollover"
    front = CsvReplayProvider(
        directory,
        files={"gold": directory / "front_5m.csv"},
        source="kite:GOLD26DECFUT",
    ).bars("gold")
    following = CsvReplayProvider(
        directory,
        files={"gold": directory / "next_5m.csv"},
        source="kite:GOLD27FEBFUT",
    ).bars("gold")
    return RollProvider(front, following)


class MonitorTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.config = load_config(
            support.write_config(self.root, support.config_dict()),
            load_env=False,
        )
        self.conn = init_db(":memory:")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()


class MonitorTests(MonitorTestCase):
    def test_one_move_writes_ticks_once_and_one_pending_trigger(self) -> None:
        bars = move_bars()
        provider = FakeProvider(bars)
        now = ts("2026-11-10T06:55:00Z")
        first = run_price_monitor(
            self.config,
            self.conn,
            now=now,
            provider=provider,
            include_usdinr=False,
        )
        self.assertEqual(first.status, "ok", first.detail)
        self.assertEqual(first.ticks_written, len(bars))
        self.assertEqual(first.triggers_created, 1)
        self.assertEqual(first.instruments, ("gold",))
        self.assertEqual(len(first.triggers), 1)
        self.assertAlmostEqual(first.triggers[0]["return_pct"], 1.5, places=2)

        row = self.conn.execute(
            "SELECT instrument, kind, status, return_pct, threshold_used FROM triggers"
        ).fetchone()
        self.assertEqual((row["instrument"], row["kind"], row["status"]), ("gold", "price", "pending"))
        self.assertEqual(row["threshold_used"], 0.6)

        second = run_price_monitor(
            self.config,
            self.conn,
            now=now,
            provider=provider,
            include_usdinr=False,
        )
        self.assertEqual(second.ticks_written, 0)
        self.assertEqual(second.triggers_created, 0)
        count = self.conn.execute("SELECT COUNT(*) AS n FROM price_ticks").fetchone()["n"]
        self.assertEqual(count, len(bars))

    def test_quiet_window_creates_no_trigger(self) -> None:
        now = ts("2026-11-10T05:15:00Z")
        result = run_price_monitor(
            self.config,
            self.conn,
            now=now,
            provider=FakeProvider(quiet_bars()),
            include_usdinr=False,
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.triggers_created, 0)
        self.assertEqual(result.ticks_written, 20)

    def test_stale_tick_suppresses_the_trigger_but_still_stores_ticks(self) -> None:
        now = ts("2026-11-10T07:10:00Z")  # 20 minutes after the last bar
        result = run_price_monitor(
            self.config,
            self.conn,
            now=now,
            provider=FakeProvider(move_bars()),
            include_usdinr=False,
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.triggers_created, 0)
        self.assertEqual(result.ticks_written, 40)

    def test_dry_run_writes_nothing_and_reports_would_be_counts(self) -> None:
        result = run_price_monitor(
            self.config,
            self.conn,
            now=ts("2026-11-10T06:55:00Z"),
            dry_run=True,
            provider=FakeProvider(move_bars()),
            include_usdinr=False,
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.ticks_written, 0)
        self.assertEqual(result.triggers_created, 0)
        self.assertEqual(result.would_write_ticks, 40)
        self.assertEqual(result.would_create_triggers, 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM price_ticks").fetchone()["n"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM triggers").fetchone()["n"], 0)

    def test_provider_failure_returns_failed_not_an_exception(self) -> None:
        result = run_price_monitor(
            self.config,
            self.conn,
            now=ts("2026-11-10T06:55:00Z"),
            provider=FailingProvider(),
            include_usdinr=False,
        )
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.ticks_written, 0)
        self.assertTrue(result.errors)
        self.assertIn("synthetic provider outage", result.errors[0])

    def test_missing_kite_credentials_are_a_clear_recoverable_error(self) -> None:
        result = run_price_monitor(
            self.config,
            self.conn,
            now=ts("2026-11-10T06:55:00Z"),
            env={},
        )
        self.assertEqual(result.status, "failed")
        self.assertIn("KITE_API_KEY", result.detail)
        self.assertIn("KITE_ACCESS_TOKEN", result.detail)
        self.assertEqual(result.ticks_written, 0)

    def test_market_closed_is_skipped_without_fetching(self) -> None:
        provider = FakeProvider(move_bars())
        result = run_price_monitor(
            self.config,
            self.conn,
            now=ts("2026-11-14T04:00:00Z"),  # Saturday
            provider=provider,
            include_usdinr=False,
        )
        self.assertEqual(result.status, "skipped")
        self.assertEqual(provider.calls, 0)
        self.assertIn("market closed", result.detail)

    def test_usdinr_failure_is_non_fatal(self) -> None:
        result = run_price_monitor(
            self.config,
            self.conn,
            now=ts("2026-11-10T06:55:00Z"),
            provider=UsdInrProvider(move_bars(), fail=True),
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.ticks_written, 40)

    def test_usdinr_tick_is_stored_but_not_treated_as_an_instrument(self) -> None:
        usdinr = Tick(
            instrument="usdinr",
            ts_utc=ts("2026-11-10T06:50:00Z"),
            price=88.5,
            source="kite:USDINR26NOVFUT",
        )
        result = run_price_monitor(
            self.config,
            self.conn,
            now=ts("2026-11-10T06:55:00Z"),
            provider=UsdInrProvider(move_bars(), tick=usdinr),
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.instruments, ("gold",))
        self.assertEqual(result.ticks_written, 41)
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM price_ticks WHERE instrument = 'usdinr'"
        ).fetchone()["n"]
        self.assertEqual(count, 1)

    def test_rollover_fixture_produces_no_trigger(self) -> None:
        result = run_price_monitor(
            self.config,
            self.conn,
            now=ts("2026-11-10T05:35:00Z"),
            provider=rollover_provider(),
            include_usdinr=False,
        )
        self.assertEqual(result.status, "ok", result.detail)
        self.assertEqual(result.triggers_created, 0)
        self.assertEqual(result.ticks_written, 50)
        sources = {
            row["source"]
            for row in self.conn.execute("SELECT DISTINCT source FROM price_ticks").fetchall()
        }
        self.assertEqual(sources, {"kite:GOLD26DECFUT", "kite:GOLD27FEBFUT"})

    def test_result_to_dict_shape(self) -> None:
        result = PriceMonitorResult(
            status="ok",
            detail="synthetic",
            ticks_written=1,
            triggers_created=0,
        )
        payload = result.to_dict()
        for key in (
            "status",
            "detail",
            "ticks_written",
            "triggers_created",
            "instruments",
            "errors",
            "would_write_ticks",
            "would_create_triggers",
            "triggers",
            "dry_run",
        ):
            self.assertIn(key, payload)
        self.assertEqual(payload["instruments"], [])


if __name__ == "__main__":
    unittest.main()
