from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import _support  # noqa: F401
from test_context_common import add_observation, context_config, make_conn

from commodities.context.data import select_data_points, series_instruments
from commodities.timeutil import parse_utc


class RelevanceMapTests(unittest.TestCase):
    def test_known_mappings(self) -> None:
        self.assertEqual(series_instruments("weekly_us_crude_stocks", "eia"), frozenset({"crude"}))
        self.assertEqual(series_instruments("eia_weekly_petroleum", "other"), frozenset({"crude"}))
        self.assertEqual(series_instruments("comex_gold_registered_oz", "cme"), frozenset({"gold"}))
        self.assertEqual(series_instruments("comex_silver_registered_oz", "cme"), frozenset({"silver"}))
        self.assertEqual(series_instruments("comex_copper_registered_t", "cme"), frozenset({"copper"}))
        self.assertEqual(series_instruments("lme_copper_stocks_t", "lme"), frozenset({"copper"}))
        self.assertEqual(series_instruments("cot_gold_net", "cftc"), frozenset({"gold"}))
        self.assertEqual(series_instruments("cot_silver_net", "cftc"), frozenset({"silver"}))
        fred = series_instruments("fred_release_calendar", "fred")
        self.assertIn("gold", fred)
        self.assertIn("silver", fred)
        self.assertIn("*", fred)
        fomc = series_instruments("fomc_statement", "fed")
        self.assertIn("gold", fomc)
        self.assertIn("*", fomc)

    def test_unknown_series_are_excluded(self) -> None:
        self.assertEqual(series_instruments("mystery_pulse", "synthetic"), frozenset())
        self.assertEqual(series_instruments("lme_aluminium_stocks_t", "lme"), frozenset())
        self.assertEqual(series_instruments("cot_aluminium_net", "cftc"), frozenset())
        self.assertEqual(series_instruments("registered_stocks", "cme"), frozenset())


class DataSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = make_conn(self.tmp)
        self.config = context_config(self.tmp)
        self.now = parse_utc("2026-11-10T05:00:00Z")

        add_observation(
            self.conn,
            series="comex_gold_registered_oz",
            as_of="2026-11-08T23:00:00Z",
            value=1000.0,
            unit="oz",
            source="cme",
        )
        add_observation(
            self.conn,
            series="comex_gold_registered_oz",
            as_of="2026-11-09T23:00:00Z",
            value=990.0,
            unit="oz",
            source="cme",
        )
        add_observation(
            self.conn,
            series="cot_gold_net",
            as_of="2026-11-03T00:00:00Z",
            value=180000.0,
            unit="contracts",
            source="cftc",
        )
        add_observation(
            self.conn,
            series="comex_silver_registered_oz",
            as_of="2026-11-09T23:00:00Z",
            value=300.0,
            unit="oz",
            source="cme",
        )
        add_observation(
            self.conn,
            series="lme_copper_stocks_t",
            as_of="2026-11-09T09:15:00Z",
            value=265000.0,
            unit="tonnes",
            source="lme",
        )
        add_observation(
            self.conn,
            series="weekly_us_crude_stocks",
            as_of="2026-11-05T15:30:00Z",
            value=421000.0,
            unit="thousand barrels",
            source="eia",
        )
        add_observation(
            self.conn,
            series="fred_release_calendar",
            as_of="2026-11-09T12:00:00Z",
            value=1.0,
            unit="release",
            source="fred",
        )
        add_observation(
            self.conn,
            series="usd_inr",
            as_of="2026-11-09T12:00:00Z",
            value=84.25,
            unit="INR",
            source="kite",
        )
        add_observation(
            self.conn,
            series="mystery_pulse",
            as_of="2026-11-09T12:00:00Z",
            value=42.0,
            source="synthetic",
        )
        # Future rows must not leak into a pinned replay.
        add_observation(
            self.conn,
            series="comex_gold_registered_oz",
            as_of="2026-11-11T23:00:00Z",
            value=1234.0,
            unit="oz",
            source="cme",
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _select(self, instrument: str):
        return select_data_points(
            self.conn,
            instrument=instrument,
            config=self.config,
            now=self.now,
        )

    def test_gold_gets_only_relevant_series_with_latest_and_change(self) -> None:
        points = self._select("gold")
        by_series = {point.series: point for point in points}
        self.assertEqual(
            set(by_series),
            {
                "comex_gold_registered_oz",
                "cot_gold_net",
                "fred_release_calendar",
                "usd_inr",
            },
        )
        gold = by_series["comex_gold_registered_oz"]
        self.assertEqual(gold.value, 990.0)
        self.assertEqual(gold.change, -10.0)
        self.assertEqual(gold.as_of_utc, parse_utc("2026-11-09T23:00:00Z"))
        self.assertEqual(gold.unit, "oz")
        self.assertEqual(gold.source, "cme")
        self.assertIsNone(by_series["cot_gold_net"].change)
        self.assertEqual(by_series["cot_gold_net"].source, "cftc")

    def test_direct_relevance_sorts_before_indirect(self) -> None:
        series = [point.series for point in self._select("gold")]
        self.assertEqual(
            series,
            [
                "comex_gold_registered_oz",
                "cot_gold_net",
                "fred_release_calendar",
                "usd_inr",
            ],
        )

    def test_copper_crude_and_silver_get_their_own_series(self) -> None:
        copper = {p.series for p in self._select("copper")}
        self.assertIn("lme_copper_stocks_t", copper)
        self.assertNotIn("comex_gold_registered_oz", copper)
        crude = {p.series for p in self._select("crude")}
        self.assertIn("weekly_us_crude_stocks", crude)
        self.assertNotIn("comex_gold_registered_oz", crude)
        silver = {p.series for p in self._select("silver")}
        self.assertIn("comex_silver_registered_oz", silver)
        self.assertNotIn("comex_gold_registered_oz", silver)

    def test_no_rows_means_no_invented_series(self) -> None:
        # comex copper has a configured poller series in the real config but
        # no row here; it must not appear.
        self.assertNotIn("comex_copper_registered_t", {p.series for p in self._select("copper")})

    def test_unknown_series_is_never_emitted(self) -> None:
        for instrument in ("gold", "silver", "copper", "crude"):
            self.assertNotIn("mystery_pulse", {p.series for p in self._select(instrument)})

    def test_pinned_now_excludes_future_observation(self) -> None:
        gold = next(p for p in self._select("gold") if p.series == "comex_gold_registered_oz")
        self.assertEqual(gold.value, 990.0)
        later = select_data_points(
            self.conn,
            instrument="gold",
            config=self.config,
            now=parse_utc("2026-11-12T00:00:00Z"),
        )
        gold_later = next(p for p in later if p.series == "comex_gold_registered_oz")
        self.assertEqual(gold_later.value, 1234.0)

    def test_empty_database_returns_nothing(self) -> None:
        other = make_conn(self.tmp / "empty")
        try:
            self.assertEqual(
                select_data_points(
                    other,
                    instrument="gold",
                    config=self.config,
                    now=self.now,
                ),
                (),
            )
        finally:
            other.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
