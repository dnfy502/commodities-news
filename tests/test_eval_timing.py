"""Timing classification and consequence acknowledgement."""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import test_eval_support as kit

from commodities.eval.timing import analyse_timing


def timing_context(start, end):
    return {
        "trigger": {
            "instrument": "gold",
            "move_pct": -1.2,
            "window_utc": [kit.iso(start), kit.iso(end)],
        },
        "prices": [],
        "items": [
            {
                "id": "H1",
                "source": "Synthetic Wire",
                "pub_utc": kit.iso(start - timedelta(minutes=10)),
                "seen_utc": kit.iso(start - timedelta(minutes=5)),
                "title": "Before the move",
                "text": "Synthetic.",
            },
            {
                "id": "H2",
                "source": "Synthetic Wire",
                "pub_utc": kit.iso(start + timedelta(minutes=10)),
                "seen_utc": kit.iso(start + timedelta(minutes=15)),
                "title": "After the move",
                "text": "Synthetic.",
            },
        ],
        "data": [
            {
                "id": "D1",
                "series": "Synthetic stocks",
                "value": 1.0,
                "change": 0.0,
                "as_of_utc": kit.iso(start - timedelta(hours=1)),
                "unit": "t",
                "source": "Synthetic",
            }
        ],
        "events": [
            {
                "id": "E1",
                "name": "Synthetic event",
                "time_utc": kit.iso(start - timedelta(minutes=5)),
                "kind": "other",
            }
        ],
    }


def timing_analyst(*, summary="Synthetic analyst summary."):
    return {
        "no_clear_driver": False,
        "summary": summary,
        "drivers": [
            {"rank": 1, "claim": "Before only", "cites": ["H1"], "timing": "before", "confidence": "high"},
            {"rank": 2, "claim": "After and acknowledged", "cites": ["H2"], "timing": "after", "confidence": "medium"},
            {"rank": 3, "claim": "Unknown citation", "cites": ["H9"], "timing": "before", "confidence": "low"},
            {"rank": 4, "claim": "Mixed but declared before", "cites": ["H1", "H2"], "timing": "before", "confidence": "medium"},
        ],
        "other_instruments": "",
        "unknowns": [],
    }


class TimingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = kit.make_db(self.tmp)
        self.start = kit.at(18, 4, 0)
        self.end = self.start + timedelta(minutes=30)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_before_after_unclear_and_acknowledgement(self) -> None:
        kit.add_analysis(
            self.conn,
            "gold",
            self.start,
            self.end,
            context=timing_context(self.start, self.end),
            analyst=timing_analyst(),
            created_at=self.end + timedelta(minutes=5),
        )
        report = analyse_timing(
            self.conn,
            start=kit.END - timedelta(days=14),
            end=kit.END,
        )
        self.assertEqual(report.analyses_total, 1)
        self.assertEqual(report.drivers_total, 4)
        self.assertEqual(report.drivers_without_cites, 0)
        self.assertEqual(report.drivers_with_classified_cites, 3)
        self.assertEqual(report.drivers_with_after_source, 2)
        self.assertEqual(report.drivers_acknowledged, 1)
        self.assertAlmostEqual(report.consequence_risk_pct, 200.0 / 3.0, places=4)
        self.assertAlmostEqual(report.acknowledgement_pct, 50.0)
        self.assertAlmostEqual(report.source_consequence_pct, 50.0)
        self.assertEqual(report.cited_sources_total, 5)
        self.assertEqual(report.before_count, 2)
        self.assertEqual(report.after_count, 2)
        self.assertEqual(report.unclear_count, 1)

        analysis = report.analyses[0]
        self.assertEqual(
            [driver.classification for driver in analysis.drivers],
            ["before", "after", "unclear", "after"],
        )
        self.assertEqual(
            [driver.acknowledged for driver in analysis.drivers],
            [False, True, False, False],
        )
        checks = analysis.drivers[0].checks
        self.assertEqual(checks[0].classification, "before")
        self.assertEqual(checks[0].kind, "item")

    def test_consequence_wording_acknowledges_a_post_move_source(self) -> None:
        analyst = timing_analyst(
            summary="The headline may be a consequence, not a cause."
        )
        # Remove the structured-after driver so only the mixed driver remains,
        # and make it cite H2 with a declared timing of before.
        analyst["drivers"] = [
            {
                "rank": 1,
                "claim": "The headline came after the move.",
                "cites": ["H2"],
                "timing": "before",
                "confidence": "low",
            }
        ]
        kit.add_analysis(
            self.conn,
            "gold",
            self.start,
            self.end,
            context=timing_context(self.start, self.end),
            analyst=analyst,
        )
        report = analyse_timing(
            self.conn,
            start=kit.END - timedelta(days=14),
            end=kit.END,
        )
        self.assertEqual(report.drivers_with_after_source, 1)
        self.assertEqual(report.drivers_acknowledged, 1)
        self.assertAlmostEqual(report.consequence_risk_pct, 100.0)

    def test_unreadable_analyst_json_is_counted_not_raised(self) -> None:
        kit.add_analysis(
            self.conn,
            "gold",
            self.start,
            self.end,
            analyst="{not valid json",
        )
        report = analyse_timing(
            self.conn,
            start=kit.END - timedelta(days=14),
            end=kit.END,
        )
        self.assertEqual(report.analyses_total, 1)
        self.assertEqual(report.analyses_unreadable, 1)
        self.assertEqual(report.drivers_total, 0)
        self.assertIsNone(report.consequence_risk_pct)
        self.assertTrue(any("unreadable" in warning for warning in report.warnings))

    def test_missing_trigger_window_makes_every_citation_unclear(self) -> None:
        context = {
            "items": [
                {
                    "id": "H1",
                    "source": "Synthetic Wire",
                    "pub_utc": kit.iso(self.start - timedelta(minutes=10)),
                    "seen_utc": kit.iso(self.start - timedelta(minutes=5)),
                    "title": "Before the move",
                    "text": "Synthetic.",
                }
            ]
        }
        kit.add_analysis(
            self.conn,
            "gold",
            self.start,
            self.end,
            context=context,
            analyst=timing_analyst(),
            with_trigger=False,
        )
        report = analyse_timing(
            self.conn,
            start=kit.END - timedelta(days=14),
            end=kit.END,
        )
        self.assertEqual(report.analyses_without_window, 1)
        self.assertEqual(report.before_count, 0)
        self.assertEqual(report.after_count, 0)
        self.assertEqual(report.unclear_count, 5)
        self.assertIsNone(report.consequence_risk_pct)

    def test_no_analyses_reports_n_zero(self) -> None:
        report = analyse_timing(
            self.conn,
            start=kit.END - timedelta(days=14),
            end=kit.END,
        )
        self.assertEqual(report.analyses_total, 0)
        self.assertIsNone(report.consequence_risk_pct)
        self.assertTrue(any("n=0" in warning for warning in report.warnings))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
