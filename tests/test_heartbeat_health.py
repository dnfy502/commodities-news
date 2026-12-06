"""Heartbeat: health triggers, all-clear, budget and secret hygiene."""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import test_brief_common as kit

from commodities.db import sync_feeds, update_feed_health
from commodities.jobs.cycle import _spend_today
from commodities.jobs.heartbeat import HEARTBEAT_DEDUPE_MINUTES, run_heartbeat


class HeartbeatTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.config = kit.load_test_config(self.tmp)
        self.conn = kit.make_db(self.tmp)
        self.closed = kit.at(18, 3, 0)  # 08:30 IST, before the MCX open
        self.open = kit.at(18, 6, 0)  # 11:30 IST, session open

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def run_hb(self, *, now=None, always=False, mailer=None, dry_run=True):
        return run_heartbeat(
            self.config,
            self.conn,
            now=now or self.closed,
            always=always,
            mailer=mailer,
            dry_run=dry_run,
        )

    def body(self, result) -> str:
        assert result.email_id is not None
        row = self.conn.execute(
            "SELECT body FROM emails WHERE id = ?", (result.email_id,)
        ).fetchone()
        return row["body"]

    def seed_fresh_prices(self, now) -> None:
        for instrument in kit.FLOORS:
            kit.add_ticks(self.conn, instrument, [(now - timedelta(minutes=2), 100.0)])

    def test_all_clear_does_not_send(self) -> None:
        result = self.run_hb()
        self.assertEqual(result.status, "suppressed")
        self.assertIsNone(result.email_id)
        self.assertEqual(result.problems, ())
        self.assertIn("no problems detected", result.reason)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0], 0
        )

    def test_always_true_sends_a_daily_note(self) -> None:
        mailer = kit.RecordingMailer()
        result = self.run_hb(always=True, mailer=mailer)
        self.assertEqual(result.status, "sent")
        self.assertEqual(result.subject, "[Health]")
        self.assertEqual(result.recipients, kit.READERS)
        message = mailer.messages[0]
        self.assertEqual(message.subject, "[Health]")
        self.assertEqual(message.recipients, kit.READERS)
        self.assertEqual(message.sender, kit.SENDER)
        body = self.body(result)
        self.assertIn("HEALTH CHECK", body)
        self.assertIn("No problems detected.", body)
        self.assertIn("Feeds: 0 enabled, 0 alive, 0 stale.", body)
        self.assertIn("LLM spend today: $0.00 of $5.00.", body)

    def test_same_now_does_not_send_a_second_health_email(self) -> None:
        mailer = kit.RecordingMailer()
        first = self.run_hb(always=True, mailer=mailer)
        second = self.run_hb(always=True, mailer=mailer)
        self.assertEqual(first.status, "sent")
        self.assertEqual(second.status, "suppressed")
        self.assertIn("already sent", second.reason)
        self.assertEqual(len(mailer.messages), 1)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM emails WHERE kind='health'"
            ).fetchone()[0],
            1,
        )

    def test_dedupe_window_is_documented(self) -> None:
        mailer = kit.RecordingMailer()
        self.run_hb(always=True, mailer=mailer)
        second = self.run_hb(
            now=self.closed + timedelta(minutes=HEARTBEAT_DEDUPE_MINUTES // 2),
            always=True,
            mailer=mailer,
        )
        self.assertEqual(second.status, "suppressed")
        third = self.run_hb(
            now=self.closed + timedelta(minutes=HEARTBEAT_DEDUPE_MINUTES + 1),
            always=True,
            mailer=mailer,
        )
        self.assertEqual(third.status, "sent")

    # -- problems -------------------------------------------------------

    def test_stale_feed_triggers_health(self) -> None:
        self.config = kit.load_test_config(
            self.tmp,
            feeds=[
                {
                    "name": "stale_wire",
                    "url": "https://example.com/feed.xml",
                    "role": "wire",
                    "enabled": True,
                    "reason": "",
                }
            ],
        )
        mapping = sync_feeds(self.conn, self.config.feeds, now=self.closed)
        update_feed_health(
            self.conn,
            mapping["stale_wire"],
            status="alive",
            checked_utc=self.closed,
            http_status=200,
            newest_item_utc=self.closed - timedelta(hours=30),
        )
        result = self.run_hb()
        self.assertEqual(result.status, "dry_run")
        self.assertEqual(result.counts["stale_feeds"], 1)
        body = self.body(result)
        self.assertIn("STALE FEEDS", body)
        self.assertIn("stale_wire", body)
        self.assertIn("30.0h old", body)

    def test_prices_stopped_during_a_session_triggers_health(self) -> None:
        for instrument in kit.FLOORS:
            age = 60 if instrument == "silver" else 2
            kit.add_ticks(
                self.conn,
                instrument,
                [(self.open - timedelta(minutes=age), 100.0)],
            )
        result = self.run_hb(now=self.open)
        self.assertEqual(result.status, "dry_run")
        self.assertEqual(result.counts["prices_stopped"], 1)
        body = self.body(result)
        self.assertIn("PRICES STOPPED", body)
        self.assertIn("Silver", body)
        self.assertIn("60 min old", body)
        self.assertIn("stale limit 15 min", body)
        silver = next(
            check for check in result.checks["prices"] if check["instrument"] == "silver"
        )
        self.assertTrue(silver["market_open"])
        self.assertGreaterEqual(silver["age_minutes"], 60)

    def test_market_closed_does_not_flag_missing_prices(self) -> None:
        result = self.run_hb(now=self.closed)
        self.assertEqual(result.status, "suppressed")
        self.assertEqual(result.counts["prices_stopped"], 0)

    def test_failed_send_triggers_health(self) -> None:
        self.seed_fresh_prices(self.open)
        kit.add_email(
            self.conn,
            self.open - timedelta(hours=2),
            kind="alert",
            subject="[Commodities] Gold +1.2%",
            status="failed",
            error="SMTP timeout",
        )
        result = self.run_hb(now=self.open)
        self.assertEqual(result.status, "dry_run")
        self.assertEqual(result.counts["send_failures"], 1)
        body = self.body(result)
        self.assertIn("SEND FAILURES", body)
        self.assertIn("[Commodities] Gold +1.2%", body)
        self.assertIn("SMTP timeout", body)

    def test_run_log_error_triggers_health(self) -> None:
        kit.add_run(
            self.conn,
            "cycle",
            self.closed - timedelta(hours=6),
            ok=False,
            failure="synthetic cycle failure",
        )
        result = self.run_hb()
        self.assertEqual(result.status, "dry_run")
        self.assertEqual(result.counts["run_errors"], 1)
        body = self.body(result)
        flat = " ".join(body.split())
        self.assertIn("NOTES", body)
        self.assertIn("cycle run failed", flat)
        self.assertIn("synthetic cycle failure", flat)

    def test_old_unfinished_run_is_reported_but_a_fresh_one_is_not(self) -> None:
        self.conn.execute(
            """
            INSERT INTO run_log (component, started_utc, finished_utc, ok, detail, created_at)
            VALUES ('crashed_job', ?, NULL, 0, '{}', ?)
            """,
            (
                (self.closed - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                (self.closed - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
        )
        self.conn.execute(
            """
            INSERT INTO run_log (component, started_utc, finished_utc, ok, detail, created_at)
            VALUES ('still_running', ?, NULL, 0, '{}', ?)
            """,
            (
                (self.closed - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                (self.closed - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
        )
        self.conn.commit()
        result = self.run_hb()
        body = self.body(result)
        self.assertIn("crashed_job", body)
        self.assertIn("unfinished run", body)
        self.assertNotIn("still_running", body)

    def test_daily_spend_matches_cycle_and_counts_allowance_and_memory_only(self) -> None:
        # analyses: charged cost + OpenCode Go allowance.
        self.conn.execute(
            """
            INSERT INTO analyses (
                trigger_id, context_json, model_analyst, model_verifier, verdict,
                cost_usd, allowance_usd, created_at
            ) VALUES (NULL, '{}', 'm', 'm', 'pass', 1.0, 2.0, ?)
            """,
            ((self.closed - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),),
        )
        trace_rows = [
            ("memory_updater", 0.5, self.closed - timedelta(hours=1)),
            # These mirror the analyses row above and must not be added again.
            ("analyst", 7.0, self.closed - timedelta(hours=1)),
            ("verifier", 7.0, self.closed - timedelta(hours=1)),
            # A previous IST day must not leak into today's spend.
            ("memory_updater", 4.0, self.closed - timedelta(days=2)),
        ]
        for role, cost, when in trace_rows:
            self.conn.execute(
                """
                INSERT INTO agent_traces (
                    ts_utc, agent_role, model, prompt_json, cost_usd, ok
                ) VALUES (?, ?, 'm', '{}', ?, 1)
                """,
                (when.strftime("%Y-%m-%dT%H:%M:%SZ"), role, cost),
            )
        self.conn.commit()

        result = self.run_hb(always=True)

        self.assertEqual(result.spend_today_usd, 3.5)
        self.assertAlmostEqual(
            result.spend_today_usd, _spend_today(self.conn, self.closed), places=6
        )
        body = " ".join(self.body(result).split())
        self.assertIn("LLM spend today: $3.50 of $5.00.", body)

    def test_llm_budget_over_cap_triggers_health(self) -> None:
        self.conn.execute(
            """
            INSERT INTO analyses (
                trigger_id, context_json, model_analyst, model_verifier, verdict,
                cost_usd, allowance_usd, created_at
            ) VALUES (NULL, '{}', 'm', 'm', 'pass', 7.0, 5.0, ?)
            """,
            ((self.closed - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),),
        )
        self.conn.commit()
        result = self.run_hb()
        self.assertEqual(result.status, "dry_run")
        self.assertEqual(result.counts["budget_over"], 1)
        self.assertEqual(result.spend_today_usd, 12.0)
        self.assertEqual(result.spend_cap_usd, 5.0)
        body = self.body(result)
        flat = " ".join(body.split())
        self.assertIn("LLM spend has reached or exceeded the daily cap", flat)
        self.assertIn("$12.00 of $5.00 CAP REACHED", flat)

    def test_allowance_only_row_above_the_configured_cap_reports_cap_reached(self) -> None:
        # AUDIT P1-4 reproduction: Go rows have cost=0 and an allowance; the
        # configured cap must not be replaced by the allowance value.
        self.config = kit.load_test_config(
            self.tmp, limits=kit.limits(llm_spend_cap_usd_per_day=5)
        )
        self.conn.execute(
            """
            INSERT INTO analyses (
                trigger_id, context_json, model_analyst, model_verifier, verdict,
                cost_usd, allowance_usd, billing_source, created_at
            ) VALUES (NULL, '{}', 'm', 'm', 'pass', 0.0, 6.0, 'opencode_go', ?)
            """,
            ((self.closed - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),),
        )
        self.conn.commit()
        result = self.run_hb(always=True)
        self.assertEqual(result.spend_today_usd, 6.0)
        self.assertEqual(result.spend_cap_usd, 5.0)
        self.assertEqual(result.counts["budget_over"], 1)
        body = " ".join(self.body(result).split())
        self.assertIn("$6.00 of $5.00 CAP REACHED", body)
        self.assertIn("LLM spend has reached or exceeded the daily cap", body)

    def test_llm_budget_at_cap_is_a_problem(self) -> None:
        self.conn.execute(
            """
            INSERT INTO analyses (
                trigger_id, context_json, model_analyst, model_verifier, verdict,
                cost_usd, allowance_usd, created_at
            ) VALUES (NULL, '{}', 'm', 'm', 'pass', 5.0, 5.0, ?)
            """,
            ((self.closed - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),),
        )
        self.conn.commit()
        result = self.run_hb()
        self.assertEqual(result.counts["budget_over"], 1)
        self.assertIn("reached or exceeded", " ".join(self.body(result).split()))

    def test_v2_cost_columns_report_zero_without_warnings(self) -> None:
        # v2 always has cost_usd/allowance_usd.  The legacy fallback remains in
        # the heartbeat for old files, but a fresh database takes the normal
        # path and must not warn about missing columns.
        result = self.run_hb(always=True)
        self.assertEqual(result.spend_today_usd, 0.0)
        self.assertTrue(result.checks["spend_cost_column"])
        self.assertTrue(result.checks["spend_allowance_column"])
        self.assertFalse(any("cost_usd" in warning for warning in result.warnings))
        self.assertFalse(any("allowance_usd" in warning for warning in result.warnings))
        body = self.body(result)
        self.assertIn("LLM spend today: $0.00 of $5.00", body)

    def test_alert_cap_does_not_suppress_the_heartbeat(self) -> None:
        self.config = kit.load_test_config(self.tmp, limits=kit.limits(emails_per_day=3))
        for index in range(3):
            kit.add_email(
                self.conn,
                kit.at(17, 19, index),
                kind="alert",
                subject=f"[Commodities] sample {index}",
            )
        result = self.run_hb(always=True)
        self.assertEqual(result.status, "dry_run")
        self.assertIsNotNone(result.email_id)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0], 4
        )

    # -- content --------------------------------------------------------

    def test_last_successful_send_is_reported(self) -> None:
        kit.add_email(
            self.conn,
            self.closed - timedelta(hours=1),
            kind="brief",
            subject="[Brief] Morning 18 Nov",
        )
        result = self.run_hb(always=True)
        self.assertIsNotNone(result.last_send_utc)
        body = self.body(result)
        self.assertIn("Last email: brief '[Brief] Morning 18 Nov'", body)
        self.assertIn("(sent)", body)

    def test_per_feed_status_and_age_are_collected(self) -> None:
        self.config = kit.load_test_config(
            self.tmp,
            feeds=[
                {
                    "name": "alive_wire",
                    "url": "https://example.com/alive.xml",
                    "role": "wire",
                    "enabled": True,
                    "reason": "",
                }
            ],
        )
        mapping = sync_feeds(self.conn, self.config.feeds, now=self.closed)
        update_feed_health(
            self.conn,
            mapping["alive_wire"],
            status="alive",
            checked_utc=self.closed,
            http_status=200,
            newest_item_utc=self.closed - timedelta(hours=2),
        )
        result = self.run_hb(always=True)
        feed = result.checks["feeds"][0]
        self.assertEqual(feed["name"], "alive_wire")
        self.assertEqual(feed["last_status"], "alive")
        self.assertAlmostEqual(feed["age_hours"], 2.0, places=1)
        body = self.body(result)
        self.assertIn("Feeds: 1 enabled, 1 alive, 0 stale.", body)
        self.assertIn("Oldest alive feed: alive_wire (2.0h", body)

    def test_body_contains_no_secrets(self) -> None:
        kit.add_email(
            self.conn,
            self.closed - timedelta(hours=2),
            kind="alert",
            subject="[Commodities] leak check",
            status="failed",
            error="SMTP login failed password=hunter2 token=abc123 api_key=SECRETVALUE",
        )
        kit.add_run(
            self.conn,
            "cycle",
            self.closed - timedelta(hours=3),
            ok=False,
            failure="api_key=SECRETVALUE boom",
        )
        result = self.run_hb(always=True)
        body = self.body(result)
        self.assertNotIn("hunter2", body)
        self.assertNotIn("abc123", body)
        self.assertNotIn("SECRETVALUE", body)
        self.assertIn("***", body)
        self.assertIn("SEND FAILURES", body)
        self.assertIn("NOTES", body)

    def test_invalid_always_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            run_heartbeat(self.config, self.conn, now=self.closed, always="yes")  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
