"""End-to-end offline cycle tests for the integrated pipeline.

No sockets: prices come from a fake provider, news from a fake fetcher, the
poller set is empty, the LLM is the deterministic stub and the mailer writes
``.eml`` files under a temporary outbox.  Every assertion is against the
SQLite audit trail.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

import _support as support

from commodities.config import AppConfig, FeedConfig, load_config
from commodities.db import (
    init_db,
    insert_analysis,
    insert_email,
    insert_event,
    insert_item,
    insert_observation,
    insert_trigger,
    sync_feeds,
    update_trigger_status,
)
from commodities.jobs.cycle import (
    SPEND_CAP_SUBJECT,
    CycleContext,
    hook_event_triggers,
    hook_fed_watch,
    run_cycle,
)
from commodities.jobs.brief import collect_events
from commodities.mail import CAP_NOTICE_SUBJECT
from commodities.mail.templates import FOOTER
from commodities.models import EmailMessage, Event, FeedItem, Observation, Trigger
from commodities.news.http import HttpResponse
from commodities.timeutil import parse_utc, to_utc_iso
from test_llm_support import QueueClient, draft_json, verifier_json

NOW = parse_utc("2026-11-17T10:30:00+05:30")
WINDOW_START = parse_utc("2026-11-17T10:00:00+05:30")
WINDOW_END = parse_utc("2026-11-17T10:30:00+05:30")

RSS_FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Integration wire</title>
<link>https://fake.local/</link><description>synthetic</description>
<item>
  <title>Gold gains as the dollar softens</title>
  <link>https://fake.local/gold-dollar</link>
  <guid isPermaLink="false">integration-gold-1</guid>
  <pubDate>Tue, 17 Nov 2026 04:20:00 +0000</pubDate>
  <description>Synthetic wire copy: gold rose as the dollar index eased.</description>
  <category>synthetic</category>
</item>
</channel></rss>
"""


class FakePriceProvider:
    name = "fake"

    def __init__(self, bars=None) -> None:
        self._bars = list(bars or [])

    def bars(self, instrument, start_utc=None, end_utc=None, interval_minutes=5):
        return [
            bar
            for bar in self._bars
            if bar.instrument == instrument
            and (start_utc is None or bar.ts_utc >= start_utc)
            and (end_utc is None or bar.ts_utc <= end_utc)
        ]

    def latest_ticks(self, instruments):
        return []


class BombLLM:
    name = "bomb"
    model = "bomb"

    def __init__(self) -> None:
        self.calls = 0

    def complete_json(self, request):
        self.calls += 1
        raise AssertionError("the LLM must not be called on this path")


def fake_fetcher(url: str, *, timeout: float = 10.0, headers=None) -> HttpResponse:
    if url.endswith("/robots.txt"):
        return HttpResponse(
            url=url,
            status=200,
            headers={"content-type": "text/plain"},
            body=b"User-agent: *\nAllow: /\n",
        )
    return HttpResponse(
        url=url,
        status=200,
        headers={"content-type": "application/rss+xml"},
        body=RSS_FEED,
        final_url=url,
    )


class CycleIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "var" / "test.db"
        self.outbox = self.tmp / "outbox"
        self.conn = init_db(self.db_path)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    # -- helpers --------------------------------------------------------

    def _config(
        self,
        *,
        feeds: bool = False,
        emails_per_day: int = 12,
        llm_cap: float = 5.0,
        llm_provider: str = "stub",
        extra_feeds: list[dict[str, object]] | None = None,
        cooldown_minutes: int = 60,
        verifier_enabled: bool = True,
    ) -> AppConfig:
        data = support.config_dict()
        data["instruments"] = {
            name: {
                "display_name": name.title(),
                "kite_symbol": f"{name.upper()}_FRONT",
                "kite_underlying": "CRUDEOIL" if name == "crude" else name.upper(),
                "floor_pct": floor,
                "cooldown_minutes": cooldown_minutes,
                "enabled": True,
                "aliases": [],
                "session": {"start": "09:00", "end": "23:30", "timezone": "Asia/Kolkata"},
            }
            for name, floor in (
                ("gold", 0.6),
                ("silver", 1.2),
                ("copper", 1.0),
                ("crude", 1.5),
            )
        }
        if feeds:
            data["feeds"] = [
                {
                    "name": "integration_wire",
                    "url": "https://fake.local/feed.xml",
                    "role": "wire",
                    "enabled": True,
                    "reason": "",
                }
            ]
        else:
            data["feeds"][0]["enabled"] = False
        if extra_feeds:
            data["feeds"] = list(extra_feeds)
        data["limits"]["emails_per_day"] = emails_per_day
        data["limits"]["llm_spend_cap_usd_per_day"] = llm_cap
        data["llm"]["provider"] = llm_provider
        data["llm"]["api_key_env"] = "OPENCODE_API_KEY"
        data["llm"]["verifier_enabled"] = verifier_enabled
        data["mail"]["provider"] = "null"
        data["prices"] = {
            "provider": "csv",
            "fixtures_dir": str(support.ROOT / "fixtures" / "prices"),
            "initial_lookback_days": 30,
            "overlap_minutes": 60,
        }
        data["paths"] = {
            "db": str(self.db_path),
            "log_dir": str(self.tmp / "log"),
            "outbox_dir": str(self.outbox),
            "fixtures_dir": str(support.ROOT / "fixtures"),
        }
        path = support.write_config(self.tmp, data)
        with mock.patch.dict(os.environ, {"COMMODITIES_DB": ""}):
            config = load_config(path, load_env=False)
        sync_feeds(self.conn, config.feeds, now=NOW)
        return config

    def _seed_other_ticks(self) -> None:
        for instrument in ("silver", "copper", "crude"):
            for ts, price in ((WINDOW_START, 100.0), (WINDOW_END, 100.0)):
                self.conn.execute(
                    """
                    INSERT INTO price_ticks (instrument, ts_utc, price, source, first_seen_utc, created_at)
                    VALUES (?, ?, ?, 'test', ?, ?)
                    """,
                    (instrument, to_utc_iso(ts), price, to_utc_iso(NOW), to_utc_iso(NOW)),
                )
        self.conn.commit()

    def _seed_pending_trigger(self, *, kind: str = "price") -> int:
        return insert_trigger(
            self.conn,
            Trigger(
                instrument="gold",
                kind=kind,
                window_start_utc=WINDOW_START,
                window_end_utc=WINDOW_END,
                return_pct=1.0,
                threshold_used=0.6,
                status="pending",
            ),
            now=NOW,
        )

    def _run(self, config: AppConfig, *, llm_clients=None) -> object:
        return run_cycle(
            config,
            self.conn,
            dry_run=False,
            now=NOW,
            price_provider=FakePriceProvider(),
            news_fetcher=fake_fetcher,
            news_cache_dir=self.tmp / "cache",
            llm_clients=llm_clients,
        )

    def _run_event_at(self, config: AppConfig, now, *, llm_clients=None) -> object:
        return run_cycle(
            config,
            self.conn,
            dry_run=False,
            now=now,
            price_provider=FakePriceProvider(),
            news_fetcher=fake_fetcher,
            news_cache_dir=self.tmp / "cache",
            llm_clients=llm_clients,
            event_only=True,
        )

    def _count(self, table: str) -> int:
        return int(self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    def _trigger_status(self, trigger_id: int) -> str:
        return str(
            self.conn.execute(
                "SELECT status FROM triggers WHERE id = ?", (trigger_id,)
            ).fetchone()[0]
        )

    def _seed_gold_trend(self, end) -> None:
        for index in range(13):
            ts = end - timedelta(minutes=5 * (12 - index))
            self.conn.execute(
                """
                INSERT INTO price_ticks (instrument, ts_utc, price, source, first_seen_utc, created_at)
                VALUES ('gold', ?, ?, 'test', ?, ?)
                """,
                (to_utc_iso(ts), 100.0 + index * 0.07, to_utc_iso(end), to_utc_iso(end)),
            )
        self.conn.commit()

    def _seed_flat_ticks(self, instrument: str, end, price: float = 100.0) -> None:
        for index in range(13):
            ts = end - timedelta(minutes=5 * (12 - index))
            self.conn.execute(
                """
                INSERT INTO price_ticks (instrument, ts_utc, price, source, first_seen_utc, created_at)
                VALUES (?, ?, ?, 'test', ?, ?)
                """,
                (instrument, to_utc_iso(ts), price, to_utc_iso(end), to_utc_iso(end)),
            )
        self.conn.commit()

    def _add_tick(self, instrument: str, ts, price: float) -> None:
        self.conn.execute(
            """
            INSERT INTO price_ticks (instrument, ts_utc, price, source, first_seen_utc, created_at)
            VALUES (?, ?, ?, 'test', ?, ?)
            """,
            (instrument, to_utc_iso(ts), price, to_utc_iso(ts), to_utc_iso(ts)),
        )
        self.conn.commit()

    # -- the tests ------------------------------------------------------

    def test_full_cycle_writes_one_analysis_and_one_cited_alert(self) -> None:
        config = self._config(feeds=True)
        self._seed_other_ticks()
        trigger_id = self._seed_pending_trigger()

        report = self._run(config)
        self.assertTrue(report.ok, report.to_dict())

        self.assertEqual(self._count("analyses"), 1)
        self.assertEqual(self._count("emails"), 1)
        self.assertEqual(self._trigger_status(trigger_id), "analyzed")

        analysis = self.conn.execute("SELECT * FROM analyses").fetchone()
        self.assertIsNotNone(analysis["session_id"])
        self.assertTrue(str(analysis["session_id"]).startswith("ses_"))
        self.assertEqual(analysis["fallback"], 0)
        self.assertAlmostEqual(float(analysis["cost_usd"]), 0.0)
        verifier = json.loads(analysis["verifier_json"])
        self.assertEqual(verifier["verdict"], "pass")
        self.assertTrue(verifier["bullets"])
        self.assertIn("H1", " ".join(verifier["bullets"]))
        audit = json.loads(analysis["requests_json"])
        self.assertEqual(audit["version"], 1)
        self.assertEqual([item["role"] for item in audit["attempts"]], ["analyst", "verifier"])
        self.assertIn("CONTEXT PACK", audit["attempts"][0]["user"])
        self.assertTrue(audit["attempts"][0]["system"])
        self.assertEqual(len(audit["attempts"][0]["response_sha256"]), 64)

        traces = list(
            self.conn.execute(
                "SELECT agent_role, attempt, cycle_run_id, trigger_id, ok FROM agent_traces ORDER BY id"
            )
        )
        self.assertEqual(
            [row["agent_role"] for row in traces],
            ["memory_updater", "analyst", "verifier"],
        )
        memory_trace, *analysis_traces = traces
        self.assertIsNone(memory_trace["trigger_id"])
        self.assertEqual(memory_trace["cycle_run_id"], report.run_log_id)
        self.assertEqual(memory_trace["ok"], 1)
        self.assertTrue(all(row["cycle_run_id"] == report.run_log_id for row in analysis_traces))
        self.assertTrue(all(row["trigger_id"] == trigger_id for row in analysis_traces))
        self.assertTrue(all(row["ok"] == 1 for row in analysis_traces))
        self.assertTrue((self.tmp / "log" / "agent_traces.jsonl").is_file())

        email = self.conn.execute("SELECT * FROM emails").fetchone()
        self.assertEqual(email["kind"], "alert")
        self.assertEqual(email["status"], "dry_run")
        self.assertGreaterEqual(email["analysis_id"], 1)
        body = str(email["body"])
        self.assertIn("MOVE", body)
        self.assertIn("LIKELY DRIVER", body)
        self.assertIn(FOOTER, body)
        self.assertIn("H1", body)
        self.assertTrue(list(self.outbox.glob("*.eml")))

    def test_verifier_disabled_cycle_sends_alert_and_traces_the_skip(self) -> None:
        config = self._config(feeds=True, verifier_enabled=False)
        self._seed_other_ticks()
        trigger_id = self._seed_pending_trigger()
        analyst = QueueClient([draft_json()], model=config.models.analyst)
        verifier = BombLLM()

        report = self._run(config, llm_clients=(analyst, verifier))
        self.assertTrue(report.ok, report.to_dict())
        self.assertEqual(verifier.calls, 0)
        self.assertEqual(self._trigger_status(trigger_id), "analyzed")
        email = self.conn.execute("SELECT subject FROM emails WHERE kind='alert'").fetchone()
        self.assertIsNotNone(email)
        self.assertIn("driver:", email["subject"])
        traces = list(
            self.conn.execute(
                "SELECT agent_role, verdict_or_ops, input_tokens, cost_usd "
                "FROM agent_traces ORDER BY id"
            )
        )
        self.assertEqual(
            [row["agent_role"] for row in traces],
            ["memory_updater", "analyst", "verifier"],
        )
        analyst_row, verifier_row = traces[1], traces[2]
        self.assertEqual(analyst_row["verdict_or_ops"], "draft")
        self.assertEqual(verifier_row["verdict_or_ops"], "skipped_disabled")
        self.assertEqual(verifier_row["input_tokens"], 0)
        self.assertAlmostEqual(float(verifier_row["cost_usd"]), 0.0)

    def test_quiet_cycle_makes_no_llm_call_and_no_email(self) -> None:
        config = self._config(feeds=False)
        bomb = BombLLM()
        report = self._run(config, llm_clients=(bomb, bomb))
        self.assertTrue(report.ok, report.to_dict())
        self.assertEqual(bomb.calls, 0)
        self.assertEqual(self._count("analyses"), 0)
        self.assertEqual(self._count("emails"), 0)
        self.assertTrue(self.conn.execute("SELECT COUNT(*) FROM run_log").fetchone()[0] == 1)
        self.assertTrue(all(step.status in ("ok", "skipped") for step in report.steps))

    def test_cooldown_suppresses_a_second_gold_alert(self) -> None:
        config = self._config(feeds=False)
        self._seed_other_ticks()
        old_trigger = self._seed_pending_trigger()
        update_trigger_status(self.conn, old_trigger, "analyzed")
        old_analysis = insert_analysis(
            self.conn,
            trigger_id=old_trigger,
            context_json={"trigger": {"instrument": "gold"}},
            model_analyst="stub-analyst",
            model_verifier="stub-verifier",
            verdict="pass",
            now=NOW,
        )
        insert_email(
            self.conn,
            EmailMessage(
                kind="alert",
                subject="[Commodities] Gold +1.0% in 30 min | driver: earlier",
                body="MOVE\n- earlier\n",
                recipients=("reader@example.com",),
                sender="sender@example.com",
                analysis_id=old_analysis,
                status="dry_run",
                sent_utc=NOW,
            ),
            now=NOW,
        )
        new_trigger = self._seed_pending_trigger()

        bomb = BombLLM()
        report = self._run(config, llm_clients=(bomb, bomb))
        self.assertTrue(report.ok, report.to_dict())
        self.assertEqual(bomb.calls, 0)  # eligibility is checked before the LLM
        self.assertEqual(self._count("emails"), 1)  # no second alert
        self.assertEqual(self._count("analyses"), 1)
        self.assertEqual(self._trigger_status(new_trigger), "suppressed")

    def test_daily_cap_sends_one_notice_and_holds_the_alert(self) -> None:
        config = self._config(feeds=False, emails_per_day=1)
        self._seed_other_ticks()
        insert_email(
            self.conn,
            EmailMessage(
                kind="alert",
                subject="[Commodities] earlier",
                body="earlier\n",
                recipients=("reader@example.com",),
                sender="sender@example.com",
                status="dry_run",
                sent_utc=NOW,
            ),
            now=NOW,
        )
        trigger_id = self._seed_pending_trigger()

        bomb = BombLLM()
        report = self._run(config, llm_clients=(bomb, bomb))
        self.assertTrue(report.ok, report.to_dict())
        self.assertEqual(bomb.calls, 0)  # no LLM call for a suppressed alert
        self.assertEqual(self._count("emails"), 2)
        self.assertEqual(self._count("analyses"), 0)
        rows = self.conn.execute("SELECT subject FROM emails ORDER BY id").fetchall()
        subjects = [str(row["subject"]) for row in rows]
        self.assertIn(CAP_NOTICE_SUBJECT, subjects)
        self.assertEqual(self._trigger_status(trigger_id), "suppressed")

    def test_briefs_and_health_do_not_consume_the_alert_cap(self) -> None:
        config = self._config(feeds=False, emails_per_day=1)
        self._seed_other_ticks()
        for kind in ("brief", "health"):
            insert_email(
                self.conn,
                EmailMessage(
                    kind=kind,  # type: ignore[arg-type]
                    subject=f"[{kind.title()}] earlier",
                    body="earlier\n",
                    recipients=("reader@example.com",),
                    sender="sender@example.com",
                    status="dry_run",
                    sent_utc=NOW,
                ),
                now=NOW,
            )
        trigger_id = self._seed_pending_trigger()

        report = self._run(config)
        self.assertTrue(report.ok, report.to_dict())
        self.assertEqual(self._count("analyses"), 1)
        self.assertEqual(self._trigger_status(trigger_id), "analyzed")
        self.assertEqual(self._count("emails"), 3)

    def test_event_hook_creates_fomc_and_eia_events(self) -> None:
        config = self._config(feeds=False)
        feed_ids = sync_feeds(
            self.conn,
            [
                FeedConfig(
                    name="fed_monetary",
                    url="https://fake.local/fed.xml",
                    role="official",
                    enabled=False,
                )
            ],
            now=NOW,
        )
        insert_item(
            self.conn,
            feed_ids["fed_monetary"],
            FeedItem(
                feed_name="fed_monetary",
                guid="fomc-1",
                link="https://fake.local/fomc-1",
                title="Federal Reserve issues FOMC statement",
                description="Synthetic official statement.",
                pub_utc=NOW - timedelta(minutes=16),
                first_seen_utc=NOW - timedelta(minutes=15),
            ),
            now=NOW,
        )
        insert_observation(
            self.conn,
            Observation(
                series="weekly_us_crude_stocks",
                as_of_utc=NOW - timedelta(days=5),
                published_utc=NOW - timedelta(minutes=10),
                value=420000.0,
                unit="MBBL",
                source="eia",
            ),
            now=NOW,
        )
        ctx = CycleContext(
            config=config, conn=self.conn, now=NOW, dry_run=False, logger=logging.getLogger("test")
        )
        result = hook_event_triggers(ctx)
        self.assertEqual(result.status, "ok", result.to_dict())
        names = {
            str(row["name"])
            for row in self.conn.execute("SELECT name FROM events")
        }
        self.assertIn("FOMC statement", names)
        self.assertIn("EIA weekly petroleum status", names)

    def test_event_trigger_fires_only_above_half_threshold(self) -> None:
        config = self._config(feeds=False)
        insert_event(
            self.conn,
            Event(
                name="FOMC statement",
                scheduled_utc=NOW - timedelta(minutes=5),
                kind="fomc",
                instruments=("gold",),
            ),
            now=NOW,
        )
        for ts, price in ((WINDOW_START, 100.0), (WINDOW_END, 101.0)):
            self.conn.execute(
                """
                INSERT INTO price_ticks (instrument, ts_utc, price, source, first_seen_utc, created_at)
                VALUES ('gold', ?, ?, 'test', ?, ?)
                """,
                (to_utc_iso(ts), price, to_utc_iso(NOW), to_utc_iso(NOW)),
            )
        self.conn.commit()
        ctx = CycleContext(
            config=config, conn=self.conn, now=NOW, dry_run=False, logger=logging.getLogger("test")
        )
        result = hook_event_triggers(ctx)
        self.assertEqual(result.status, "ok", result.to_dict())
        rows = self.conn.execute(
            "SELECT kind, return_pct, threshold_used FROM triggers WHERE instrument = 'gold'"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "event")
        self.assertAlmostEqual(float(rows[0]["return_pct"]), 1.0, places=4)
        self.assertLess(float(rows[0]["threshold_used"]), 1.0)

    def test_event_trigger_below_half_threshold_creates_none(self) -> None:
        config = self._config(feeds=False)
        insert_event(
            self.conn,
            Event(
                name="FOMC statement",
                scheduled_utc=NOW - timedelta(minutes=5),
                kind="fomc",
                instruments=("gold",),
            ),
            now=NOW,
        )
        for ts in (WINDOW_START, WINDOW_END):
            self.conn.execute(
                """
                INSERT INTO price_ticks (instrument, ts_utc, price, source, first_seen_utc, created_at)
                VALUES ('gold', ?, 100.0, 'test', ?, ?)
                """,
                (to_utc_iso(ts), to_utc_iso(NOW), to_utc_iso(NOW)),
            )
        self.conn.commit()
        ctx = CycleContext(
            config=config, conn=self.conn, now=NOW, dry_run=False, logger=logging.getLogger("test")
        )
        result = hook_event_triggers(ctx)
        self.assertEqual(result.status, "ok", result.to_dict())
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM triggers").fetchone()[0], 0
        )
        self.assertGreaterEqual(result.counts["below_threshold"], 1)
        # In-window below half-threshold is not terminal: the event stays
        # scheduled and is re-assessed on the next event tick.
        status = self.conn.execute(
            "SELECT status FROM events WHERE name='FOMC statement'"
        ).fetchone()[0]
        self.assertEqual(status, "scheduled")
        self.assertEqual(result.counts["events_below_threshold"], 0)

        # The 20-minute window closes after NOW+15m for an event at NOW-5m.
        close_ctx = CycleContext(
            config=config,
            conn=self.conn,
            now=NOW + timedelta(minutes=16),
            dry_run=False,
            logger=logging.getLogger("test"),
        )
        closed = hook_event_triggers(close_ctx)
        self.assertEqual(closed.status, "ok", closed.to_dict())
        self.assertEqual(closed.counts["event_triggers"], 0)
        self.assertEqual(closed.counts["events_below_threshold"], 1)
        status = self.conn.execute(
            "SELECT status FROM events WHERE name='FOMC statement'"
        ).fetchone()[0]
        self.assertEqual(status, "below_threshold")

    def test_rerunning_the_same_clock_does_not_duplicate_rows(self) -> None:
        config = self._config(feeds=True)
        self._seed_other_ticks()
        self._seed_pending_trigger()
        first = self._run(config)
        self.assertTrue(first.ok, first.to_dict())
        self.assertEqual(self._count("analyses"), 1)
        self.assertEqual(self._count("emails"), 1)
        second = self._run(config)
        self.assertTrue(second.ok, second.to_dict())
        self.assertEqual(self._count("analyses"), 1)
        self.assertEqual(self._count("emails"), 1)

    def test_daily_llm_cap_blocks_the_call_and_marks_the_trigger(self) -> None:
        config = self._config(feeds=False, llm_cap=0.01)
        self._seed_other_ticks()
        insert_analysis(
            self.conn,
            context_json={"trigger": {"instrument": "gold"}},
            model_analyst="stub-analyst",
            model_verifier="stub-verifier",
            verdict="pass",
            allowance_usd=0.02,
            billing_source="opencode_go",
            now=NOW,
        )
        trigger_id = self._seed_pending_trigger()
        bomb = BombLLM()

        report = self._run(config, llm_clients=(bomb, bomb))
        self.assertTrue(report.ok, report.to_dict())
        self.assertEqual(bomb.calls, 0)
        self.assertEqual(self._count("analyses"), 1)
        self.assertEqual(self._count("emails"), 1)
        health = self.conn.execute(
            "SELECT subject, kind FROM emails ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(health["kind"], "health")
        self.assertEqual(health["subject"], SPEND_CAP_SUBJECT)
        self.assertEqual(self._trigger_status(trigger_id), "blocked_budget")

        row = self.conn.execute(
            "SELECT detail FROM run_log WHERE component = 'cycle' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        detail = json.loads(row["detail"])
        self.assertTrue(detail["health_problems"])
        self.assertEqual(len(detail["health_problems"]), 1)
        self.assertIn("spend cap", detail["health_problems"][0])
        self.assertIn("notice sent", detail["health_problems"][0])

        # A second cycle on the same IST day must not duplicate the notice,
        # and still must not call the LLM.
        self._seed_pending_trigger()
        second = self._run(config, llm_clients=(bomb, bomb))
        self.assertTrue(second.ok, second.to_dict())
        self.assertEqual(bomb.calls, 0)
        self.assertEqual(self._count("emails"), 1)

    def test_missing_llm_key_is_an_outage_not_a_no_driver_alert(self) -> None:
        config = self._config(feeds=False, llm_provider="opencode_go")
        self._seed_other_ticks()
        trigger_id = self._seed_pending_trigger()

        with mock.patch.dict(os.environ, {"OPENCODE_API_KEY": ""}):
            report = run_cycle(
                config,
                self.conn,
                dry_run=False,
                now=NOW,
                price_provider=FakePriceProvider(),
            )
        self.assertFalse(report.ok)
        self.assertEqual(self._count("emails"), 0)
        self.assertEqual(self._trigger_status(trigger_id), "failed")
        detail = json.loads(
            self.conn.execute(
                "SELECT detail FROM run_log WHERE component='cycle' ORDER BY id DESC LIMIT 1"
            ).fetchone()["detail"]
        )
        self.assertTrue(
            any("OPENCODE_API_KEY" in problem or "provider_error" in problem
                for problem in detail["health_problems"]),
            detail["health_problems"],
        )

    def test_real_verifier_rejection_still_sends_a_plain_unclear_alert(self) -> None:
        config = self._config(feeds=True)
        self._seed_other_ticks()
        self._seed_pending_trigger()
        issue = {
            "claim": "The headline caused the move.",
            "problem": "Published after the move started.",
        }
        analyst = QueueClient(
            [draft_json(), draft_json()], model=config.models.analyst
        )
        verifier = QueueClient(
            [
                verifier_json(verdict="fail", bullets=(), issues=[issue]),
                verifier_json(verdict="fail", bullets=(), issues=[issue]),
            ],
            model=config.models.verifier,
        )
        report = self._run(config, llm_clients=(analyst, verifier))
        self.assertTrue(report.ok, report.to_dict())
        email = self.conn.execute(
            "SELECT subject, body FROM emails WHERE kind='alert'"
        ).fetchone()
        self.assertIsNotNone(email)
        self.assertIn("driver: unclear", email["subject"])
        self.assertIn("No supported driver was found", email["body"])
        self.assertNotIn("LIKELY DRIVER", email["body"])
        self.assertNotIn("The headline caused the move", email["body"])

    def test_event_only_cycle_is_quiet_without_a_due_event(self) -> None:
        config = self._config(feeds=False)
        bomb = BombLLM()
        report = run_cycle(
            config,
            self.conn,
            dry_run=False,
            now=NOW,
            price_provider=FakePriceProvider(),
            llm_clients=(bomb, bomb),
            event_only=True,
        )
        self.assertTrue(report.ok, report.to_dict())
        self.assertEqual(bomb.calls, 0)
        self.assertEqual(self._count("emails"), 0)
        names = [step.name for step in report.steps]
        self.assertIn("fed_watch", names)
        self.assertNotIn("news_collector", names)
        self.assertNotIn("data_pollers", names)

    def test_event_only_cycle_processes_one_due_event_exactly_once(self) -> None:
        # AUDIT N-1 exact repro: 60 minutes of 5-minute ticks ending at NOW,
        # FOMC at NOW-6m, then one tick and one cycle at NOW+5m and NOW+10m.
        config = self._config(feeds=False, cooldown_minutes=0)
        self._seed_gold_trend(NOW)
        insert_event(
            self.conn,
            Event(
                name="FOMC statement",
                scheduled_utc=NOW - timedelta(minutes=6),
                kind="fomc",
                instruments=("gold",),
            ),
            now=NOW,
        )

        first = self._run_event_at(config, NOW)
        self.assertTrue(first.ok, first.to_dict())
        self.assertEqual(self._count("triggers"), 1)
        self.assertEqual(self._count("analyses"), 1)
        self.assertEqual(self._count("emails"), 1)
        status = self.conn.execute("SELECT status FROM events").fetchone()[0]
        self.assertEqual(status, "triggered")

        self._add_tick("gold", NOW + timedelta(minutes=5), 100.0 + 13 * 0.07)
        second = self._run_event_at(config, NOW + timedelta(minutes=5))
        self.assertTrue(second.ok, second.to_dict())
        self.assertEqual(self._count("triggers"), 1)
        self.assertEqual(self._count("analyses"), 1)
        self.assertEqual(self._count("emails"), 1)

        self._add_tick("gold", NOW + timedelta(minutes=10), 100.0 + 14 * 0.07)
        third = self._run_event_at(config, NOW + timedelta(minutes=10))
        self.assertTrue(third.ok, third.to_dict())
        self.assertEqual(self._count("triggers"), 1)
        self.assertEqual(self._count("analyses"), 1)
        self.assertEqual(self._count("emails"), 1)

    def test_two_due_events_each_get_their_own_analysis(self) -> None:
        config = self._config(feeds=False, cooldown_minutes=0)
        self._seed_gold_trend(NOW)
        for name, kind, offset in (
            ("FOMC statement", "fomc", 6),
            ("Consumer Price Index", "fred_release", 7),
        ):
            insert_event(
                self.conn,
                Event(
                    name=name,
                    scheduled_utc=NOW - timedelta(minutes=offset),
                    kind=kind,
                    instruments=("gold",),
                ),
                now=NOW,
            )

        report = self._run_event_at(config, NOW)
        self.assertTrue(report.ok, report.to_dict())
        self.assertEqual(self._count("triggers"), 2)
        self.assertEqual(self._count("analyses"), 2)
        self.assertEqual(self._count("emails"), 2)
        statuses = {
            str(row["name"]): str(row["status"])
            for row in self.conn.execute("SELECT name, status FROM events")
        }
        self.assertEqual(statuses["FOMC statement"], "triggered")
        self.assertEqual(statuses["Consumer Price Index"], "triggered")

    def test_event_window_reassesses_an_eia_move_at_plus_five_minutes(self) -> None:
        # AUDIT N-5 exact repro.  run1 creates the EIA event at NOW from the
        # fresh observation and assesses a flat 30-minute move (< 0.75% half
        # threshold) but must not mark it below_threshold.  A +0.93% move at
        # NOW+5m is above the event half-threshold and below the 1.5% price
        # floor, so only the event path may fire.
        config = self._config(feeds=False, cooldown_minutes=0)
        self._seed_flat_ticks("crude", NOW)
        insert_observation(
            self.conn,
            Observation(
                series="weekly_us_crude_stocks",
                as_of_utc=NOW - timedelta(days=5),
                published_utc=NOW,
                value=420000.0,
                unit="MBBL",
                source="eia",
            ),
            now=NOW,
        )
        bomb = BombLLM()
        first = self._run_event_at(config, NOW, llm_clients=(bomb, bomb))
        self.assertTrue(first.ok, first.to_dict())
        hook = next(step for step in first.steps if step.name == "event_triggers")
        self.assertEqual(hook.counts["events_below_threshold"], 0)
        self.assertEqual(self._count("triggers"), 0)
        self.assertEqual(self._count("analyses"), 0)
        self.assertEqual(self._count("emails"), 0)
        self.assertEqual(bomb.calls, 0)
        status = self.conn.execute("SELECT status FROM events").fetchone()[0]
        self.assertEqual(status, "scheduled")

        # 100 -> 100.93 over the 30 minutes ending NOW+5m.
        self._add_tick("crude", NOW + timedelta(minutes=5), 100.93)
        second = self._run_event_at(config, NOW + timedelta(minutes=5))
        self.assertTrue(second.ok, second.to_dict())
        self.assertEqual(self._count("triggers"), 1)
        self.assertEqual(self._count("analyses"), 1)
        self.assertEqual(self._count("emails"), 1)
        row = self.conn.execute(
            "SELECT instrument, kind, event_id FROM triggers"
        ).fetchone()
        self.assertEqual(row["instrument"], "crude")
        self.assertEqual(row["kind"], "event")
        self.assertIsNotNone(row["event_id"])
        status = self.conn.execute("SELECT status FROM events").fetchone()[0]
        self.assertEqual(status, "triggered")

        # Five consecutive event ticks (the first plus four more) must not
        # duplicate the trigger, analysis or email.
        for minutes in (10, 15, 19):
            self._add_tick("crude", NOW + timedelta(minutes=minutes), 100.93)
            report = self._run_event_at(config, NOW + timedelta(minutes=minutes))
            self.assertTrue(report.ok, report.to_dict())
        self.assertEqual(self._count("triggers"), 1)
        self.assertEqual(self._count("analyses"), 1)
        self.assertEqual(self._count("emails"), 1)

    def test_second_fomc_instrument_crosses_later_and_gets_its_own_analysis(self) -> None:
        config = self._config(feeds=False, cooldown_minutes=0)
        self._seed_gold_trend(NOW)
        self._seed_flat_ticks("silver", NOW)
        insert_event(
            self.conn,
            Event(
                name="FOMC statement",
                scheduled_utc=NOW,
                kind="fomc",
                instruments=("gold", "silver"),
            ),
            now=NOW,
        )

        first = self._run_event_at(config, NOW)
        self.assertTrue(first.ok, first.to_dict())
        self.assertEqual(self._count("triggers"), 1)
        self.assertEqual(self._count("analyses"), 1)
        self.assertEqual(self._count("emails"), 1)
        # Gold has a trigger but silver does not: the event is not finished
        # and must stay scheduled for the second instrument.
        status = self.conn.execute("SELECT status FROM events").fetchone()[0]
        self.assertEqual(status, "scheduled")

        # Silver floor is 1.2, so 0.7% is above half (0.6%) but below the
        # price monitor's full threshold.  Only the event path may fire.
        self._add_tick("silver", NOW + timedelta(minutes=10), 100.7)
        second = self._run_event_at(config, NOW + timedelta(minutes=10))
        self.assertTrue(second.ok, second.to_dict())
        self.assertEqual(self._count("triggers"), 2)
        self.assertEqual(self._count("analyses"), 2)
        self.assertEqual(self._count("emails"), 2)
        instruments = {
            str(row["instrument"])
            for row in self.conn.execute("SELECT instrument FROM triggers")
        }
        self.assertEqual(instruments, {"gold", "silver"})
        status = self.conn.execute("SELECT status FROM events").fetchone()[0]
        self.assertEqual(status, "triggered")

        self._add_tick("silver", NOW + timedelta(minutes=15), 100.7)
        third = self._run_event_at(config, NOW + timedelta(minutes=15))
        self.assertTrue(third.ok, third.to_dict())
        self.assertEqual(self._count("triggers"), 2)
        self.assertEqual(self._count("analyses"), 2)
        self.assertEqual(self._count("emails"), 2)

    def test_event_window_close_without_a_crossing_writes_the_brief_note(self) -> None:
        config = self._config(feeds=False, cooldown_minutes=0)
        self._seed_flat_ticks("gold", NOW)
        insert_event(
            self.conn,
            Event(
                name="FOMC statement",
                scheduled_utc=NOW,
                kind="fomc",
                instruments=("gold",),
            ),
            now=NOW,
        )
        bomb = BombLLM()
        in_window = self._run_event_at(config, NOW + timedelta(minutes=5), llm_clients=(bomb, bomb))
        self.assertTrue(in_window.ok, in_window.to_dict())
        self.assertEqual(
            self.conn.execute("SELECT status FROM events").fetchone()[0], "scheduled"
        )
        self.assertEqual(bomb.calls, 0)

        closed = self._run_event_at(config, NOW + timedelta(minutes=21), llm_clients=(bomb, bomb))
        self.assertTrue(closed.ok, closed.to_dict())
        self.assertEqual(self._count("triggers"), 0)
        self.assertEqual(self._count("analyses"), 0)
        self.assertEqual(self._count("emails"), 0)
        self.assertEqual(bomb.calls, 0)
        self.assertEqual(
            self.conn.execute("SELECT status FROM events").fetchone()[0],
            "below_threshold",
        )
        events = collect_events(
            self.conn, NOW + timedelta(minutes=21), period_start=NOW - timedelta(hours=1)
        )
        notes = " ".join(event.note for event in events)
        self.assertIn("below threshold at window close; no alert", notes)

    def test_event_without_ticks_stays_scheduled_until_window_close(self) -> None:
        config = self._config(feeds=False, cooldown_minutes=0)
        insert_event(
            self.conn,
            Event(
                name="FOMC statement",
                scheduled_utc=NOW,
                kind="fomc",
                instruments=("gold",),
            ),
            now=NOW,
        )
        bomb = BombLLM()
        for minutes in (5, 19):
            report = self._run_event_at(
                config, NOW + timedelta(minutes=minutes), llm_clients=(bomb, bomb)
            )
            self.assertTrue(report.ok, report.to_dict())
            self.assertEqual(
                self.conn.execute("SELECT status FROM events").fetchone()[0],
                "scheduled",
            )
            self.assertEqual(self._count("triggers"), 0)
            self.assertEqual(self._count("analyses"), 0)
            self.assertEqual(self._count("emails"), 0)
        self.assertEqual(bomb.calls, 0)

        report = self._run_event_at(
            config, NOW + timedelta(minutes=21), llm_clients=(bomb, bomb)
        )
        self.assertTrue(report.ok, report.to_dict())
        self.assertEqual(
            self.conn.execute("SELECT status FROM events").fetchone()[0],
            "below_threshold",
        )
        self.assertEqual(bomb.calls, 0)

    def test_verified_pass_with_only_numeric_bullets_is_withheld_not_no_driver(self) -> None:
        config = self._config(feeds=True)
        self._seed_other_ticks()
        self._seed_pending_trigger()
        analyst = QueueClient([draft_json()], model=config.models.analyst)
        verifier = QueueClient(
            [verifier_json(bullets=("Gold rose nine percent [H1].",))],
            model=config.models.verifier,
        )
        report = self._run(config, llm_clients=(analyst, verifier))
        self.assertTrue(report.ok, report.to_dict())
        row = self.conn.execute(
            "SELECT subject, body FROM emails WHERE kind='alert'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertIn("driver: withheld", row["subject"])
        self.assertIn("Verified analysis withheld", row["body"])
        self.assertIn("withheld", row["body"])
        self.assertNotIn("No supported driver", row["body"])
        self.assertNotIn("nine percent", row["body"])
        analysis = self.conn.execute("SELECT verdict FROM analyses").fetchone()
        self.assertEqual(analysis["verdict"], "pass")

    def test_analyst_no_clear_driver_overrides_verifier_bullets(self) -> None:
        config = self._config(feeds=True)
        self._seed_other_ticks()
        trigger_id = self._seed_pending_trigger()
        analyst = QueueClient(
            [draft_json(no_clear_driver=True)],
            model=config.models.analyst,
        )
        verifier = QueueClient(
            [verifier_json(bullets=("A supported but fabricated driver [H1].",))],
            model=config.models.verifier,
        )
        report = self._run(config, llm_clients=(analyst, verifier))
        self.assertTrue(report.ok, report.to_dict())
        self.assertEqual(self._trigger_status(trigger_id), "analyzed")
        row = self.conn.execute(
            "SELECT subject, body FROM emails WHERE kind='alert'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertIn("driver: unclear", row["subject"])
        self.assertIn("No supported driver", row["body"])
        self.assertNotIn("fabricated driver", row["body"])
        self.assertNotIn("LIKELY DRIVER", row["body"])

    def test_direction_contradiction_falls_back_and_never_reaches_the_email(self) -> None:
        config = self._config(feeds=True)
        self._seed_other_ticks()
        self._seed_pending_trigger()
        bad = "Gold fell as the dollar strengthened [H1]"
        analyst = QueueClient(
            [draft_json(claim="Gold fell as the dollar strengthened.")] * 2,
            model=config.models.analyst,
        )
        verifier = QueueClient(
            [verifier_json(bullets=(bad,))] * 2,
            model=config.models.verifier,
        )
        report = self._run(config, llm_clients=(analyst, verifier))
        self.assertTrue(report.ok, report.to_dict())
        row = self.conn.execute(
            "SELECT subject, body FROM emails WHERE kind='alert'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertIn("driver: unclear", row["subject"])
        self.assertIn("No supported driver was found", row["body"])
        self.assertNotIn("Gold fell", row["body"])
        analysis = self.conn.execute("SELECT verdict, fallback FROM analyses").fetchone()
        self.assertEqual(analysis["verdict"], "fail")
        self.assertEqual(analysis["fallback"], 1)

    def test_fed_watch_inserts_a_fomc_event_and_the_move_creates_a_trigger(self) -> None:
        fed_feed = {
            "name": "fed_monetary",
            "url": "https://www.federalreserve.gov/feeds/press_monetary.xml",
            "role": "official",
            "enabled": True,
            "reason": "",
        }
        wire_feed = {
            "name": "integration_wire",
            "url": "https://fake.local/feed.xml",
            "role": "wire",
            "enabled": True,
            "reason": "",
        }
        config = self._config(feeds=False, extra_feeds=[fed_feed, wire_feed])

        fomc_feed = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Federal Reserve</title>
<item>
  <title>Federal Reserve issues FOMC statement</title>
  <link>https://www.federalreserve.gov/newsevents/pressreleases/monetary1.htm</link>
  <guid isPermaLink="false">fed-fomc-1</guid>
  <pubDate>Tue, 17 Nov 2026 04:30:00 +0000</pubDate>
  <description>Official statement.</description>
</item>
</channel></rss>
"""

        def fed_fetcher(url: str, *, timeout: float = 10.0, headers=None) -> HttpResponse:
            if url.endswith("/robots.txt"):
                return HttpResponse(
                    url=url,
                    status=200,
                    headers={"content-type": "text/plain"},
                    body=b"User-agent: *\nAllow: /\n",
                )
            return HttpResponse(
                url=url,
                status=200,
                headers={"content-type": "application/rss+xml"},
                body=fomc_feed,
                final_url=url,
            )

        ctx = CycleContext(
            config=config,
            conn=self.conn,
            now=NOW,
            dry_run=False,
            logger=logging.getLogger("test"),
        )
        ctx.state["news_fetcher"] = fed_fetcher
        ctx.state["news_cache_dir"] = self.tmp / "cache"
        watch = hook_fed_watch(ctx)
        self.assertEqual(watch.status, "ok", watch.to_dict())
        self.assertEqual(watch.counts["fed_events"], 1)

        for ts, price in ((WINDOW_START, 100.0), (WINDOW_END, 101.0)):
            self.conn.execute(
                """
                INSERT INTO price_ticks (instrument, ts_utc, price, source, first_seen_utc, created_at)
                VALUES ('gold', ?, ?, 'test', ?, ?)
                """,
                (to_utc_iso(ts), price, to_utc_iso(NOW), to_utc_iso(NOW)),
            )
        self.conn.commit()
        result = hook_event_triggers(ctx)
        self.assertEqual(result.status, "ok", result.to_dict())
        self.assertGreaterEqual(result.counts["event_triggers"], 1)
        names = {str(row["name"]) for row in self.conn.execute("SELECT name FROM events")}
        self.assertIn("FOMC statement", names)

    def test_non_fomc_fed_statement_does_not_create_an_event(self) -> None:
        config = self._config(feeds=False)
        feed_ids = sync_feeds(
            self.conn,
            [
                FeedConfig(
                    name="fed_monetary",
                    url="https://www.federalreserve.gov/feeds/press_monetary.xml",
                    role="official",
                    enabled=False,
                )
            ],
            now=NOW,
        )
        insert_item(
            self.conn,
            feed_ids["fed_monetary"],
            FeedItem(
                feed_name="fed_monetary",
                guid="fed-statement-not-fomc",
                link="https://www.federalreserve.gov/newsevents/pressreleases/other.htm",
                title="Statement on longer-run goals and monetary policy strategy",
                description="Not an FOMC statement.",
                pub_utc=NOW - timedelta(minutes=10),
                first_seen_utc=NOW - timedelta(minutes=9),
            ),
            now=NOW,
        )
        ctx = CycleContext(
            config=config,
            conn=self.conn,
            now=NOW,
            dry_run=False,
            logger=logging.getLogger("test"),
        )
        hook_event_triggers(ctx)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0
        )

    def test_usdinr_reaches_the_alert_background(self) -> None:
        config = self._config(feeds=True)
        self._seed_other_ticks()
        self.conn.execute(
            """
            INSERT INTO price_ticks (instrument, ts_utc, price, source, first_seen_utc, created_at)
            VALUES ('usdinr', ?, 84.0, 'kite:USDINR', ?, ?),
                   ('usdinr', ?, 84.504, 'kite:USDINR', ?, ?)
            """,
            (
                to_utc_iso(WINDOW_START),
                to_utc_iso(NOW),
                to_utc_iso(NOW),
                to_utc_iso(WINDOW_END),
                to_utc_iso(NOW),
                to_utc_iso(NOW),
            ),
        )
        self.conn.commit()
        self._seed_pending_trigger()
        report = self._run(config)
        self.assertTrue(report.ok, report.to_dict())
        body = self.conn.execute("SELECT body FROM emails WHERE kind='alert'").fetchone()[0]
        self.assertIn("BACKGROUND DATA", body)
        self.assertIn("USD/INR +0.6%", body)
        self.assertIn("part of the rupee move may be currency", body)

    def test_fred_event_in_an_alert_carries_the_required_notice(self) -> None:
        from commodities.pollers.fred import FRED_NOTICE

        config = self._config(feeds=True)
        self._seed_other_ticks()
        insert_event(
            self.conn,
            Event(
                name="Consumer Price Index",
                scheduled_utc=NOW - timedelta(hours=1),
                kind="fred_release",
                instruments=("gold",),
            ),
            now=NOW,
        )
        self._seed_pending_trigger()
        report = self._run(config)
        self.assertTrue(report.ok, report.to_dict())
        body = self.conn.execute("SELECT body FROM emails WHERE kind='alert'").fetchone()[0]
        self.assertIn(FRED_NOTICE, body)


if __name__ == "__main__":
    unittest.main()
