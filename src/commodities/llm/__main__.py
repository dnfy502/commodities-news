"""``python -m commodities.llm`` — offline selftest and one-call live check.

``--selftest`` is the acceptance command for build-order step 5.  It runs the
pass, content-retry and fallback paths against the deterministic stub and a
fixture context pack.  No key, network, database or email is touched.

``--live-check`` spends a few tokens once when ``OPENCODE_API_KEY`` is set.  It
prints accounting fields only, never the key and never the assistant text.
Without a key it prints ``skipped: no key`` and exits 0, so the morning script
does not fail merely because the environment is not provisioned.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ..models import ContextPack
from ..providers.llm import LLMRequest, LLMResponse, StubLLM
from .errors import LLMError
from .orchestrator import AnalysisOutcome, run_analysis
from .transports import DEFAULT_MODEL, OpenCodeClient, new_session_id


def _fixture_path() -> Path:
    candidates = (
        Path.cwd() / "fixtures" / "llm" / "context_pack.json",
        Path(__file__).resolve().parents[3] / "fixtures" / "llm" / "context_pack.json",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "fixtures/llm/context_pack.json not found; run from the repository root"
    )


def _selftest_config() -> SimpleNamespace:
    return SimpleNamespace(
        llm=SimpleNamespace(
            model_analyst="stub-analyst",
            model_verifier="stub-verifier",
            temperature=0,
            max_tokens=1024,
            daily_spend_cap_usd=1.0,
        ),
        models=SimpleNamespace(analyst="stub-analyst", verifier="stub-verifier"),
        limits=SimpleNamespace(llm_spend_cap_usd_per_day=1.0),
    )


class _ScriptedVerifier:
    """First verifier call fails (or every call fails), then defer to the stub."""

    name = "stub-verifier"

    def __init__(self, *, always_fail: bool = False) -> None:
        self.always_fail = always_fail
        self.calls = 0
        self._stub = StubLLM(model="stub-verifier")

    def complete_json(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        if self.always_fail or self.calls == 1:
            payload = {
                "verdict": "fail",
                "issues": [
                    {
                        "claim": "The headline explains the move.",
                        "problem": "The cited item was published after the move started, so cause is unproven.",
                    }
                ],
                "bullets": ["The pack contains a headline that may be a consequence, not a cause [H1]."],
            }
            text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            return LLMResponse(
                text=text,
                model=request.model,
                tokens_in=max(1, len(request.user) // 4),
                tokens_out=max(1, len(text) // 4),
                raw={"provider": "stub", "scripted": "verifier-fail"},
                transport="stub",
            )
        return self._stub.complete_json(request)


def _check(name: str, outcome: AnalysisOutcome) -> tuple[dict[str, Any], bool]:
    passed = False
    if name == "pass":
        passed = outcome.ok and outcome.verdict == "pass" and outcome.retries == 0 and not outcome.fallback_used
    elif name == "retry":
        passed = outcome.ok and outcome.verdict == "pass" and outcome.retries == 1 and not outcome.fallback_used
    elif name == "fallback":
        passed = (
            outcome.fallback_used
            and outcome.no_clear_driver
            and outcome.draft.drivers == ()
            and outcome.retries == 1
            and bool(outcome.bullets)
        )
    payload = outcome.to_dict()
    payload["selftest_ok"] = passed
    return payload, passed


def selftest() -> int:
    path = _fixture_path()
    pack = ContextPack.from_json(path.read_text(encoding="utf-8"))
    config = _selftest_config()

    scenarios: dict[str, Any] = {}
    results: dict[str, bool] = {}

    pass_outcome = run_analysis(
        pack,
        config=config,
        analyst_client=StubLLM(model="stub-analyst"),
        verifier_client=StubLLM(model="stub-verifier"),
        session_id=new_session_id(),
    )
    scenarios["pass"], results["pass"] = _check("pass", pass_outcome)

    retry_outcome = run_analysis(
        pack,
        config=config,
        analyst_client=StubLLM(model="stub-analyst"),
        verifier_client=_ScriptedVerifier(always_fail=False),
        session_id=new_session_id(),
    )
    scenarios["retry"], results["retry"] = _check("retry", retry_outcome)

    fallback_outcome = run_analysis(
        pack,
        config=config,
        analyst_client=StubLLM(model="stub-analyst"),
        verifier_client=_ScriptedVerifier(always_fail=True),
        session_id=new_session_id(),
    )
    scenarios["fallback"], results["fallback"] = _check("fallback", fallback_outcome)

    ok = all(results.values())
    payload = {
        "ok": ok,
        "command": "python -m commodities.llm --selftest",
        "fixture": str(path),
        "network": False,
        "scenarios": scenarios,
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0 if ok else 1


def live_check() -> int:
    if not os.environ.get("OPENCODE_API_KEY", "").strip():
        print("skipped: no key")
        return 0

    plan = os.environ.get("COMMODITIES_LLM_PLAN") or os.environ.get("OPENCODE_PLAN") or "go"
    model = os.environ.get("COMMODITIES_LLM_MODEL") or DEFAULT_MODEL
    client = OpenCodeClient(plan=plan, model=model, max_tokens=64, timeout_seconds=120)
    request = LLMRequest(
        system='Return JSON only: {"ok": true, "echo": <the user text>}',
        user="ping",
        model=model,
        temperature=0,
        max_tokens=64,
        session_id=new_session_id(),
    )
    try:
        response = client.complete_json(request)
    except LLMError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "model": model,
                    "plan": plan,
                    "error": str(exc),
                    "status": exc.status,
                    "code": exc.code,
                    "log_id": exc.log_id,
                },
                ensure_ascii=False,
            )
        )
        return 1

    print(
        json.dumps(
            {
                "ok": True,
                "model": response.model,
                "plan": plan,
                "tokens_in": response.tokens_in,
                "tokens_out": response.tokens_out,
                "cost_usd": response.cost_usd,
                "allowance_usd": response.allowance_usd,
                "billing_source": response.billing_source,
                "transport": response.transport,
                "request_id": response.request_id,
                "finish_reason": response.finish_reason,
                "text_length": len(response.text),
            },
            ensure_ascii=False,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m commodities.llm",
        description="Offline analyst/verifier selftest and one-call OpenCode live check.",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--selftest",
        action="store_true",
        help="run pass/retry/fallback paths against the deterministic stub (no network)",
    )
    group.add_argument(
        "--live-check",
        action="store_true",
        help="one minimal real OpenCode call if OPENCODE_API_KEY is set",
    )
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    return live_check()


if __name__ == "__main__":
    raise SystemExit(main())
