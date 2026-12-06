"""Helpers shared by the analyst/verifier/orchestration tests (not a test module)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Sequence

import _support as support

from commodities.models import ContextPack
from commodities.providers.llm import LLMRequest, LLMResponse

FIXTURES = support.ROOT / "fixtures" / "llm"


def pack() -> ContextPack:
    return ContextPack.from_json((FIXTURES / "context_pack.json").read_text(encoding="utf-8"))


def draft_json(
    *,
    cites: Sequence[str] = ("H1",),
    claim: str = "A synthetic headline was published shortly before the move.",
    no_clear_driver: bool = False,
    summary: str = "Gold moved in the trigger window.",
) -> str:
    return json.dumps(
        {
            "no_clear_driver": no_clear_driver,
            "summary": summary,
            "drivers": []
            if no_clear_driver
            else [
                {
                    "rank": 1,
                    "claim": claim,
                    "cites": list(cites),
                    "timing": "before",
                    "confidence": "medium",
                }
            ],
            "other_instruments": "Silver moved in the same direction.",
            "unknowns": ["The pack has no consensus forecast."],
        },
        ensure_ascii=False,
    )


def verifier_json(
    *,
    verdict: str = "pass",
    bullets: Sequence[str] = ("A supported claim [H1].",),
    issues: Sequence[dict[str, str]] = (),
) -> str:
    return json.dumps(
        {"verdict": verdict, "issues": list(issues), "bullets": list(bullets)},
        ensure_ascii=False,
    )


def config(
    *,
    analyst: str = "model-analyst",
    verifier: str = "model-verifier",
    cap: float | None = 5.0,
    max_tokens: int = 2048,
) -> SimpleNamespace:
    return SimpleNamespace(
        llm=SimpleNamespace(
            model_analyst=analyst,
            model_verifier=verifier,
            temperature=0,
            max_tokens=max_tokens,
            daily_spend_cap_usd=cap,
        ),
        models=SimpleNamespace(analyst=analyst, verifier=verifier),
        limits=SimpleNamespace(llm_spend_cap_usd_per_day=cap),
    )


def response(
    text: str,
    *,
    model: str = "queue-model",
    tokens_in: int = 10,
    tokens_out: int = 5,
    cost_usd: float = 0.001,
    allowance_usd: float | None = 0.0,
    billing_source: str = "balance",
    transport: str = "queue",
    finish_reason: str | None = None,
) -> LLMResponse:
    return LLMResponse(
        text=text,
        model=model,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        raw={"provider": "queue", "text": text},
        cost_usd=cost_usd,
        allowance_usd=allowance_usd,
        billing_source=billing_source,
        transport=transport,
        finish_reason=finish_reason,
    )


class QueueClient:
    """Deterministic scripted client; each call consumes one queued item."""

    def __init__(self, items: Sequence[Any], *, model: str = "queue-model", name: str = "queue") -> None:
        self.items = list(items)
        self.model = model
        self.name = name
        self.requests: list[LLMRequest] = []

    def complete_json(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if not self.items:
            raise AssertionError(f"unexpected extra call to {self.name}")
        item = self.items.pop(0)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, LLMResponse):
            return item
        if isinstance(item, str):
            return response(item, model=request.model)
        return response(json.dumps(item), model=request.model)
