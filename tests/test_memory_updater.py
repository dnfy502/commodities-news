"""Incremental memory updater: bootstrap, cursor, budget, traces and stubs."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import _support as support
from test_context_common import add_item, make_conn, seed_feed

from commodities.config import load_config
from commodities.memory.store import get_last_processed_item_id
from commodities.memory.updater import BATCH_SIZE, build_memory_messages, run_memory_updater
from commodities.providers.llm import LLMResponse, StubLLM
from commodities.timeutil import parse_utc, to_utc_iso

NOW = parse_utc("2026-11-20T12:00:00Z")


def memory_config(tmp_path: Path, **overrides: object):
    data = support.base_config()
    memory = {
        "enabled": True,
        "episodic_ttl_days": 14,
        "transient_ttl_days": 3,
        "structural_stale_days": 45,
        "max_pack_facts": 0,
        "token_cap": 20000,
        "bootstrap_days": 14,
        "bootstrap_max_items": 60,
        "max_items_per_cycle": 40,
        "markdown_path": str(tmp_path / "state" / "memory.md"),
    }
    memory.update(overrides)
    data["memory"] = memory
    path = support.write_config(tmp_path, data)
    return load_config(path, load_env=False)


class ScriptedTransport:
    """Deterministic LLM double that can derive its answer from the batch."""

    name = "scripted"
    model = "deepseek-v4.1-flash"

    def __init__(self, responder, *, cost_usd: float = 0.001, allowance_usd: float = 0.002) -> None:
        self.responder = responder
        self.requests: list = []
        self.cost_usd = cost_usd
        self.allowance_usd = allowance_usd

    def complete_json(self, request):
        self.requests.append(request)
        text = self.responder(request) if callable(self.responder) else str(self.responder)
        return LLMResponse(
            text=text,
            model=self.model,
            tokens_in=120,
            tokens_out=25,
            raw={"provider": "scripted"},
            cost_usd=self.cost_usd,
            allowance_usd=self.allowance_usd,
            billing_source="balance",
            transport="scripted",
            reasoning_tokens=7,
        )


def _batch_items(request) -> list[dict]:
    marker = "ITEMS TO PROCESS (JSON):\n"
    return json.loads(request.user.split(marker, 1)[1].split("\n\nReturn", 1)[0])


class MemoryUpdaterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = make_conn(self.tmp)
        self.feed = seed_feed(self.conn, "synthetic_wire")
        self.config = memory_config(self.tmp)
        self.markdown = Path(self.config.memory.markdown_path)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _item(self, guid: str, *, days_ago: int, tagged: bool = True, theme: bool = False) -> int:
        published = NOW - timedelta(days=days_ago)
        item = add_item(
            self.conn,
            self.feed,
            guid=guid,
            title=guid,
            pub=to_utc_iso(published),
            first_seen=to_utc_iso(published),
            commodities=["gold"] if tagged else (),
            themes=["fed"] if theme else (),
            is_backlog=False,
        )
        assert item is not None
        return item

    def _add_first_item_ops(self, request) -> str:
        items = _batch_items(request)
        return json.dumps(
            {
                "ops": [
                    {
                        "op": "ADD",
                        "scope": "gold",
                        "horizon": "structural",
                        "sentiment": "bullish",
                        "summary": "Central-bank buying remains a durable bid.",
                        "source_item_id": items[0]["id"],
                    }
                ]
            }
        )

    def _count(self, table: str) -> int:
        return int(self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    def _fact(
        self,
        scope: str,
        horizon: str,
        summary: str,
        *,
        status: str = "active",
    ) -> int:
        stamp = to_utc_iso(NOW)
        cursor = self.conn.execute(
            """
            INSERT INTO memory_facts (
                scope, horizon, summary, sentiment, source_item_id,
                first_seen_utc, last_confirmed_utc, expires_at_utc,
                status, superseded_by, updated_utc
            ) VALUES (?, ?, ?, 'neutral', NULL, ?, ?, NULL, ?, NULL, ?)
            """,
            (scope, horizon, summary, stamp, stamp, status, stamp),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def test_snapshot_passes_every_scope_even_when_macro_and_gold_exceed_sixty(self) -> None:
        for index in range(31):
            self._fact("MACRO", "structural", f"Macro regime item {index}.")
            self._fact("gold", "structural", f"Gold regime item {index}.")
        crude = self._fact("crude", "structural", "OPEC+ quota framework remains in force.")
        copper = self._fact("copper", "structural", "Smelter capacity ceiling limits refined output.")
        silver = self._fact("silver", "structural", "Silver mine supply stays in deficit.")
        episodic = self._fact("crude", "episodic", "Strait of Hormuz tanker attacks disrupt shipping.")
        item = self._item("pending", days_ago=1)

        _, user = build_memory_messages(
            self.conn,
            [{"id": item, "commodities": '["crude"]'}],
            now=NOW,
            token_cap=20000,
        )
        payload = user.split("EXISTING FACTS (JSON):\n", 1)[1].split("\n\nITEMS TO PROCESS", 1)[0]
        facts = json.loads(payload)
        by_id = {fact["id"]: fact for fact in facts}

        self.assertEqual(len(facts), 66)
        self.assertEqual(by_id[crude]["ref"], f"M{crude}")
        self.assertEqual(by_id[copper]["scope"], "copper")
        self.assertEqual(by_id[silver]["scope"], "silver")
        self.assertEqual(by_id[episodic]["horizon"], "episodic")
        self.assertEqual(by_id[episodic]["ref"], f"M{episodic}")

    def test_tight_snapshot_budget_does_not_let_macro_evict_commodities(self) -> None:
        for index in range(30):
            self._fact("MACRO", "structural", f"Macro policy paragraph number {index} about liquidity.")
        for scope in ("crude", "copper", "silver"):
            self._fact(scope, "structural", f"{scope.title()} supply deficit persists for years.")
        item = self._item("pending", days_ago=1)

        _, user = build_memory_messages(
            self.conn,
            [{"id": item, "commodities": '["crude","copper","silver"]'}],
            now=NOW,
            token_cap=260,
        )
        payload = user.split("EXISTING FACTS (JSON):\n", 1)[1].split("\n\nITEMS TO PROCESS", 1)[0]
        scopes = {fact["scope"] for fact in json.loads(payload)}
        self.assertIn("crude", scopes)
        self.assertIn("copper", scopes)
        self.assertIn("silver", scopes)
        self.assertIn("MACRO", scopes)

    def test_auto_bootstrap_processes_recent_items_without_a_cli_tool(self) -> None:
        recent = [self._item(f"recent-{index}", days_ago=index + 1) for index in range(3)]
        self._item("old-relevant", days_ago=30)
        self._item("irrelevant-untagged", days_ago=1, tagged=False)

        transport = ScriptedTransport(self._add_first_item_ops)
        result = run_memory_updater(
            self.conn, self.config, transport, NOW, log_dir=self.tmp / "log"
        )

        self.assertEqual(result.status, "ok", result)
        self.assertEqual(result.items_processed, 3)
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(self._count("memory_facts"), 1)
        self.assertEqual(get_last_processed_item_id(self.conn), max(recent))
        self.assertTrue(self.markdown.is_file())
        self.assertIn("Central-bank buying", self.markdown.read_text(encoding="utf-8"))

    def test_cursor_advances_and_a_no_item_run_makes_no_llm_call(self) -> None:
        first = self._item("one", days_ago=1)
        second = self._item("two", days_ago=0)
        transport = ScriptedTransport(lambda request: '{"ops": []}')

        run = run_memory_updater(self.conn, self.config, transport, NOW)
        self.assertEqual(run.items_processed, 2)
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(get_last_processed_item_id(self.conn), max(first, second))

        again = run_memory_updater(self.conn, self.config, transport, NOW)
        self.assertEqual(again.items_selected, 0)
        self.assertEqual(again.llm_calls, 0)
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(get_last_processed_item_id(self.conn), max(first, second))

        # An untagged item is still not relevant, but the cursor catches up so
        # the next real item cannot be skipped.
        irrelevant = self._item("untagged", days_ago=0, tagged=False)
        caught_up = run_memory_updater(self.conn, self.config, transport, NOW)
        self.assertEqual(caught_up.llm_calls, 0)
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(get_last_processed_item_id(self.conn), irrelevant)

    def test_budget_exhaustion_skips_the_call_and_does_not_advance_the_cursor(self) -> None:
        self._item("pending", days_ago=1)
        transport = ScriptedTransport(self._add_first_item_ops)
        result = run_memory_updater(
            self.conn,
            self.config,
            transport,
            NOW,
            budget_remaining_usd=0.0,
        )
        self.assertEqual(result.status, "skipped")
        self.assertEqual(result.llm_calls, 0)
        self.assertEqual(len(transport.requests), 0)
        self.assertIsNone(get_last_processed_item_id(self.conn))
        self.assertEqual(self._count("memory_facts"), 0)

    def test_budget_is_decremented_by_cost_plus_allowance(self) -> None:
        self._item("pending", days_ago=1)
        transport = ScriptedTransport(lambda request: '{"ops": []}')
        result = run_memory_updater(
            self.conn, self.config, transport, NOW, budget_remaining_usd=1.0
        )
        self.assertAlmostEqual(result.budget_remaining_usd, 1.0 - 0.003, places=9)

    def test_complete_trace_is_written_to_sqlite_and_jsonl(self) -> None:
        self._item("pending", days_ago=1)
        transport = ScriptedTransport(self._add_first_item_ops)
        log_dir = self.tmp / "log"
        result = run_memory_updater(
            self.conn, self.config, transport, NOW, cycle_run_id=77, log_dir=log_dir
        )
        self.assertEqual(result.status, "ok")
        row = self.conn.execute("SELECT * FROM agent_traces").fetchone()
        self.assertEqual(row["agent_role"], "memory_updater")
        self.assertEqual(row["cycle_run_id"], 77)
        self.assertEqual(row["model"], "deepseek-v4.1-flash")
        self.assertEqual(row["ok"], 1)
        self.assertIn("MEMORY UPDATER", row["prompt_json"])
        self.assertIn('"ops"', row["response_text"])
        self.assertEqual(json.loads(row["parsed_json"])["ops"][0]["scope"], "gold")
        summary = json.loads(row["verdict_or_ops"])
        self.assertEqual(summary["added"], 1)
        self.assertEqual(row["input_tokens"], 120)
        self.assertEqual(row["output_tokens"], 25)
        self.assertEqual(row["reasoning_tokens"], 7)
        self.assertAlmostEqual(float(row["cost_usd"]), 0.003, places=9)

        lines = (log_dir / "agent_traces.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        payload = json.loads(lines[0])
        self.assertEqual(payload["agent_role"], "memory_updater")
        self.assertIn("MEMORY UPDATER", payload["prompt"]["messages"][1]["content"])
        self.assertEqual(payload["parsed"]["ops"][0]["horizon"], "structural")

    def test_parse_failure_is_traced_and_leaves_the_cursor_alone(self) -> None:
        item = self._item("pending", days_ago=1)
        transport = ScriptedTransport("Here is prose, not JSON.")
        result = run_memory_updater(self.conn, self.config, transport, NOW)
        self.assertEqual(result.status, "failed")
        self.assertIn("JSON", result.error)
        self.assertIsNone(get_last_processed_item_id(self.conn))
        self.assertIsNone(
            self.conn.execute(
                "SELECT value FROM memory_meta WHERE key = 'last_processed_item_id'"
            ).fetchone()
        )
        row = self.conn.execute("SELECT * FROM agent_traces").fetchone()
        self.assertEqual(row["ok"], 0)
        self.assertEqual(row["verdict_or_ops"], "parse_error")
        self.assertIn("JSON", row["error"])
        self.assertGreaterEqual(item, 1)

    def test_markdown_fenced_json_is_accepted(self) -> None:
        item = self._item("pending", days_ago=1)
        payload = {
            "ops": [
                {
                    "op": "ADD",
                    "scope": "silver",
                    "horizon": "structural",
                    "sentiment": "bullish",
                    "summary": "Official-sector silver demand is firm.",
                    "source_item_id": item,
                }
            ]
        }
        fenced = "```json\n" + json.dumps(payload) + "\n```"
        transport = ScriptedTransport(fenced)
        result = run_memory_updater(self.conn, self.config, transport, NOW)
        self.assertEqual(result.status, "ok", result)
        self.assertEqual(result.facts_added, 1)
        self.assertEqual(self._count("memory_facts"), 1)

    def test_batches_of_twenty_and_one_cursor_write(self) -> None:
        ids = [self._item(f"item-{index}", days_ago=0) for index in range(BATCH_SIZE + 5)]
        transport = ScriptedTransport(lambda request: '{"ops": []}')
        result = run_memory_updater(self.conn, self.config, transport, NOW)
        self.assertEqual(result.items_processed, len(ids))
        self.assertEqual(result.batches, 2)
        self.assertEqual(len(transport.requests), 2)
        self.assertEqual(get_last_processed_item_id(self.conn), max(ids))

    def test_bootstrap_outside_the_window_advances_to_max_id_without_an_llm_call(self) -> None:
        old = self._item("too-old", days_ago=30)
        transport = ScriptedTransport(lambda request: '{"ops": []}')
        result = run_memory_updater(self.conn, self.config, transport, NOW)
        self.assertEqual(result.llm_calls, 0)
        self.assertEqual(transport.requests, [])
        self.assertEqual(result.items_selected, 0)
        self.assertEqual(get_last_processed_item_id(self.conn), old)

    def test_stub_llm_transport_runs_cleanly(self) -> None:
        item = self._item("pending", days_ago=1)
        result = run_memory_updater(self.conn, self.config, StubLLM(model="stub"), NOW)
        self.assertEqual(result.status, "ok", result)
        self.assertEqual(result.llm_calls, 1)
        self.assertEqual(result.ops_applied, 0)
        self.assertEqual(self._count("memory_facts"), 0)
        self.assertEqual(get_last_processed_item_id(self.conn), item)
        row = self.conn.execute("SELECT * FROM agent_traces").fetchone()
        self.assertEqual(row["ok"], 1)
        self.assertEqual(json.loads(row["parsed_json"]), {"ops": []})

    def test_dry_run_traces_but_applies_nothing(self) -> None:
        item = self._item("pending", days_ago=1)
        transport = ScriptedTransport(self._add_first_item_ops)
        result = run_memory_updater(
            self.conn, self.config, transport, NOW, dry_run=True
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(self._count("memory_facts"), 0)
        self.assertIsNone(get_last_processed_item_id(self.conn))
        self.assertFalse(self.markdown.exists())
        self.assertEqual(self._count("agent_traces"), 1)
        self.assertGreaterEqual(item, 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
