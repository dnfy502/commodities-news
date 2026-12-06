"""LLM client contract plus a deterministic offline stub.

The concrete HTTP transports (OpenCode Go/PAYG, OpenAI-compatible, Anthropic)
live in :mod:`commodities.llm.transports`.  The stub is schema-valid on
purpose: it lets the whole cycle, retry path and email renderer be exercised
with no key, no network and no spend.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from ..models import (
    AnalystDriver,
    AnalystDraft,
    ContractError,
    ContextPack,
    VerifierIssue,
    VerifierResult,
    parse_json_object,
)


@dataclass(frozen=True, slots=True)
class LLMRequest:
    """One provider-agnostic completion request.

    ``system`` and ``user`` are fully rendered prompts.  The context pack is
    embedded in ``user`` as JSON; the exact framing belongs to the prompt
    builder in phase 5.

    ``session_id`` is the OpenCode conversation id (``ses_...``).  One id is
    generated per analysis and reused by the analyst, verifier and retry so the
    gateway can correlate them and reuse its prompt cache.

    ``temperature``/``max_tokens`` are optional overrides; ``None`` means "use
    the client's configured value".  The orchestrator always passes the config
    values explicitly.
    """

    system: str
    user: str
    model: str
    temperature: float | None = None
    max_tokens: int | None = None
    session_id: str | None = None


@dataclass(frozen=True, slots=True)
class LLMResponse:
    """One completion plus the accounting metadata worth persisting.

    The first five fields keep the foundation contract.  Everything after
    ``raw`` is optional so the offline stub and older callers stay valid.
    ``cost_usd`` is 0 on Go within its allowance; ``allowance_usd`` is the
    Go-only dollars-of-monthly-limit figure.
    """

    text: str
    model: str
    tokens_in: int = 0
    tokens_out: int = 0
    raw: Mapping[str, Any] | None = None
    cost_usd: float = 0.0
    allowance_usd: float | None = None
    list_cost_usd: float | None = None
    billing_source: str = ""
    transport: str = ""
    request_id: str | None = None
    latency_ms: int = 0
    finish_reason: str | None = None
    cache_read_tokens: int = 0
    transport_attempts: int = 1
    #: Reasoning tokens the provider reports.  They count against max_tokens
    #: on this model family, so the trace records them even though the scratch
    #: ``reasoning_content`` text is never parsed as the answer.
    reasoning_tokens: int = 0

    def json(self) -> dict[str, Any]:
        """Parse the response strictly; a fence is tolerated, prose is not."""

        try:
            return parse_json_object(self.text, field_name="LLM response")
        except ContractError:
            raise
        except Exception as exc:
            raise ContractError(f"LLM response is not a JSON object: {exc}") from exc

    @property
    def total_cost_usd(self) -> float:
        """Budget-relevant spend: charged USD plus Go allowance consumed."""

        return float(self.cost_usd) + float(self.allowance_usd or 0.0)

    @property
    def total_usd(self) -> float:
        """Alias used by the daily budget aggregation."""

        return self.total_cost_usd


@runtime_checkable
class LLMClient(Protocol):
    """One JSON completion.  No tools, no web access, no streaming."""

    name: str

    def complete_json(self, request: LLMRequest) -> LLMResponse:
        ...


def _json_objects(text: str) -> list[dict[str, Any]]:
    """Extract every decodable JSON object from free text, in order."""

    decoder = json.JSONDecoder()
    objects: list[dict[str, Any]] = []
    index = 0
    while index < len(text):
        start = text.find("{", index)
        if start < 0:
            break
        try:
            value, end = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            index = start + 1
            continue
        if isinstance(value, dict):
            objects.append(value)
        index = start + max(end, 1)
    return objects


def _context_from(objects: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    for candidate in objects:
        if "trigger" in candidate and ("items" in candidate or "prices" in candidate):
            return candidate
    return None


def _draft_from(objects: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    for candidate in objects:
        if "no_clear_driver" in candidate and ("drivers" in candidate or "summary" in candidate):
            return candidate
    return None


def _context_ids(context: Mapping[str, Any] | None) -> set[str]:
    if not context:
        return set()
    ids: set[str] = set()
    for field_name in ("items", "data", "events"):
        values = context.get(field_name, [])
        if isinstance(values, list):
            for value in values:
                if isinstance(value, Mapping) and isinstance(value.get("id"), str):
                    ids.add(value["id"])
    background = context.get("background", [])
    if isinstance(background, list):
        for value in background:
            if isinstance(value, Mapping) and isinstance(value.get("ref"), str):
                ids.add(value["ref"])
    return ids


def _timing_for(item: Mapping[str, Any], trigger: Mapping[str, Any]) -> str:
    try:
        window = trigger.get("window_utc") or []
        from ..timeutil import parse_utc

        published = parse_utc(str(item.get("pub_utc")), field="item.pub_utc")
        started = parse_utc(str(window[0]), field="trigger.window_utc[0]")
    except (TypeError, ValueError, IndexError):
        return "unclear"
    if published < started:
        return "before"
    return "after"


class StubLLM:
    """Deterministic, schema-valid analyst/verifier for offline tests.

    It reads the context pack JSON out of the user prompt, cites real item ids
    and never invents one.  The same input always produces byte-identical JSON,
    which makes snapshot tests and retry tests stable.
    """

    name = "stub"

    def __init__(self, *, model: str = "stub") -> None:
        self.model = model

    def complete_json(self, request: LLMRequest) -> LLMResponse:
        system = request.system.lower()
        is_memory = "memory updater" in system or "fundamental memory" in system
        is_verifier = "fact-checker" in system or "verifier" in system or "DRAFT" in request.user
        objects = _json_objects(request.user)
        if is_memory:
            # Deterministic and conservative: the stub never invents a fact.
            # Real deployments get the same clean path with an empty op list.
            payload: dict[str, Any] = {"ops": []}
        elif is_verifier:
            payload = self._verify(objects, request.user)
        else:
            payload = self._analyse(objects)
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        tokens_in = max(1, (len(request.system) + len(request.user)) // 4)
        tokens_out = max(1, len(text) // 4)
        return LLMResponse(
            text=text,
            model=request.model or self.model,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            raw={"provider": "stub", "deterministic": True},
            billing_source="free",
            transport="stub",
        )

    @staticmethod
    def _analyse(objects: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        context = _context_from(objects)
        if context is None:
            return AnalystDraft(
                no_clear_driver=True,
                summary="No context pack was supplied, so no driver can be supported.",
                drivers=(),
                other_instruments="",
                unknowns=("The request did not include a context pack.",),
            ).to_dict()

        trigger = context.get("trigger") if isinstance(context.get("trigger"), Mapping) else {}
        instrument = str(trigger.get("instrument", "the instrument"))
        try:
            move_pct = float(trigger.get("move_pct", 0.0))
        except (TypeError, ValueError):
            move_pct = 0.0

        raw_items = context.get("items", [])
        items = [item for item in raw_items if isinstance(item, Mapping)] if isinstance(raw_items, list) else []
        drivers = []
        for index, item in enumerate(items[:3], start=1):
            item_id = item.get("id")
            if not isinstance(item_id, str) or not item_id:
                continue
            source = str(item.get("source", "unknown source"))
            title = str(item.get("title", "untitled item"))
            drivers.append(
                AnalystDriver(
                    rank=index,
                    claim=f'{source} reported "{title}".',
                    cites=(item_id,),
                    timing=_timing_for(item, trigger),  # type: ignore[arg-type]
                    confidence="medium" if index == 1 else "low",
                )
            )

        no_clear_driver = not drivers
        if no_clear_driver:
            summary = (
                f"{instrument.title()} moved {move_pct:+.1f}% in the trigger window; "
                "no headline in the context pack supports a specific driver."
            )
        else:
            summary = (
                f"{instrument.title()} moved {move_pct:+.1f}% in the trigger window. "
                f"{len(drivers)} headline(s) in the pack are candidates; timing is stated per driver."
            )

        prices = context.get("prices", [])
        other: list[str] = []
        if isinstance(prices, list):
            for price in prices:
                if not isinstance(price, Mapping):
                    continue
                try:
                    other.append(f"{str(price.get('instrument', '?')).title()} {float(price.get('move_pct', 0.0)):+.1f}%")
                except (TypeError, ValueError):
                    continue

        unknowns = [
            "Headlines cannot prove causation; only timing and direction are checked.",
            "The pack has no consensus forecast, so the size of any surprise is unknown.",
        ]
        return AnalystDraft(
            no_clear_driver=no_clear_driver,
            summary=summary,
            drivers=tuple(drivers),
            other_instruments="; ".join(other) if other else "No comparable moves in the pack.",
            unknowns=tuple(unknowns),
        ).to_dict()

    @staticmethod
    def _verify(objects: Sequence[Mapping[str, Any]], user: str) -> dict[str, Any]:
        context = _context_from(objects)
        draft_raw = _draft_from(objects)
        if draft_raw is None:
            return VerifierResult(
                verdict="fail",
                issues=(
                    VerifierIssue(
                        claim="analyst draft",
                        problem="No analyst draft was supplied to the verifier.",
                    ),
                ),
                bullets=(),
            ).to_dict()

        try:
            draft = AnalystDraft.from_dict(draft_raw)
        except ContractError as exc:
            return {
                "verdict": "fail",
                "issues": [{"claim": "analyst draft", "problem": f"Draft is not schema-valid: {exc}"}],
                "bullets": [],
            }

        known_ids = _context_ids(context)
        issues: list[dict[str, str]] = []
        for driver in draft.drivers:
            unknown = [cite for cite in driver.cites if cite not in known_ids]
            if unknown:
                issues.append(
                    {
                        "claim": driver.claim,
                        "problem": f"Cited id(s) not present in the context pack: {', '.join(unknown)}",
                    }
                )
        if issues:
            return {"verdict": "fail", "issues": issues, "bullets": []}

        if draft.drivers:
            bullets = [f"{driver.claim} [{', '.join(driver.cites)}]" for driver in draft.drivers[:6]]
        else:
            bullets = ["No supported driver was found in the context pack."]
        return {"verdict": "pass", "issues": [], "bullets": bullets}


__all__ = [
    "LLMClient",
    "LLMRequest",
    "LLMResponse",
    "StubLLM",
    "StubLLMTransport",
    "ContextPack",
]

#: Friendly alias used by the memory-updater docs/tests.
StubLLMTransport = StubLLM
