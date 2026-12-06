"""Fixture-driven end-to-end brief render (NullMailer, no network)."""

from __future__ import annotations

import email
import tempfile
import unittest
from pathlib import Path

import test_brief_common as kit

from commodities.jobs.brief import BriefRequest, run_brief
from commodities.mail.templates import FOOTER, MAX_WIDTH


class FixtureBriefTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.config = kit.load_test_config(self.tmp)
        self.conn = kit.make_db(self.tmp)
        self.seed = kit.read_seed("brief_seed.json")
        kit.load_brief_seed(self.conn, self.seed)
        self.now = kit.parse_utc(self.seed["now"])
        self.result = run_brief(
            self.config,
            self.conn,
            BriefRequest("morning", self.now),
        )
        self.body = self.conn.execute(
            "SELECT body FROM emails WHERE id = ?", (self.result.email_id,)
        ).fetchone()["body"]

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_seed_produces_one_readable_dry_run_brief(self) -> None:
        self.assertEqual(self.result.status, "dry_run")
        self.assertEqual(self.result.subject, "[Brief] Morning 18 Nov")
        files = sorted(self.config.paths.outbox_dir.glob("*.eml"))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].parent, self.config.paths.outbox_dir)
        self.assertEqual(files[0].parent.name, "outbox")
        self.assertEqual(files[0].parent.parent.name, "var")

        parsed = email.message_from_bytes(files[0].read_bytes(), policy=email.policy.default)
        self.assertEqual(parsed["Subject"], "[Brief] Morning 18 Nov")
        self.assertEqual(parsed["From"], kit.SENDER)
        self.assertIn(kit.READERS[0], parsed["To"])
        self.assertEqual(parsed["X-Commodities-Kind"], "brief")
        mime_body = parsed.get_body(preferencelist=("plain",)).get_content()
        self.assertIn("MORNING BRIEF", mime_body)
        self.assertIn(FOOTER, mime_body)
        html_body = parsed.get_body(preferencelist=("html",)).get_content()
        self.assertIn("COMMODITIES BRIEFING", html_body)
        self.assertIn("[Brief] Morning 18 Nov", html_body)

    def test_move_table_shows_returns_na_and_latest_ticks(self) -> None:
        section = self.body.split("MOVES SINCE LAST BRIEF", 1)[1].split("\n\n", 1)[0]
        self.assertIn("Gold", section)
        self.assertIn("+1.2%", section)
        self.assertIn("Silver", section)
        self.assertIn("-1.5%", section)
        self.assertIn("Crude", section)
        self.assertIn("+2.5%", section)
        self.assertIn("Copper", section)
        copper = next(line for line in section.splitlines() if line.strip().startswith("Copper"))
        self.assertIn("n/a", copper)
        self.assertIn("Period:", section)
        self.assertIn("Latest tick", section)

    def test_drivers_are_deduped_and_keep_their_sources(self) -> None:
        drivers = self.body.split("DRIVERS SINCE LAST BRIEF", 1)[1].split("\n\n", 1)[0]
        self.assertIn("Gold gained as the dollar softened", drivers)
        self.assertEqual(drivers.count("Gold gained as the dollar softened"), 1)
        self.assertIn("Silver tracked gold higher", drivers)
        self.assertIn("An unplanned outage report supported crude", drivers)
        self.assertNotIn("H1 Synthetic Wire", drivers)
        self.assertNotIn("E1 FOMC statement", drivers)
        sources = self.body.split("SOURCES", 1)[1].split("\n\n", 1)[0]
        self.assertIn("H1 Synthetic Wire", sources)
        self.assertIn("E1 FOMC statement", sources)

    def test_events_and_supply_sections_are_populated(self) -> None:
        events = self.body.split("EVENTS NEXT 24 HOURS", 1)[1].split("\n\n", 1)[0]
        self.assertIn("EIA weekly petroleum status", events)
        self.assertIn("FOMC statement", events)
        self.assertNotIn("Past FRED release", events)
        self.assertNotIn("Too far ahead", events)
        supply = " ".join(self.body.split("SUPPLY AND POSITIONING", 1)[1].split("\n\n", 1)[0].split())
        self.assertIn("COMEX gold registered stocks: 19.8 million oz", supply)
        self.assertIn("change -0.6", supply)
        self.assertIn("LME copper stocks: 150,000 t", supply)
        self.assertNotIn("CFTC gold net long", supply)

    def test_body_is_phone_readable(self) -> None:
        for line in self.body.splitlines():
            if line == FOOTER:
                continue
            self.assertLessEqual(len(line), MAX_WIDTH, line)


if __name__ == "__main__":
    unittest.main()
