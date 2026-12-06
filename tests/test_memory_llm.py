"""M# backdrop citations in the analyst, verifier and prompt framing."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import _support  # noqa: F401
import test_llm_support as llm_support

from commodities.llm.analyst import context_ids, parse_analyst
from commodities.llm.orchestrator import run_analysis
from commodities.llm.prompts import build_analyst_messages, build_verifier_messages
from commodities.llm.traces import TraceContext
from commodities.llm.verifier import parse_verifier
from commodities.models import AnalystDraft, ContextMemory, ContractError
from commodities.timeutil import parse_utc


def pack_with_background():
    memory = ContextMemory(
        ref="M1",
        fact_id=11,
        scope="gold",
        horizon="structural",
        sentiment="bearish",
        summary="The Fed has held policy rates at a high level since early November.",
        status="active",
        first_seen_utc=parse_utc("2026-11-01T00:00:00Z"),
        last_confirmed_utc=parse_utc("2026-11-09T00:00:00Z"),
    )
    return replace(llm_support.pack(), background=(memory,))


class MemoryCitationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.context = pack_with_background()

    def test_analyst_may_cite_memory_as_ongoing_background(self) -> None:
        text = llm_support.draft_json(
            cites=("M1",),
            claim="Gold has been pressured since early November by high policy rates.",
        )
        draft = parse_analyst(text, self.context)
        self.assertEqual(draft.drivers[0].cites, ("M1",))
        self.assertIn("M1", context_ids(self.context))

    def test_analyst_may_not_present_memory_as_breaking_today(self) -> None:
        for framing in ("today", "this morning", "just", "breaking"):
            with self.subTest(framing=framing):
                text = llm_support.draft_json(
                    cites=("M1",),
                    claim=f"Gold fell {framing} after the Fed decision.",
                )
                with self.assertRaises(ContractError) as caught:
                    parse_analyst(text, self.context)
                self.assertIn("ongoing", str(caught.exception))

    def test_mixed_fresh_and_memory_citation_is_allowed(self) -> None:
        text = llm_support.draft_json(
            cites=("H1", "M1"),
            claim="A fresh headline today reinforced the ongoing high-rate backdrop.",
        )
        draft = parse_analyst(text, self.context)
        self.assertEqual(draft.drivers[0].cites, ("H1", "M1"))

    def test_memory_backdrop_may_explain_todays_effect(self) -> None:
        text = llm_support.draft_json(
            cites=("M1",),
            claim="High policy rates have weighed on gold again today.",
        )
        draft = parse_analyst(text, self.context)
        self.assertEqual(draft.drivers[0].cites, ("M1",))

    def test_unknown_memory_ref_is_rejected(self) -> None:
        text = llm_support.draft_json(cites=("M9",))
        with self.assertRaises(ContractError) as caught:
            parse_analyst(text, self.context)
        self.assertIn("M9", str(caught.exception))

    def test_verifier_accepts_memory_backdrop_bullet(self) -> None:
        payload = llm_support.verifier_json(
            bullets=("Gold has been pressured since early November by high rates [M1].",)
        )
        result = parse_verifier(payload, self.context)
        self.assertEqual(result.verdict, "pass")

    def test_verifier_rejects_memory_as_breaking_today(self) -> None:
        payload = llm_support.verifier_json(
            bullets=("Gold fell today after the Fed decision [M1].",)
        )
        with self.assertRaises(ContractError) as caught:
            parse_verifier(payload, self.context)
        self.assertIn("ongoing", str(caught.exception))

    def test_verifier_rejects_uncited_claim_bullet(self) -> None:
        payload = llm_support.verifier_json(
            bullets=("Gold fell because the dollar strengthened.",)
        )
        with self.assertRaises(ContractError) as caught:
            parse_verifier(payload, self.context)
        self.assertIn("without a citation", str(caught.exception))

    def test_verifier_accepts_the_no_driver_fallback_bullet(self) -> None:
        payload = llm_support.verifier_json(
            bullets=("No supported driver was found in the context pack.",)
        )
        self.assertEqual(parse_verifier(payload, self.context).verdict, "pass")

    def test_prompts_label_background_as_not_breaking(self) -> None:
        analyst = build_analyst_messages(self.context).user
        verifier = build_verifier_messages(
            self.context, AnalystDraft.from_json(llm_support.draft_json())
        ).user
        for text in (analyst, verifier):
            self.assertIn("ONGOING FUNDAMENTALS & BACKDROP", text)
            self.assertIn("[M1] [gold] [structural]", text)
            self.assertIn("NOT breaking news today", text)
            self.assertIn("The Fed has held policy rates", text)

    def test_orchestrator_runs_with_memory_and_traces_both_agents(self) -> None:
        config = llm_support.config()
        analyst = llm_support.QueueClient(
            [
                llm_support.draft_json(
                    cites=("M1",),
                    claim="Gold has been pressured since early November by high policy rates.",
                )
            ],
            model=config.models.analyst,
        )
        verifier = llm_support.QueueClient(
            [
                llm_support.verifier_json(
                    bullets=("Gold has been pressured since early November by high rates [M1].",)
                )
            ],
            model=config.models.verifier,
        )
        with tempfile.TemporaryDirectory() as tmp:
            from commodities.db import init_db

            conn = init_db(Path(tmp) / "trace.db")
            try:
                trace = TraceContext(conn=conn, log_dir=Path(tmp) / "log", now=parse_utc("2026-11-10T00:00:00Z"))
                outcome = run_analysis(
                    self.context,
                    config=config,
                    analyst_client=analyst,
                    verifier_client=verifier,
                    session_id="ses_memory",
                    trace=trace,
                )
                self.assertTrue(outcome.ok, outcome.failure_reason)
                roles = [
                    row["agent_role"]
                    for row in conn.execute("SELECT agent_role FROM agent_traces ORDER BY id")
                ]
                self.assertEqual(roles, ["analyst", "verifier"])
                prompts = [
                    row["prompt_json"]
                    for row in conn.execute("SELECT prompt_json FROM agent_traces ORDER BY id")
                ]
                self.assertTrue(all("[M1] [gold] [structural]" in prompt for prompt in prompts))
            finally:
                conn.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
