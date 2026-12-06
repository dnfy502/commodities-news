"""Fixture-first parser tests for the structured-data pollers.

Every parser is fed the exact fixture bytes.  Each has at least one malformed
fixture that must raise ``SchemaChanged``; none may write a zero or a default.
"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

import _support as support

from commodities.pollers.base import SchemaChanged, classify_block
from commodities.pollers.cftc import parse_cftc
from commodities.pollers.eia import parse_eia
from commodities.pollers.fred import FRED_BY_ID, FRED_NOTICE, parse_fred_bundle, parse_fred_release
from commodities.pollers.lme import parse_westmetall

FIXTURES = support.ROOT / "fixtures" / "pollers"
NOW = datetime(2026, 11, 18, 15, 30, tzinfo=timezone.utc)


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


class EiaParserTests(unittest.TestCase):
    def test_parses_documented_series_value_and_as_of(self):
        observations = parse_eia(
            fixture("eia_wstk_WCESTUS1_2026-11-06.json"),
            published_utc=NOW,
        )
        self.assertEqual(len(observations), 3)
        latest = max(observations, key=lambda item: item.as_of_utc)
        self.assertEqual(latest.series, "weekly_us_crude_stocks")
        self.assertEqual(latest.value, 414417.0)
        self.assertEqual(latest.unit, "MBBL")
        self.assertEqual(latest.source, "eia")
        self.assertEqual(latest.as_of_utc, datetime(2026, 11, 6, tzinfo=timezone.utc))
        self.assertEqual(latest.published_utc, NOW)

    def test_period_drives_as_of_not_fetch_time(self):
        observations = parse_eia(
            fixture("eia_wstk_WCESTUS1_2026-11-06.json"),
            published_utc=datetime(2030, 1, 1, tzinfo=timezone.utc),
        )
        self.assertEqual(
            {item.as_of_utc for item in observations},
            {
                datetime(2026, 11, 6, tzinfo=timezone.utc),
                datetime(2026, 10, 30, tzinfo=timezone.utc),
                datetime(2026, 10, 23, tzinfo=timezone.utc),
            },
        )

    def test_changed_units_fail_loudly(self):
        with self.assertRaises(SchemaChanged) as caught:
            parse_eia(fixture("eia_malformed_missing_units.json"))
        self.assertIn("MBBL", str(caught.exception))

    def test_all_null_values_raise_instead_of_writing_zero(self):
        with self.assertRaises(SchemaChanged) as caught:
            parse_eia(fixture("eia_null_values.json"))
        self.assertIn("no usable values", str(caught.exception))

    def test_empty_body_raises(self):
        with self.assertRaises(SchemaChanged):
            parse_eia(b"")

    def test_incomplete_return_warning_raises(self):
        payload = {
            "warnings": [{"warning": "incomplete return", "description": "too many rows"}],
            "response": {"data": [{"period": "2026-11-06", "series": "WCESTUS1", "value": "1", "units": "MBBL"}]},
        }
        with self.assertRaises(SchemaChanged) as caught:
            parse_eia(json.dumps(payload))
        self.assertIn("incomplete return", str(caught.exception))

    def test_non_numeric_value_raises(self):
        payload = {
            "response": {
                "data": [
                    {"period": "2026-11-06", "series": "WCESTUS1", "value": "n/a", "units": "MBBL"}
                ]
            }
        }
        with self.assertRaises(SchemaChanged):
            parse_eia(json.dumps(payload))

    def test_wrong_series_raises(self):
        payload = {
            "response": {
                "data": [
                    {"period": "2026-11-06", "series": "WCESTUS2", "value": "1", "units": "MBBL"}
                ]
            }
        }
        with self.assertRaises(SchemaChanged):
            parse_eia(json.dumps(payload))

    def test_duplicate_period_raises(self):
        row = {"period": "2026-11-06", "series": "WCESTUS1", "value": "1", "units": "MBBL"}
        with self.assertRaises(SchemaChanged) as caught:
            parse_eia(json.dumps({"response": {"data": [row, dict(row)]}}))
        self.assertIn("duplicate period", str(caught.exception))


class CftcParserTests(unittest.TestCase):
    def setUp(self):
        self.observations = parse_cftc(fixture("cftc_cot_2026-11-10.json"), published_utc=NOW)
        self.by_series = {item.series: item for item in self.observations}

    def test_parses_four_nets_and_four_open_interest_rows(self):
        self.assertEqual(len(self.observations), 8)
        self.assertEqual(self.by_series["cot_gold_net"].value, 226234 - 36127)
        self.assertEqual(self.by_series["cot_gold_open_interest"].value, 404725)
        self.assertEqual(self.by_series["cot_silver_net"].value, 36151 - 16787)
        self.assertEqual(self.by_series["cot_copper_net"].value, 83735 - 54831)
        self.assertEqual(self.by_series["cot_crude_net"].value, 316374 - 242392)
        self.assertEqual(self.by_series["cot_crude_open_interest"].value, 1917473)

    def test_report_date_is_as_of_and_fetch_time_is_published(self):
        for observation in self.observations:
            self.assertEqual(observation.as_of_utc, datetime(2026, 11, 10, tzinfo=timezone.utc))
            self.assertEqual(observation.published_utc, NOW)
            self.assertEqual(observation.unit, "contracts")
            self.assertEqual(observation.source, "cftc")

    def test_near_miss_contracts_are_not_written(self):
        series = {item.series for item in self.observations}
        self.assertEqual(len(series), 8)
        self.assertNotIn("cot_micro_gold_net", series)
        self.assertNotIn("cot_wti_financial_net", series)
        self.assertNotIn("cot_ice_wti_net", series)

    def test_latest_report_date_wins(self):
        gold = self.by_series["cot_gold_net"]
        self.assertEqual(gold.value, 190107.0)
        self.assertEqual(gold.as_of_utc, datetime(2026, 11, 10, tzinfo=timezone.utc))

    def test_null_position_raises_instead_of_zero(self):
        with self.assertRaises(SchemaChanged):
            parse_cftc(fixture("cftc_malformed_null_long.json"))

    def test_empty_array_raises(self):
        with self.assertRaises(SchemaChanged):
            parse_cftc(b"[]")

    def test_missing_contract_code_raises(self):
        payload = [
            {
                "cftc_contract_market_code": "088691",
                "report_date_as_yyyy_mm_dd": "2026-11-10",
                "open_interest_all": "1",
                "noncomm_positions_long_all": "1",
                "noncomm_positions_short_all": "1",
            }
        ]
        with self.assertRaises(SchemaChanged) as caught:
            parse_cftc(json.dumps(payload))
        self.assertIn("missing contract code", str(caught.exception))

    def test_missing_code_field_raises(self):
        payload = [
            {
                "market_and_exchange_names": "GOLD",
                "report_date_as_yyyy_mm_dd": "2026-11-10",
                "open_interest_all": "1",
            }
        ]
        with self.assertRaises(SchemaChanged) as caught:
            parse_cftc(json.dumps(payload))
        self.assertIn("cftc_contract_market_code", str(caught.exception))


class FredParserTests(unittest.TestCase):
    def test_single_release_parses_documented_shape(self):
        events = parse_fred_release(
            fixture("fred_release_dates_50_2026.json"),
            FRED_BY_ID[50],
            now=NOW,
        )
        self.assertEqual(len(events), 2)
        first = events[0]
        self.assertEqual(first.name, "Employment Situation")
        self.assertEqual(first.kind, "fred_release")
        self.assertEqual(first.scheduled_utc, datetime(2026, 12, 4, 13, 30, tzinfo=timezone.utc))
        self.assertEqual(first.instruments, ("gold", "silver", "copper"))

    def test_fomc_uses_1400_eastern(self):
        payload = json.dumps(
            {
                "release_dates": [
                    {"release_id": 101, "release_name": "FOMC Press Release", "date": "2026-12-04"}
                ]
            }
        ).encode()
        events = parse_fred_release(payload, FRED_BY_ID[101], now=NOW)
        self.assertEqual(events[0].scheduled_utc, datetime(2026, 12, 4, 19, 0, tzinfo=timezone.utc))

    def test_bundle_parses_all_five_releases(self):
        events = parse_fred_bundle(fixture("fred_release_dates_bundle_2026-11-18.json"), now=NOW)
        self.assertEqual(len(events), 8)
        fomc = [event for event in events if event.name == "FOMC Press Release"]
        self.assertEqual(fomc[0].scheduled_utc, datetime(2026, 12, 9, 19, 0, tzinfo=timezone.utc))
        cpi = [event for event in events if event.name == "Consumer Price Index"]
        self.assertEqual(cpi[0].scheduled_utc, datetime(2026, 12, 10, 13, 30, tzinfo=timezone.utc))

    def test_dates_use_eastern_dst(self):
        cpi_payload = json.dumps(
            {
                "release_dates": [
                    {"release_id": 10, "release_name": "Consumer Price Index", "date": "2026-07-14"}
                ]
            }
        ).encode()
        summer_now = datetime(2026, 6, 1, tzinfo=timezone.utc)
        cpi = parse_fred_release(cpi_payload, FRED_BY_ID[10], now=summer_now)
        self.assertEqual(cpi[0].scheduled_utc, datetime(2026, 7, 14, 12, 30, tzinfo=timezone.utc))
        fomc_payload = json.dumps(
            {"release_dates": [{"release_id": 101, "release_name": "FOMC Press Release", "date": "2026-07-29"}]}
        ).encode()
        fomc = parse_fred_release(fomc_payload, FRED_BY_ID[101], now=summer_now)
        self.assertEqual(fomc[0].scheduled_utc, datetime(2026, 7, 29, 18, 0, tzinfo=timezone.utc))

    def test_horizon_filters_past_and_far_future_dates(self):
        payload = json.dumps(
            {
                "release_dates": [
                    {"release_id": 50, "release_name": "Employment Situation", "date": "2026-01-02"},
                    {"release_id": 50, "release_name": "Employment Situation", "date": "2026-12-04"},
                    {"release_id": 50, "release_name": "Employment Situation", "date": "2027-06-04"},
                ]
            }
        ).encode()
        events = parse_fred_release(payload, FRED_BY_ID[50], now=NOW, horizon_days=60)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].scheduled_utc.date().isoformat(), "2026-12-04")

    def test_empty_release_dates_is_valid(self):
        payload = json.dumps({"release_dates": []}).encode()
        self.assertEqual(parse_fred_release(payload, FRED_BY_ID[50], now=NOW), [])

    def test_missing_release_dates_raises(self):
        with self.assertRaises(SchemaChanged):
            parse_fred_release(fixture("fred_malformed_missing_release_dates.json"), FRED_BY_ID[50], now=NOW)

    def test_wrong_release_id_raises(self):
        with self.assertRaises(SchemaChanged) as caught:
            parse_fred_release(fixture("fred_release_dates_50_2026.json"), FRED_BY_ID[10], now=NOW)
        self.assertIn("refusing mixed data", str(caught.exception))

    def test_malformed_date_raises(self):
        payload = json.dumps(
            {"release_dates": [{"release_id": 50, "release_name": "Employment Situation", "date": "04/12/2026"}]}
        ).encode()
        with self.assertRaises(SchemaChanged):
            parse_fred_release(payload, FRED_BY_ID[50], now=NOW)

    def test_bare_response_is_not_accepted_as_bundle(self):
        with self.assertRaises(SchemaChanged):
            parse_fred_bundle(fixture("fred_release_dates_50_2026.json"), now=NOW)

    def test_required_notice_is_exact(self):
        self.assertEqual(
            FRED_NOTICE,
            "This product uses the FRED® API but is not endorsed or certified by the "
            "Federal Reserve Bank of St. Louis.",
        )


class WestmetallParserTests(unittest.TestCase):
    def test_parses_copper_tonnes_and_date(self):
        table = parse_westmetall(fixture("westmetall_2026-11-16.html"))
        self.assertEqual(table.as_of.isoformat(), "2026-11-16")
        by_metal = {row.metal: row for row in table.rows}
        self.assertEqual(by_metal["copper"].stocks_t, 327475.0)
        self.assertEqual(by_metal["copper"].change_t, -1625.0)
        self.assertEqual(by_metal["aluminium"].stocks_t, 539000.0)
        self.assertNotIn("total", by_metal)

    def test_unicode_minus_is_normalised(self):
        table = parse_westmetall(fixture("westmetall_2026-11-16.html"))
        copper = next(row for row in table.rows if row.metal == "copper")
        self.assertEqual(copper.change_t, -1625.0)

    def test_header_not_found_raises(self):
        with self.assertRaises(SchemaChanged) as caught:
            parse_westmetall(fixture("westmetall_no_table.html"))
        self.assertIn("table header not found", str(caught.exception))

    def test_cloudflare_page_raises(self):
        with self.assertRaises(SchemaChanged):
            parse_westmetall(fixture("lme_cloudflare_403.html"))

    def test_empty_body_raises(self):
        with self.assertRaises(SchemaChanged):
            parse_westmetall(b"")

    def test_malformed_stock_number_raises(self):
        page = """
        <html><body><p>LME Stocks 16. November 2026</p>
        <table><tr><th>Metal</th><th>Stocks (t)</th><th>Change (t)</th></tr>
        <tr><td>Copper</td><td>many</td><td>-1</td></tr></table></body></html>
        """
        with self.assertRaises(SchemaChanged):
            parse_westmetall(page)

    def test_missing_copper_row_raises(self):
        page = """
        <html><body><p>LME Stocks 16. November 2026</p>
        <table><tr><th>Metal</th><th>Stocks (t)</th><th>Change (t)</th></tr>
        <tr><td>Zinc</td><td>247,300</td><td>-2,050</td></tr></table></body></html>
        """
        with self.assertRaises(SchemaChanged) as caught:
            parse_westmetall(page)
        self.assertIn("no copper", str(caught.exception))

    def test_blank_copper_value_raises(self):
        page = """
        <html><body><p>LME Stocks 16. November 2026</p>
        <table><tr><th>Metal</th><th>Stocks (t)</th><th>Change (t)</th></tr>
        <tr><td>Copper</td><td></td><td>-1</td></tr></table></body></html>
        """
        with self.assertRaises(SchemaChanged) as caught:
            parse_westmetall(page)
        self.assertIn("blank", str(caught.exception))


class BlockClassificationTests(unittest.TestCase):
    def test_cme_notice_is_named(self):
        reason = classify_block(403, fixture("cmegroup_403.json"))
        self.assertIsNotNone(reason)
        self.assertIn("CME anti-scraping", reason or "")

    def test_cloudflare_challenge_is_named(self):
        reason = classify_block(403, fixture("lme_cloudflare_403.html"))
        self.assertIsNotNone(reason)
        self.assertIn("Cloudflare", reason or "")

    def test_generic_403_is_a_block(self):
        reason = classify_block(403, b"forbidden")
        self.assertIsNotNone(reason)
        self.assertIn("publisher block", reason or "")

    def test_200_is_not_a_block(self):
        self.assertIsNone(classify_block(200, fixture("cmegroup_403.json")))


if __name__ == "__main__":
    unittest.main()
