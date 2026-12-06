from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import _support  # noqa: F401
from test_context_common import add_event, context_config, make_conn

from commodities.context.events import classify_event_time, select_events
from commodities.timeutil import parse_utc

WINDOW_START = "2026-11-10T05:00:00Z"
WINDOW_END = "2026-11-10T05:30:00Z"
NOW = "2026-11-10T05:36:00Z"


class EventSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = make_conn(self.tmp)
        self.config = context_config(self.tmp)

        add_event(self.conn, name="FOMC just passed", scheduled="2026-11-10T05:20:00Z",
                  kind="fomc", instruments=["gold", "silver"])
        add_event(self.conn, name="CPI upcoming", scheduled="2026-11-10T05:50:00Z",
                  kind="release", instruments=["gold", "silver", "copper", "crude"])
        add_event(self.conn, name="Crude only", scheduled="2026-11-10T05:25:00Z",
                  kind="release", instruments=["crude"])
        add_event(self.conn, name="Cancelled gold event", scheduled="2026-11-10T05:25:00Z",
                  kind="fomc", status="cancelled", instruments=["gold"])
        add_event(self.conn, name="Market-wide event", scheduled="2026-11-10T05:55:00Z",
                  kind="release", instruments=[])
        add_event(self.conn, name="Earlier recall", scheduled="2026-11-10T00:30:00Z",
                  kind="fomc", instruments=["gold"])
        add_event(self.conn, name="Too old for recall", scheduled="2026-11-09T22:30:00Z",
                  kind="fomc", instruments=["gold"])
        add_event(self.conn, name="Far future", scheduled="2026-11-10T07:00:00Z",
                  kind="release", instruments=["gold"])
        add_event(self.conn, name="At window start", scheduled="2026-11-10T02:00:00Z",
                  kind="release", instruments=["gold"])
        add_event(self.conn, name="At window end", scheduled="2026-11-10T06:00:00Z",
                  kind="release", instruments=["gold"])
        add_event(self.conn, name="Exactly now", scheduled=NOW,
                  kind="release", instruments=["gold"])

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _select(self):
        return select_events(
            self.conn,
            instrument="gold",
            window_start_utc=parse_utc(WINDOW_START),
            window_end_utc=parse_utc(WINDOW_END),
            config=self.config,
            now=NOW,
        )

    def test_inclusion_phases_and_order(self) -> None:
        events = self._select()
        names = [event.name for event in events]
        self.assertEqual(
            names,
            [
                "Earlier recall",
                "At window start",
                "FOMC just passed",
                "Exactly now",
                "CPI upcoming",
                "Market-wide event",
                "At window end",
            ],
        )
        phases = {event.name: event.phase for event in events}
        self.assertEqual(phases["Earlier recall"], "just_passed")
        self.assertEqual(phases["FOMC just passed"], "just_passed")
        self.assertEqual(phases["CPI upcoming"], "upcoming")
        self.assertEqual(phases["Market-wide event"], "upcoming")
        self.assertEqual(phases["Exactly now"], "just_passed")
        self.assertEqual(phases["At window end"], "upcoming")

    def test_irrelevant_cancelled_and_out_of_window_events_are_excluded(self) -> None:
        names = {event.name for event in self._select()}
        self.assertNotIn("Crude only", names)
        self.assertNotIn("Cancelled gold event", names)
        self.assertNotIn("Too old for recall", names)
        self.assertNotIn("Far future", names)

    def test_short_window_still_uses_recent_recall(self) -> None:
        # A one-minute window with a 3h lookback: the 00:30 event is outside the
        # window but inside the six-hour recall relative to now.
        events = select_events(
            self.conn,
            instrument="gold",
            window_start_utc=parse_utc("2026-11-10T05:29:00Z"),
            window_end_utc=parse_utc("2026-11-10T05:30:00Z"),
            config=self.config,
            now=NOW,
        )
        self.assertIn("Earlier recall", {event.name for event in events})

    def test_classify_event_time_boundary(self) -> None:
        self.assertEqual(
            classify_event_time(parse_utc(NOW), NOW),
            "just_passed",
        )
        self.assertEqual(
            classify_event_time(parse_utc("2026-11-10T05:36:01Z"), NOW),
            "upcoming",
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
