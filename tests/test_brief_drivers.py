"""Brief drivers, events and supply/positioning sections."""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import test_brief_common as kit

from commodities.jobs.brief import MAX_DRIVERS, BriefRequest, run_brief
from commodities.pollers.fred import FRED_NOTICE


def section(body: str, title: str) -> str:
    assert title in body, body
    return body.split(title, 1)[1].split("\n\n", 1)[0]


class BriefDriverTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.config = kit.load_test_config(self.tmp)
        self.conn = kit.make_db(self.tmp)
        self.now = kit.at(18, 3, 0)
        kit.add_run(self.conn, "brief:morning", kit.at(17, 3, 0), status="sent")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def run_and_body(self):
        result = run_brief(self.config, self.conn, BriefRequest("morning", self.now))
        body = self.conn.execute(
            "SELECT body FROM emails WHERE id = ?", (result.email_id,)
        ).fetchone()["body"]
        return result, body

    def test_verified_bullets_are_rendered_with_source_details(self) -> None:
        kit.add_analysis(
            self.conn,
            "gold",
            kit.at(17, 9, 0),
            bullets=[
                "Gold moved after the Fed statement [E1].",
                "The dollar moved in the same window [H1].",
            ],
        )
        result, body = self.run_and_body()
        drivers = section(body, "DRIVERS SINCE LAST BRIEF")
        self.assertIn("Gold moved after the Fed statement", drivers)
        self.assertNotIn("E1", drivers)
        self.assertNotIn("H1", drivers)
        sources = section(body, "SOURCES")
        self.assertIn("E1 FOMC statement", sources)
        self.assertIn("14:10 IST", sources)  # 17 Nov 08:40 UTC = 14:10 IST
        self.assertIn("H1 Synthetic Wire", sources)
        self.assertEqual(result.counts["drivers"], 2)
        self.assertEqual(result.counts["analyses_used"], 1)

    def test_duplicate_bullets_are_removed(self) -> None:
        bullet = "Gold moved after the Fed statement [E1]."
        kit.add_analysis(self.conn, "gold", kit.at(17, 6, 0), bullets=[bullet])
        kit.add_analysis(self.conn, "gold", kit.at(17, 7, 0), bullets=[bullet])
        result, body = self.run_and_body()
        drivers = section(body, "DRIVERS SINCE LAST BRIEF")
        self.assertEqual(drivers.count("Gold moved after the Fed statement"), 1)
        self.assertEqual(result.counts["drivers"], 1)

    def test_driver_cap_keeps_the_newest_eight_and_drops_the_oldest(self) -> None:
        labels = (
            "alpha",
            "bravo",
            "charlie",
            "delta",
            "echo",
            "foxtrot",
            "golf",
            "hotel",
            "india",
            "juliet",
        )
        for index, label in enumerate(labels):
            kit.add_analysis(
                self.conn,
                "gold",
                kit.at(17, 6 + index, 0),
                bullets=[f"Unique driver {label} [E1]."],
            )
        result, body = self.run_and_body()
        drivers = section(body, "DRIVERS SINCE LAST BRIEF")
        self.assertEqual(result.counts["drivers"], MAX_DRIVERS)
        self.assertIn("Unique driver juliet", drivers)
        self.assertNotIn("Unique driver alpha", drivers)
        self.assertNotIn("Unique driver bravo", drivers)

    def test_failed_verdict_is_not_used(self) -> None:
        kit.add_analysis(self.conn, "gold", kit.at(17, 9, 0), verdict="fail")
        result, body = self.run_and_body()
        self.assertIn("No verified driver since the last brief.", body)
        self.assertEqual(result.counts["drivers"], 0)
        self.assertEqual(result.counts["analyses_seen"], 0)

    def test_fallback_analysis_is_not_a_verified_driver(self) -> None:
        # AUDIT P0-1 reproduction: a real two-failure analysis stores
        # verdict='fail', fallback=1 and the verifier's rejected bullets.
        rejected = "The rejected claim that the Fed caused the move [E1]."
        kit.add_analysis(
            self.conn,
            "gold",
            kit.at(17, 9, 0),
            verdict="fail",
            fallback=True,
            bullets=[rejected],
        )
        result, body = self.run_and_body()
        self.assertNotIn("The rejected claim", body)
        self.assertEqual(result.counts["drivers"], 0)
        self.assertEqual(result.counts["analyses_rejected"], 1)
        self.assertIn("No verified driver was found since the last brief.", body)
        self.assertIn("No verified driver since the last brief.", body)

    def test_verified_pass_with_only_numeric_bullets_is_not_no_driver(self) -> None:
        kit.add_analysis(
            self.conn,
            "gold",
            kit.at(17, 9, 0),
            bullets=["Gold fell nine percent [E1].", "The dollar rose three quarters of a percent [H1]."],
        )
        result, body = self.run_and_body()
        self.assertEqual(result.counts["drivers"], 0)
        self.assertEqual(result.counts["analyses_withheld"], 1)
        self.assertEqual(result.counts["analyses_rejected"], 0)
        self.assertIn("Verified analysis withheld", body)
        self.assertIn("withheld", body)
        self.assertNotIn("No verified driver since the last brief.", body)
        self.assertNotIn("No verified driver was found since the last brief.", body)
        self.assertNotIn("nine percent", body)

    def test_empty_verifier_bullets_use_the_top_analyst_driver(self) -> None:
        kit.add_analysis(
            self.conn,
            "gold",
            kit.at(17, 9, 0),
            bullets=[],
            analyst_claim="Fed guidance was the top-ranked driver",
            analyst_cites=("E1",),
        )
        result, body = self.run_and_body()
        self.assertIn("Fed guidance was the top-ranked driver", section(body, "DRIVERS SINCE LAST BRIEF"))
        self.assertIn("FOMC statement", section(body, "SOURCES"))
        self.assertEqual(result.counts["drivers"], 1)

    def test_uncitable_bullets_are_skipped_rather_than_rendered_without_a_source(self) -> None:
        kit.add_analysis(
            self.conn,
            "gold",
            kit.at(17, 9, 0),
            bullets=["No citation at all"],
            analyst_cites=(),
        )
        result, body = self.run_and_body()
        self.assertNotIn("No citation at all", body)
        self.assertEqual(result.counts["drivers"], 0)

    def test_headline_only_and_data_citations_are_labelled(self) -> None:
        when = kit.at(17, 9, 0)
        context = kit.context_pack("gold", when)
        context["items"][0]["text"] = ""
        bullets = [
            "Gold moved on the headline [H1].",
            "Registered stocks fell [D1].",
        ]
        kit.add_analysis(self.conn, "gold", when, bullets=bullets, context=context)
        _, body = self.run_and_body()
        drivers = " ".join(section(body, "DRIVERS SINCE LAST BRIEF").split())
        sources = " ".join(section(body, "SOURCES").split())
        self.assertNotIn("headline only", drivers)
        self.assertIn("headline only", sources)
        self.assertIn("COMEX gold registered stocks, CME", sources)
        self.assertIn("as of", sources)

    def test_non_brief_instrument_analyses_are_skipped(self) -> None:
        kit.add_analysis(self.conn, "usdinr", kit.at(17, 9, 0))
        result, body = self.run_and_body()
        self.assertIn("No verified driver since the last brief.", body)
        self.assertEqual(result.counts["analyses_skipped"], 1)


class BriefEventsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.config = kit.load_test_config(self.tmp)
        self.conn = kit.make_db(self.tmp)
        self.now = kit.at(18, 3, 0)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def run_and_body(self):
        result = run_brief(self.config, self.conn, BriefRequest("morning", self.now))
        body = self.conn.execute(
            "SELECT body FROM emails WHERE id = ?", (result.email_id,)
        ).fetchone()["body"]
        return result, body

    def test_only_events_inside_the_next_24_hours_are_rendered(self) -> None:
        kit.add_event(self.conn, "Past release", self.now - timedelta(hours=1), kind="eia")
        kit.add_event(self.conn, "FOMC statement", self.now + timedelta(hours=1), kind="fomc")
        kit.add_event(self.conn, "Cancelled auction", self.now + timedelta(hours=2), status="cancelled")
        kit.add_event(self.conn, "Too far ahead", self.now + timedelta(hours=25), kind="fred")

        result, body = self.run_and_body()
        events = section(body, "EVENTS NEXT 24 HOURS")
        self.assertIn("FOMC statement", events)
        self.assertIn("18 Nov, 09:30 IST (04:00 UTC)", events)
        self.assertNotIn("Past release", events)
        self.assertNotIn("Cancelled auction", events)
        self.assertNotIn("Too far ahead", events)
        self.assertEqual(result.counts["events"], 1)

    def test_empty_event_section_says_so(self) -> None:
        _, body = self.run_and_body()
        self.assertIn("Nothing scheduled in the next 24 hours.", body)

    def test_fred_event_carries_the_required_notice(self) -> None:
        kit.add_event(
            self.conn,
            "Consumer Price Index",
            self.now + timedelta(hours=1),
            kind="fred_release",
        )
        _, body = self.run_and_body()
        self.assertIn(FRED_NOTICE, body)
        self.assertIn("Consumer Price Index", section(body, "EVENTS NEXT 24 HOURS"))

    def test_brief_without_fred_material_omits_the_notice(self) -> None:
        kit.add_event(
            self.conn,
            "FOMC statement",
            self.now + timedelta(hours=1),
            kind="fomc",
        )
        _, body = self.run_and_body()
        self.assertNotIn(FRED_NOTICE, body)

    def test_below_threshold_fred_event_keeps_the_notice(self) -> None:
        kit.add_event(
            self.conn,
            "Consumer Price Index",
            self.now - timedelta(hours=1),
            kind="fred_release",
            status="below_threshold",
        )
        result, body = self.run_and_body()
        events = " ".join(section(body, "EVENTS NEXT 24 HOURS").split())
        self.assertIn("Consumer Price Index", events)
        self.assertIn("fred_release", events)
        self.assertIn("below threshold at window close; no alert", events)
        self.assertIn(FRED_NOTICE, body)
        self.assertEqual(result.counts["fred_notice"], 1)

    def test_below_threshold_event_is_rendered_as_a_note_only(self) -> None:
        kit.add_event(
            self.conn,
            "FOMC statement",
            self.now - timedelta(hours=1),
            kind="fomc",
            status="below_threshold",
        )
        result, body = self.run_and_body()
        events = " ".join(section(body, "EVENTS NEXT 24 HOURS").split())
        self.assertIn("FOMC statement", events)
        self.assertIn("below threshold at window close; no alert", events)
        self.assertEqual(result.counts["events"], 1)


class BriefSupplyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.config = kit.load_test_config(self.tmp)
        self.conn = kit.make_db(self.tmp)
        self.now = kit.at(18, 3, 0)
        kit.add_run(self.conn, "brief:morning", kit.at(17, 3, 0), status="sent")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def run_and_body(self):
        result = run_brief(self.config, self.conn, BriefRequest("morning", self.now))
        body = self.conn.execute(
            "SELECT body FROM emails WHERE id = ?", (result.email_id,)
        ).fetchone()["body"]
        return result, body

    def test_latest_observation_is_compared_with_the_previous_one(self) -> None:
        kit.add_observation(
            self.conn,
            "COMEX gold registered stocks",
            kit.at(16, 13, 0),
            20.4,
            first_seen=kit.at(16, 13, 0),
            unit="million oz",
            source="CME",
        )
        kit.add_observation(
            self.conn,
            "COMEX gold registered stocks",
            kit.at(17, 13, 0),
            19.8,
            first_seen=kit.at(17, 13, 5),
            unit="million oz",
            source="CME",
        )
        result, body = self.run_and_body()
        supply = " ".join(section(body, "SUPPLY AND POSITIONING").split())
        self.assertIn("COMEX gold registered stocks: 19.8 million oz", supply)
        self.assertIn("change -0.6", supply)
        self.assertIn("as of 17 Nov, 18:30 IST (13:00 UTC)", supply)
        self.assertIn("CME", supply)
        self.assertEqual(result.counts["observations"], 1)

    def test_series_without_a_new_observation_is_not_repeated(self) -> None:
        kit.add_observation(
            self.conn,
            "CFTC gold net long",
            kit.at(10, 13, 0),
            214000,
            first_seen=kit.at(10, 13, 0),
            unit="contracts",
            source="CFTC",
        )
        _, body = self.run_and_body()
        self.assertNotIn("CFTC gold net long", section(body, "SUPPLY AND POSITIONING"))
        self.assertIn("No new supply or positioning data.", body)

    def test_first_observation_without_a_previous_value_is_still_shown(self) -> None:
        kit.add_observation(
            self.conn,
            "LME copper stocks",
            kit.at(17, 10, 0),
            150000,
            first_seen=kit.at(17, 10, 5),
            unit="t",
            source="LME",
        )
        _, body = self.run_and_body()
        supply = " ".join(section(body, "SUPPLY AND POSITIONING").split())
        self.assertIn("LME copper stocks: 150,000 t", supply)
        self.assertIn("as of 17 Nov, 15:30 IST (10:00 UTC)", supply)
        self.assertNotIn("change", supply)


if __name__ == "__main__":
    unittest.main()
