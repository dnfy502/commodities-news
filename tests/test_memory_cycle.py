"""End-to-end: memory_updater -> context_assembler -> analyst -> verifier -> mailer."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _support as support
from test_integration_cycle import FakePriceProvider, fake_fetcher
from test_llm_support import QueueClient, draft_json, verifier_json

from commodities.config import load_config
from commodities.db import init_db, insert_trigger, sync_feeds
from commodities.jobs.cycle import run_cycle
from commodities.models import Trigger
from commodities.providers.llm import LLMResponse
from commodities.timeutil import parse_utc

NOW = parse_utc("2026-11-17T10:30:00+05:30")
WINDOW_START = parse_utc("2026-11-17T10:00:00+05:30")
WINDOW_END = NOW


class MemoryTransport:
    name = "memory-scripted"
    model = "deepseek-v4.1-flash"

    def __init__(self, summary: str = "Central-bank buying remains a durable bid.") -> None:
        self.summary = summary
        self.requests: list = []

    def complete_json(self, request):
        self.requests.append(request)
        marker = "ITEMS TO PROCESS (JSON):\n"
        items = json.loads(request.user.split(marker, 1)[1].split("\n\nReturn", 1)[0])
        payload = {
            "ops": [
                {
                    "op": "ADD",
                    "scope": "gold",
                    "horizon": "structural",
                    "sentiment": "bullish",
                    "summary": self.summary,
                    "source_item_id": items[0]["id"],
                }
            ]
        }
        return LLMResponse(
            text=json.dumps(payload),
            model=self.model,
            tokens_in=200,
            tokens_out=40,
            raw={"provider": "memory-scripted"},
            cost_usd=0.0,
            allowance_usd=0.0,
            billing_source="balance",
            transport="memory-scripted",
        )


class MemoryCycleIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "var" / "test.db"
        self.outbox = self.tmp / "outbox"
        self.conn = init_db(self.db_path)
        self.config = self._config()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _config(self, *, memory_enabled: bool = True):
        data = support.config_dict()
        data["instruments"] = {
            name: {
                "display_name": name.title(),
                "kite_symbol": f"{name.upper()}_FRONT",
                "kite_underlying": "CRUDEOIL" if name == "crude" else name.upper(),
                "floor_pct": floor,
                "cooldown_minutes": 60,
                "enabled": True,
                "aliases": [],
                "session": {"start": "00:00", "end": "23:59", "timezone": "Asia/Kolkata"},
            }
            for name, floor in (
                ("gold", 0.6),
                ("silver", 1.2),
                ("copper", 1.0),
                ("crude", 1.5),
            )
        }
        data["feeds"] = [
            {
                "name": "integration_wire",
                "url": "https://fake.local/feed.xml",
                "role": "wire",
                "enabled": True,
                "reason": "",
            }
        ]
        data["memory"] = {
            "enabled": memory_enabled,
            "episodic_ttl_days": 14,
            "transient_ttl_days": 3,
            "structural_stale_days": 45,
            "max_pack_facts": 0,
            "token_cap": 20000,
            "bootstrap_days": 14,
            "bootstrap_max_items": 60,
            "max_items_per_cycle": 40,
            "markdown_path": str(self.tmp / "state" / "memory.md"),
        }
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

    def _trigger(self) -> int:
        return insert_trigger(
            self.conn,
            Trigger(
                instrument="gold",
                kind="price",
                window_start_utc=WINDOW_START,
                window_end_utc=WINDOW_END,
                return_pct=1.0,
                threshold_used=0.6,
                status="pending",
            ),
            now=NOW,
        )

    def _run(self, *, config=None, memory_transport=None, llm_clients=None):
        return run_cycle(
            config or self.config,
            self.conn,
            dry_run=False,
            now=NOW,
            price_provider=FakePriceProvider(),
            news_fetcher=fake_fetcher,
            news_cache_dir=self.tmp / "cache",
            llm_clients=llm_clients,
            memory_transport=memory_transport,
        )

    def test_full_cycle_carries_memory_into_the_pack_and_traces_all_agents(self) -> None:
        trigger_id = self._trigger()
        analyst = QueueClient([draft_json()], model=self.config.models.analyst)
        verifier = QueueClient([verifier_json()], model=self.config.models.verifier)
        memory = MemoryTransport()

        report = self._run(
            memory_transport=memory, llm_clients=(analyst, verifier)
        )
        self.assertTrue(report.ok, report.to_dict())
        names = [step.name for step in report.steps]
        self.assertLess(names.index("memory_updater"), names.index("context_assembler"))
        self.assertLess(names.index("context_assembler"), names.index("analyst_verifier"))

        facts = list(self.conn.execute("SELECT * FROM memory_facts"))
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0]["scope"], "gold")
        self.assertIn("Central-bank buying", facts[0]["summary"])

        analysis = self.conn.execute("SELECT context_json, verdict FROM analyses").fetchone()
        context = json.loads(analysis["context_json"])
        self.assertEqual(context["background"][0]["ref"], "M1")
        self.assertEqual(context["background"][0]["horizon"], "structural")
        self.assertEqual(analysis["verdict"], "pass")

        roles = [
            row["agent_role"]
            for row in self.conn.execute("SELECT agent_role FROM agent_traces ORDER BY id")
        ]
        self.assertEqual(roles, ["memory_updater", "analyst", "verifier"])
        memory_row = self.conn.execute(
            "SELECT * FROM agent_traces WHERE agent_role = 'memory_updater'"
        ).fetchone()
        self.assertEqual(memory_row["cycle_run_id"], report.run_log_id)
        self.assertIsNone(memory_row["trigger_id"])
        self.assertEqual(memory_row["ok"], 1)

        email = self.conn.execute("SELECT * FROM emails WHERE kind = 'alert'").fetchone()
        self.assertIsNotNone(email)
        self.assertGreaterEqual(email["analysis_id"], 1)

        markdown = self.tmp / "state" / "memory.md"
        self.assertTrue(markdown.is_file())
        self.assertIn("Central-bank buying", markdown.read_text(encoding="utf-8"))
        self.assertEqual(self.conn.execute("SELECT status FROM triggers").fetchone()[0], "analyzed")
        self.assertEqual(trigger_id, 1)

    def test_disabled_memory_skips_the_step_without_an_llm_call(self) -> None:
        self._trigger()
        config = self._config(memory_enabled=False)
        analyst = QueueClient([draft_json()], model=config.models.analyst)
        verifier = QueueClient([verifier_json()], model=config.models.verifier)
        memory = MemoryTransport()

        report = self._run(
            config=config, memory_transport=memory, llm_clients=(analyst, verifier)
        )
        self.assertTrue(report.ok, report.to_dict())
        step = next(step for step in report.steps if step.name == "memory_updater")
        self.assertEqual(step.status, "skipped")
        self.assertEqual(memory.requests, [])
        self.assertEqual(
            int(self.conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0]), 0
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
