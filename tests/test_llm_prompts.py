from __future__ import annotations

import json
import unittest
from dataclasses import replace

import _support as support

from commodities.llm.prompts import (
    ANALYST_SCHEMA_REMINDER,
    ANALYST_SYSTEM_PROMPT,
    VERIFIER_SCHEMA_REMINDER,
    VERIFIER_SYSTEM_PROMPT,
    build_analyst_messages,
    build_verifier_messages,
)
from commodities.models import AnalystDraft, ContextMemory, ContextPack, VerifierIssue
from commodities.timeutil import parse_utc

FIXTURES = support.ROOT / "fixtures" / "llm"

EXPECTED_ANALYST_SYSTEM = """You explain why a commodity price moved, using ONLY the context pack provided.
Rules:
- Every factual claim must cite one or more ids from the pack. Use H#/D#/E# for fresh evidence from the latest ~4h window. Use M# only for dated ongoing background, never as proof that something broke today.
- Distinguish two kinds of support: (a) a fresh catalyst (H/D/E) published in or near the move window; (b) an ongoing fundamental backdrop (M) that may explain continuation or repricing of known conditions. For M, say "since <date>" or "against a backdrop of" and never present it as breaking news today.
- Rank candidate drivers by how well the evidence fits the move's timing and direction. A fresh catalyst outranks a generic backdrop when both are plausible.
- Match the sign of trigger.move_pct: if the move is positive, never say the trigger instrument fell or slipped; if it is negative, never say it rose or gained.
- Note timing honestly: if a headline was published AFTER the move started, say it may be a consequence, not a cause.
- If neither fresh news nor an active fundamental plausibly aligns with the move, set no_clear_driver=true. Do not invent one.
- Never predict future prices. Describe what happened and what is known to be scheduled.
- Plain English, short sentences, no jargon.
Return JSON only, matching the schema."""

EXPECTED_VERIFIER_SYSTEM = """You are a strict fact-checker. You get the CONTEXT PACK and an analyst DRAFT.
For every claim in the draft, check it against the cited ids only.
FRESH VS BACKDROP: H/D/E ids are fresh evidence from the latest ~4h window. M ids are dated memory facts: ongoing fundamentals, NOT breaking news today. A claim supported only by M may pass only when it is framed as ongoing background or a continuation of known conditions; fail it if the draft presents an old M fact as something that broke or was announced today.
Fail the draft if any claim: is not supported by its cited ids; misstates a number, name, date or direction; treats an item published after the move started as a cause without saying timing is unclear; or contains a prediction.
DIRECTION RULE: compare every direction word near the trigger instrument in the draft and in your bullets with trigger.move_pct. Fail if the instrument is said to have fallen when the move is positive, or to have risen when the move is negative. A bullet that mentions both directions is judged by the word nearest the instrument.
BULLET RULES: every bullet must be purely qualitative. Never write digits, percentages, prices, times, dates, spelled-out number words, Roman numerals or fractions in a bullet; code adds all numbers and times. If a supported claim needs a number to be correct, paraphrase the direction without the number.
Return JSON only:
{"verdict": "pass|fail", "issues": [{"claim": "...", "problem": "..."}], "bullets": ["3-6 concise qualitative bullets, supported claims only, each ending with its cite ids"]}"""


def pack() -> ContextPack:
    return ContextPack.from_json((FIXTURES / "context_pack.json").read_text(encoding="utf-8"))


def schema_json(reminder: str) -> dict:
    _, payload = reminder.split("\n", 1)
    return json.loads(payload)


class AnalystPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.context = pack()
        self.messages = build_analyst_messages(self.context)

    def test_system_prompt_is_verbatim_spec_text(self) -> None:
        self.assertEqual(ANALYST_SYSTEM_PROMPT, EXPECTED_ANALYST_SYSTEM)

    def test_all_spec_rules_are_present(self) -> None:
        for phrase in (
            "ONLY the context pack",
            "Every factual claim must cite one or more ids",
            "H#/D#/E# for fresh evidence",
            "M# only for dated ongoing background",
            "ongoing fundamental backdrop",
            "never present it as breaking news today",
            "Rank candidate drivers",
            "Match the sign of trigger.move_pct",
            "never say the trigger instrument fell",
            "Note timing honestly",
            "may be a consequence, not a cause",
            "no_clear_driver=true",
            "Do not invent one",
            "Never predict future prices",
            "Plain English, short sentences, no jargon",
            "Return JSON only",
        ):
            self.assertIn(phrase, self.messages.system)

    def test_user_contains_the_full_context_pack_evidence(self) -> None:
        for item in self.context.items:
            self.assertIn(item.title, self.messages.user)
        self.assertIn("COMEX gold registered stocks", self.messages.user)
        self.assertIn("FOMC statement", self.messages.user)
        self.assertIn('"instrument": "gold"', self.messages.user)
        # The background key is rendered once in the dedicated section, never
        # duplicated inside the JSON block.
        self.assertNotIn('"background"', self.messages.user.split("CONTEXT PACK (JSON):", 1)[1].split("LATEST NEWS", 1)[0])

    def test_background_is_rendered_exactly_once(self) -> None:
        memory = ContextMemory(
            ref="M37",
            fact_id=37,
            scope="gold",
            horizon="structural",
            sentiment="bearish",
            summary="The Fed has held policy rates high.",
            status="active",
            first_seen_utc=parse_utc("2026-11-01T00:00:00Z"),
            last_confirmed_utc=parse_utc("2026-11-09T00:00:00Z"),
        )
        context = replace(self.context, background=(memory,))
        user = build_analyst_messages(context).user
        self.assertEqual(user.count("The Fed has held policy rates high."), 1)
        self.assertNotIn('"background"', user)
        self.assertIn(
            "- [M37] [gold] [structural] [bearish] "
            "(2026-11-01..2026-11-09): The Fed has held policy rates high.",
            user,
        )

    def test_latest_and_background_sections_are_separated(self) -> None:
        self.assertIn("LATEST NEWS & DATA", self.messages.user)
        self.assertIn("ONGOING FUNDAMENTALS & BACKDROP", self.messages.user)
        self.assertIn("H# headlines", self.messages.user)
        self.assertIn("M# memory facts", self.messages.user)

    def test_no_context_leakage(self) -> None:
        lowered = (self.messages.system + self.messages.user).lower()
        self.assertNotIn("api_key", lowered)
        self.assertNotIn("authorization", lowered)
        self.assertNotIn("config.yaml", lowered)
        # Only the pack's ids appear; the fixture contains H1, H2, D1, E1.
        for bogus in ("H3", "H99", "D9", "E9"):
            self.assertNotIn(bogus, self.messages.user)

    def test_schema_reminder_is_valid_compact_json(self) -> None:
        self.assertIn(ANALYST_SCHEMA_REMINDER, self.messages.user)
        schema = schema_json(ANALYST_SCHEMA_REMINDER)
        self.assertEqual(schema["no_clear_driver"], False)
        self.assertEqual(
            set(schema),
            {"no_clear_driver", "summary", "drivers", "other_instruments", "unknowns"},
        )
        self.assertEqual(
            set(schema["drivers"][0]),
            {"rank", "claim", "cites", "timing", "confidence"},
        )

    def test_retry_issues_are_appended_and_pack_is_still_complete(self) -> None:
        issues = [
            VerifierIssue(claim="Gold fell on the Fed statement.", problem="E1 is an event id, not a headline."),
            "Verifier response failed parsing: not valid JSON",
        ]
        retry = build_analyst_messages(self.context, retry_issues=issues)
        self.assertIn("Fed officials signal slower tightening", retry.user)
        self.assertIn('"events"', retry.user)
        self.assertIn("PREVIOUS ATTEMPT FAILED", retry.user)
        self.assertIn("E1 is an event id, not a headline.", retry.user)
        self.assertIn("Verifier response failed parsing", retry.user)
        self.assertIn(ANALYST_SCHEMA_REMINDER, retry.user)
        self.assertEqual(retry.system, self.messages.system)

    def test_no_retry_block_without_issues(self) -> None:
        self.assertNotIn("PREVIOUS ATTEMPT FAILED", self.messages.user)

    def test_messages_also_behave_like_a_role_content_list(self) -> None:
        messages = list(self.messages)
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[0]["content"], ANALYST_SYSTEM_PROMPT)
        self.assertEqual(messages[1]["role"], "user")
        self.assertEqual(messages[1]["content"], self.messages.user)


class VerifierPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.context = pack()
        self.draft = AnalystDraft.from_json((FIXTURES / "analyst_pass.json").read_text(encoding="utf-8"))
        self.messages = build_verifier_messages(self.context, self.draft)

    def test_system_prompt_is_verbatim_spec_text(self) -> None:
        self.assertEqual(VERIFIER_SYSTEM_PROMPT, EXPECTED_VERIFIER_SYSTEM)

    def test_verifier_rules_are_present(self) -> None:
        for phrase in (
            "strict fact-checker",
            "CONTEXT PACK",
            "analyst DRAFT",
            "cited ids only",
            "FRESH VS BACKDROP",
            "ongoing fundamentals",
            "NOT breaking news today",
            "not supported by its cited ids",
            "misstates a number, name, date or direction",
            "DIRECTION RULE",
            "judged by the word nearest the instrument",
            "published after the move started",
            "contains a prediction",
            "purely qualitative",
            "spelled-out number words",
            "Roman numerals",
            "Return JSON only",
        ):
            self.assertIn(phrase, self.messages.system)

    def test_user_contains_pack_and_draft(self) -> None:
        self.assertIn("Fed officials signal slower tightening", self.messages.user)
        self.assertIn('"events"', self.messages.user)
        self.assertIn(self.draft.to_json(), self.messages.user)
        self.assertIn("ANALYST DRAFT (JSON):", self.messages.user)

    def test_verifier_schema_reminder(self) -> None:
        self.assertIn(VERIFIER_SCHEMA_REMINDER, self.messages.user)
        schema = schema_json(VERIFIER_SCHEMA_REMINDER)
        self.assertEqual(set(schema), {"verdict", "issues", "bullets"})
        self.assertEqual(schema["verdict"], "pass|fail")

    def test_prompts_are_deterministic(self) -> None:
        again = build_verifier_messages(self.context, self.draft)
        self.assertEqual(again, self.messages)


if __name__ == "__main__":
    unittest.main()
