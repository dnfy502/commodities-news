"""Brief move table: four rows, period returns, rolls and gaps."""

from __future__ import annotations

import re
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import test_brief_common as kit

from commodities.jobs.brief import BriefRequest, run_brief


def move_section(body: str) -> str:
    marker = "MOVES SINCE LAST BRIEF"
    assert marker in body, body
    return body.split(marker, 1)[1].split("\n\n", 1)[0]


def rows(body: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in move_section(body).splitlines():
        for name in ("Gold", "Silver", "Copper", "Crude"):
            if re.match(rf"^  {name}\s", line):
                parsed[name] = line
    return parsed


class BriefMoveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.config = kit.load_test_config(self.tmp)
        self.conn = kit.make_db(self.tmp)
        self.now = kit.at(18, 3, 0)
        # A previous brief makes the period exactly 24 hours, so the latest
        # session is unambiguous.
        kit.add_run(self.conn, "brief:morning", kit.at(17, 3, 0), status="sent")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def run_and_body(self, *, now=None):
        result = run_brief(
            self.config, self.conn, BriefRequest("morning", now or self.now)
        )
        row = self.conn.execute(
            "SELECT body FROM emails WHERE id = ?", (result.email_id,)
        ).fetchone()
        return result, row["body"]

    # -- shape ----------------------------------------------------------

    def test_table_always_has_four_rows_and_na_without_ticks(self) -> None:
        result, body = self.run_and_body()
        section = move_section(body)
        self.assertEqual(section.count("n/a"), 4)
        parsed = rows(body)
        self.assertEqual(list(parsed), ["Gold", "Silver", "Copper", "Crude"])
        for line in parsed.values():
            self.assertIn("n/a", line)
        self.assertEqual(result.counts["moves"], 4)
        self.assertEqual(result.counts["moves_unavailable"], 4)

    def test_reduced_config_still_renders_four_commodity_rows(self) -> None:
        config = kit.load_test_config(
            self.tmp,
            instruments={"gold": kit.instruments_config()["gold"]},
        )
        result = run_brief(config, self.conn, BriefRequest("morning", self.now))
        body = self.conn.execute(
            "SELECT body FROM emails WHERE id = ?", (result.email_id,)
        ).fetchone()["body"]
        parsed = rows(body)
        self.assertEqual(list(parsed), ["Gold", "Silver", "Copper", "Crude"])

    # -- maths ----------------------------------------------------------

    def test_period_return_is_computed_from_the_last_tick_before_the_period(self) -> None:
        kit.add_ticks(
            self.conn,
            "gold",
            [
                (kit.at(17, 3, 30), 100.0),
                (kit.at(17, 15, 0), 105.0),
                (kit.at(17, 17, 55), 110.0),
            ],
        )
        result, body = self.run_and_body()
        line = rows(body)["Gold"]
        self.assertIn("+10.0%", line)
        self.assertIn("14h25m", line)
        self.assertEqual(result.counts["moves_available"], 1)
        self.assertEqual(result.counts["qualifying_moves"], 1)

    def test_period_window_and_latest_tick_are_in_ist_with_utc(self) -> None:
        kit.add_ticks(self.conn, "gold", [(kit.at(17, 3, 30), 100.0), (kit.at(17, 17, 55), 104.0)])
        _, body = self.run_and_body()
        section = move_section(body)
        self.assertIn("Period: 17 Nov 2026 08:30 IST to 18 Nov 2026 08:30 IST", section)
        self.assertIn("2026-11-17T03:00:00Z to 2026-11-18T03:00:00Z", section)
        self.assertIn("Latest tick", section)
        self.assertIn("17 Nov 2026 23:25 IST [2026-11-17T17:55:00Z]", section)

    def test_roll_without_a_baseline_in_the_new_source_is_na(self) -> None:
        kit.add_ticks(
            self.conn,
            "gold",
            [(kit.at(17, 3, 30), 100.0), (kit.at(17, 12, 0), 105.0)],
            source="kite:GOLD26DECFUT",
        )
        kit.add_ticks(
            self.conn,
            "gold",
            [(kit.at(17, 17, 55), 200.0)],
            source="kite:GOLD27FEBFUT",
        )
        _, body = self.run_and_body()
        line = rows(body)["Gold"]
        self.assertIn("n/a", line)
        self.assertNotIn("+100", line)
        self.assertIn("17 Nov 2026 23:25 IST", line)

    def test_roll_uses_only_the_latest_contract_return(self) -> None:
        kit.add_ticks(
            self.conn,
            "gold",
            [(kit.at(17, 3, 30), 100.0), (kit.at(17, 12, 0), 105.0)],
            source="kite:GOLD26DECFUT",
        )
        kit.add_ticks(
            self.conn,
            "gold",
            [(kit.at(17, 3, 30), 200.0), (kit.at(17, 17, 55), 202.0)],
            source="kite:GOLD27FEBFUT",
        )
        _, body = self.run_and_body()
        line = rows(body)["Gold"]
        self.assertIn("+1.0%", line)
        self.assertNotIn("+102", line)
        self.assertNotIn("+2.0%", line)

    def test_overnight_gap_is_not_spliced_into_the_return(self) -> None:
        # Monday's close and Tuesday's open are different sessions.  The
        # latest session is Tuesday, so only Tuesday's move is reported.
        kit.add_ticks(
            self.conn,
            "gold",
            [(kit.at(16, 23, 0), 100.0), (kit.at(16, 23, 25), 105.0)],
        )
        kit.add_ticks(
            self.conn,
            "gold",
            [(kit.at(17, 3, 30), 150.0), (kit.at(17, 17, 55), 153.0)],
        )
        _, body = self.run_and_body()
        line = rows(body)["Gold"]
        self.assertIn("+2.0%", line)
        self.assertNotIn("+53", line)

    def test_partial_data_is_na_not_a_false_number(self) -> None:
        # A baseline but no endpoint near the session close.
        kit.add_ticks(self.conn, "gold", [(kit.at(17, 3, 30), 100.0)])
        _, body = self.run_and_body()
        self.assertIn("n/a", rows(body)["Gold"])

        # Fact tables are append-only now, so use a second database rather
        # than deleting the first tick.
        second = kit.make_db(self.tmp / "second")
        try:
            kit.add_run(second, "brief:morning", kit.at(17, 3, 0), status="sent")
            kit.add_ticks(second, "gold", [(kit.at(17, 17, 55), 100.0)])
            result = run_brief(
                self.config,
                second,
                BriefRequest("morning", self.now + timedelta(hours=2)),
            )
            second_body = second.execute(
                "SELECT body FROM emails WHERE id = ?", (result.email_id,)
            ).fetchone()["body"]
        finally:
            second.close()
        self.assertIn("n/a", rows(second_body)["Gold"])

    def test_flat_threshold_does_not_turn_a_tiny_move_into_a_number(self) -> None:
        kit.add_ticks(self.conn, "gold", [(kit.at(17, 3, 30), 100.0), (kit.at(17, 17, 55), 100.01)])
        _, body = self.run_and_body()
        self.assertIn("flat", rows(body)["Gold"])

    # -- quiet day ------------------------------------------------------

    def test_sub_floor_moves_and_no_drivers_make_a_quiet_but_sent_brief(self) -> None:
        for instrument, move in (("gold", 0.1), ("silver", -0.2), ("copper", 0.3), ("crude", -0.4)):
            kit.add_ticks(
                self.conn,
                instrument,
                [(kit.at(17, 3, 30), 100.0), (kit.at(17, 17, 55), 100.0 + move)],
            )
        result, body = self.run_and_body()
        self.assertIn("Nothing unusual since the last brief.", body)
        self.assertEqual(result.counts["quiet"], 1)
        self.assertEqual(result.counts["qualifying_moves"], 0)
        self.assertIn(result.status, ("sent", "dry_run"))

    def test_qualifying_move_removes_the_quiet_summary(self) -> None:
        kit.add_ticks(
            self.conn,
            "gold",
            [(kit.at(17, 3, 30), 100.0), (kit.at(17, 17, 55), 100.7)],
        )
        result, body = self.run_and_body()
        self.assertNotIn("Nothing unusual since the last brief.", body)
        self.assertEqual(result.counts["quiet"], 0)
        self.assertEqual(result.counts["qualifying_moves"], 1)


if __name__ == "__main__":
    unittest.main()
