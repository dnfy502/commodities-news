"""The two prompts from SPEC.md, verbatim, plus a compact schema reminder.

Both calls see only the context pack (the verifier also sees the analyst draft).
Nothing from the config, environment, database or wall clock is added, so a
prompt can be replayed byte-for-byte from the stored pack.

``build_analyst_messages`` and ``build_verifier_messages`` return a
:class:`PromptMessages` pair of strings.  The schema reminder is appended to
the user message as the task requires; it is not a second API turn.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ..models import AnalystDraft, ContextPack, VerifierIssue
from ..timeutil import to_utc_iso


ANALYST_SYSTEM_PROMPT = """You explain why a commodity price moved, using ONLY the context pack provided.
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


VERIFIER_SYSTEM_PROMPT = """You are a strict fact-checker. You get the CONTEXT PACK and an analyst DRAFT.
For every claim in the draft, check it against the cited ids only.
FRESH VS BACKDROP: H/D/E ids are fresh evidence from the latest ~4h window. M ids are dated memory facts: ongoing fundamentals, NOT breaking news today. A claim supported only by M may pass only when it is framed as ongoing background or a continuation of known conditions; fail it if the draft presents an old M fact as something that broke or was announced today.
Fail the draft if any claim: is not supported by its cited ids; misstates a number, name, date or direction; treats an item published after the move started as a cause without saying timing is unclear; or contains a prediction.
DIRECTION RULE: compare every direction word near the trigger instrument in the draft and in your bullets with trigger.move_pct. Fail if the instrument is said to have fallen when the move is positive, or to have risen when the move is negative. A bullet that mentions both directions is judged by the word nearest the instrument.
BULLET RULES: every bullet must be purely qualitative. Never write digits, percentages, prices, times, dates, spelled-out number words, Roman numerals or fractions in a bullet; code adds all numbers and times. If a supported claim needs a number to be correct, paraphrase the direction without the number.
Return JSON only:
{"verdict": "pass|fail", "issues": [{"claim": "...", "problem": "..."}], "bullets": ["3-6 concise qualitative bullets, supported claims only, each ending with its cite ids"]}"""


ANALYST_SCHEMA_REMINDER = """SCHEMA (return exactly one JSON object, no prose):
{"no_clear_driver": false, "summary": "2-3 plain sentences", "drivers": [{"rank": 1, "claim": "...", "cites": ["H1", "E1"], "timing": "before|after|unclear", "confidence": "high|medium|low"}], "other_instruments": "one line on whether other commodities moved in sympathy", "unknowns": ["what the pack cannot tell us"]}"""


VERIFIER_SCHEMA_REMINDER = """SCHEMA (return exactly one JSON object, no prose):
{"verdict": "pass|fail", "issues": [{"claim": "...", "problem": "..."}], "bullets": ["3-6 concise qualitative bullets, no digits/numbers/times, supported claims only, each ending with its cite ids"]}"""


@dataclass(frozen=True, slots=True)
class PromptMessages:
    """A rendered system/user pair ready for :class:`LLMRequest`.

    It also behaves like the two-message list an OpenAI-style caller expects
    (``messages[0]["role"] == "system"``), while named fields keep the
    orchestrator readable.
    """

    system: str
    user: str

    def as_dict(self) -> dict[str, str]:
        return {"system": self.system, "user": self.user}

    def as_messages(self) -> list[dict[str, str]]:
        return [
            {"role": "system", "content": self.system},
            {"role": "user", "content": self.user},
        ]

    def __iter__(self):
        return iter(self.as_messages())

    def __len__(self) -> int:
        return 2

    def __getitem__(self, index: int) -> dict[str, str]:
        return self.as_messages()[index]


def _latest_evidence_lines(context_pack: ContextPack) -> list[str]:
    lines: list[str] = [
        "LATEST NEWS & DATA — fresh ~4h window; citable evidence "
        "(H# headlines, D# data, E# events, plus prices):"
    ]
    for item in context_pack.items:
        lines.append(
            f"- {item.id} · {item.source} · {to_utc_iso(item.pub_utc)} — {item.title}"
        )
    for point in context_pack.data:
        change = "" if point.change in (None, "") else f" · change {point.change}"
        lines.append(
            f"- {point.id} · {point.series} · as of {to_utc_iso(point.as_of_utc)} · "
            f"{point.value}{(' ' + point.unit) if point.unit else ''}{change}"
        )
    for event in context_pack.events:
        lines.append(f"- {event.id} · {event.name} · {to_utc_iso(event.time_utc)} · {event.kind}")
    if len(lines) == 1:
        lines.append("- None in the fresh window.")
    return lines


def _background_lines(context_pack: ContextPack) -> list[str]:
    lines: list[str] = [
        "ONGOING FUNDAMENTALS & BACKDROP — dated M# memory facts; background only, "
        "NOT breaking news today:"
    ]
    for memory in context_pack.background:
        stale = ", STALE" if memory.status == "stale" else ""
        lines.append(
            f"- [{memory.ref}] [{memory.scope}] [{memory.horizon}] "
            f"[{memory.sentiment}] "
            f"({memory.first_seen_utc.date().isoformat()}.."
            f"{memory.last_confirmed_utc.date().isoformat()}{stale}): "
            f"{memory.summary}"
        )
    if len(lines) == 1:
        lines.append("- None recorded.")
    return lines


def _context_pack_json(context_pack: ContextPack) -> str:
    """Pack JSON for the prompt, without duplicating the background block.

    ``ContextPack.to_json()`` (and therefore ``analyses.context_json``) keeps
    ``background`` unchanged for byte-replayability.  The prompt renders those
    facts exactly once, in the dedicated backdrop section below.
    """

    payload = context_pack.to_dict()
    payload.pop("background", None)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _context_block(context_pack: ContextPack) -> str:
    return (
        "CONTEXT PACK (JSON):\n"
        + _context_pack_json(context_pack)
        + "\n\n"
        + "\n".join(_latest_evidence_lines(context_pack))
        + "\n\n"
        + "\n".join(_background_lines(context_pack))
    )


def _issue_payload(issues: Sequence[VerifierIssue | Mapping[str, Any] | str]) -> list[dict[str, str]]:
    payload: list[dict[str, str]] = []
    for issue in issues:
        if isinstance(issue, VerifierIssue):
            payload.append(issue.to_dict())
        elif isinstance(issue, Mapping):
            claim = issue.get("claim")
            problem = issue.get("problem")
            item: dict[str, str] = {}
            if isinstance(claim, str) and claim:
                item["claim"] = claim
            if isinstance(problem, str) and problem:
                item["problem"] = problem
            payload.append(item or {"problem": str(dict(issue))})
        else:
            payload.append({"problem": str(issue)})
    return payload


def _retry_block(issues: Sequence[VerifierIssue | Mapping[str, Any] | str] | None) -> str:
    if not issues:
        return ""
    if isinstance(issues, (str, VerifierIssue, Mapping)):
        issues = [issues]
    rendered = json.dumps(_issue_payload(issues), ensure_ascii=False, sort_keys=True)
    return (
        "\n\nPREVIOUS ATTEMPT FAILED. Fix every issue below using only the context pack, "
        "then return the complete JSON object again.\n"
        "ISSUES:\n" + rendered
    )


def build_analyst_messages(
    context_pack: ContextPack,
    retry_issues: Sequence[VerifierIssue | Mapping[str, Any] | str] | None = None,
) -> PromptMessages:
    """Analyst system prompt + context pack + schema reminder (+ retry issues)."""

    user = (
        _context_block(context_pack)
        + "\n\n"
        + ANALYST_SCHEMA_REMINDER
        + _retry_block(retry_issues)
    )
    return PromptMessages(system=ANALYST_SYSTEM_PROMPT, user=user)


def build_verifier_messages(context_pack: ContextPack, draft: AnalystDraft) -> PromptMessages:
    """Verifier system prompt + the same pack + the analyst draft."""

    user = (
        _context_block(context_pack)
        + "\n\nANALYST DRAFT (JSON):\n"
        + draft.to_json()
        + "\n\n"
        + VERIFIER_SCHEMA_REMINDER
    )
    return PromptMessages(system=VERIFIER_SYSTEM_PROMPT, user=user)


__all__ = [
    "ANALYST_SCHEMA_REMINDER",
    "ANALYST_SYSTEM_PROMPT",
    "PromptMessages",
    "VERIFIER_SCHEMA_REMINDER",
    "VERIFIER_SYSTEM_PROMPT",
    "build_analyst_messages",
    "build_verifier_messages",
]
