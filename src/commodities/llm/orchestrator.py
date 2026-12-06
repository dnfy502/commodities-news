"""Analyst -> verifier orchestration with one content retry and a safe fallback.

Two retries exist and must not be confused:

* **transport retry** — inside :mod:`commodities.llm.transports`; one retry for
  a 5xx, timeout or connection reset, never for 400/401/403/429.
* **content retry** — here; one extra analyst call when the response cannot be
  parsed, the cheap guardrails reject it, or the verifier returns ``fail``.
  This is counted in ``AnalysisOutcome.retries`` and reuses the same session id.

When the content retry also fails the outcome says ``fallback_used=True`` and
``no_clear_driver=True`` and carries no driver: the caller sends a plain move
alert instead of a guess.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from ..models import (
    AnalystDraft,
    ContextPack,
    ContractError,
    VerifierIssue,
    VerifierResult,
)
from ..providers.llm import LLMClient, LLMRequest, LLMResponse
from . import analyst as analyst_module
from . import verifier as verifier_module
from .direction import direction_conflict
from .errors import LLMError
from .prompts import PromptMessages, build_analyst_messages, build_verifier_messages
from .transports import new_session_id, plain_model
from .traces import TraceContext

FALLBACK_SUMMARY = "No supported driver was found in the context pack."
FALLBACK_UNKNOWN = "The draft did not pass verification; see the analysis audit trail."


# ---------------------------------------------------------------------------
# Accounting
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UsageTotals:
    tokens_in: int = 0
    tokens_out: int = 0
    reasoning_tokens: int = 0
    cost_usd: float = 0.0
    allowance_usd: float = 0.0
    list_cost_usd: float = 0.0
    cache_read_tokens: int = 0
    billing_source: str = ""
    transport: str = ""
    calls: int = 0

    @property
    def total_usd(self) -> float:
        """What counts against the daily cap: charged USD + Go allowance."""

        return round(float(self.cost_usd) + float(self.allowance_usd), 10)

    @property
    def prompt_tokens(self) -> int:
        return self.tokens_in

    @property
    def completion_tokens(self) -> int:
        return self.tokens_out

    def plus(self, other: "UsageTotals") -> "UsageTotals":
        billing = ",".join(sorted({value for value in (self.billing_source, other.billing_source) if value}))
        transport = ",".join(sorted({value for value in (self.transport, other.transport) if value}))
        return UsageTotals(
            tokens_in=self.tokens_in + other.tokens_in,
            tokens_out=self.tokens_out + other.tokens_out,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
            cost_usd=round(self.cost_usd + other.cost_usd, 10),
            allowance_usd=round(self.allowance_usd + other.allowance_usd, 10),
            list_cost_usd=round(self.list_cost_usd + other.list_cost_usd, 10),
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            billing_source=billing,
            transport=transport,
            calls=self.calls + other.calls,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "reasoning_tokens": self.reasoning_tokens,
            "cost_usd": self.cost_usd,
            "allowance_usd": self.allowance_usd,
            "list_cost_usd": self.list_cost_usd,
            "cache_read_tokens": self.cache_read_tokens,
            "billing_source": self.billing_source,
            "transport": self.transport,
            "calls": self.calls,
            "total_usd": self.total_usd,
        }


def _usage_from_mapping(data: Mapping[str, Any]) -> UsageTotals:
    nested = data.get("usage")
    source: Mapping[str, Any] = nested if isinstance(nested, Mapping) else data

    def first(*names: str) -> Any:
        for name in names:
            if name in source and source[name] is not None:
                return source[name]
        return None

    def as_int(value: Any) -> int:
        if isinstance(value, bool) or value is None:
            return 0
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    def as_float(value: Any) -> float:
        if isinstance(value, bool) or value is None:
            return 0.0
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0

    return UsageTotals(
        tokens_in=as_int(first("tokens_in", "prompt_tokens")),
        tokens_out=as_int(first("tokens_out", "completion_tokens")),
        reasoning_tokens=as_int(first("reasoning_tokens")),
        cost_usd=as_float(first("cost_usd", "cost")),
        allowance_usd=as_float(first("allowance_usd", "allowance")),
        list_cost_usd=as_float(first("list_cost_usd", "list_cost")),
        cache_read_tokens=as_int(first("cache_read_tokens", "cache_read")),
        billing_source=str(first("billing_source") or ""),
        transport=str(first("transport") or ""),
        calls=as_int(first("calls")) or 1,
    )


def _usage_from_record(record: Any) -> UsageTotals:
    if isinstance(record, UsageTotals):
        return record
    if isinstance(record, LLMResponse):
        return UsageTotals(
            tokens_in=int(record.tokens_in or 0),
            tokens_out=int(record.tokens_out or 0),
            reasoning_tokens=int(getattr(record, "reasoning_tokens", 0) or 0),
            cost_usd=float(record.cost_usd or 0.0),
            allowance_usd=float(record.allowance_usd or 0.0),
            list_cost_usd=float(record.list_cost_usd or 0.0),
            cache_read_tokens=int(record.cache_read_tokens or 0),
            billing_source=record.billing_source or "",
            transport=record.transport or "",
            calls=1,
        )
    if isinstance(record, AttemptRecord):
        return record.usage
    if isinstance(record, Mapping):
        return _usage_from_mapping(record)
    if isinstance(record, (int, float)) and not isinstance(record, bool):
        return UsageTotals(cost_usd=float(record), calls=1)
    # A previous AnalysisOutcome exposes its spend under ``usage``.
    if hasattr(record, "usage"):
        usage = getattr(record, "usage")
        if usage is record:
            return UsageTotals()
        return _usage_from_record(usage)
    # Last resort: an object with the same attribute names as UsageTotals.
    if hasattr(record, "cost_usd") or hasattr(record, "allowance_usd"):
        return UsageTotals(
            tokens_in=int(getattr(record, "tokens_in", 0) or 0),
            tokens_out=int(getattr(record, "tokens_out", 0) or 0),
            reasoning_tokens=int(getattr(record, "reasoning_tokens", 0) or 0),
            cost_usd=float(getattr(record, "cost_usd", 0.0) or 0.0),
            allowance_usd=float(getattr(record, "allowance_usd", 0.0) or 0.0),
            list_cost_usd=float(getattr(record, "list_cost_usd", 0.0) or 0.0),
            cache_read_tokens=int(getattr(record, "cache_read_tokens", 0) or 0),
            billing_source=str(getattr(record, "billing_source", "") or ""),
            transport=str(getattr(record, "transport", "") or ""),
            calls=int(getattr(record, "calls", 1) or 1),
        )
    return UsageTotals()


def aggregate_usage(history_usage: Iterable[Any] | Any | None) -> UsageTotals:
    """Sum prior analyses rows / usage dicts / LLMResponse objects.

    A single mapping, response or usage object is accepted as a convenience;
    otherwise every item in the iterable is aggregated.
    """

    if history_usage is None:
        return UsageTotals()
    if isinstance(
        history_usage,
        (Mapping, UsageTotals, LLMResponse, AttemptRecord, int, float),
    ):
        records: Iterable[Any] = (history_usage,)
    else:
        records = history_usage
    total = UsageTotals()
    for record in records:
        total = total.plus(_usage_from_record(record))
    return total


def check_daily_budget(
    history_usage: Iterable[Any] | None,
    cap_usd: float | None,
) -> tuple[bool, float, str]:
    """Pure pre-check.  Never reads the database.

    Spend is ``cost_usd + allowance_usd``.  On Go ``cost_usd`` is always zero,
    so a cap keyed only on cost would never fire.
    """

    spent = aggregate_usage(history_usage).total_usd
    if cap_usd is None:
        return True, spent, f"no daily LLM cap configured; ${spent:.4f} spent today"
    cap = max(0.0, float(cap_usd))
    if spent < cap:
        return True, spent, f"daily LLM spend ${spent:.4f} is under the ${cap:.4f} cap"
    return False, spent, f"daily LLM spend cap reached: ${spent:.4f} spent of ${cap:.4f}"


# ---------------------------------------------------------------------------
# Outcome types
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AttemptRecord:
    """One analyst or verifier call, successful or not, for the audit trail."""

    role: str
    attempt: int
    model: str
    request: Mapping[str, Any]
    response_text: str = ""
    response_payload: Mapping[str, Any] | None = None
    usage: UsageTotals = field(default_factory=UsageTotals)
    error: str | None = None
    request_id: str | None = None
    transport: str = ""
    latency_ms: int = 0
    finish_reason: str | None = None
    transport_attempts: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "attempt": self.attempt,
            "model": self.model,
            "transport": self.transport,
            "request": dict(self.request),
            "response_text": self.response_text,
            "response_payload": dict(self.response_payload) if self.response_payload is not None else None,
            "usage": self.usage.to_dict(),
            "error": self.error,
            "request_id": self.request_id,
            "latency_ms": self.latency_ms,
            "finish_reason": self.finish_reason,
            "transport_attempts": self.transport_attempts,
        }


@dataclass(frozen=True, slots=True)
class AnalysisOutcome:
    ok: bool
    verdict: str
    fallback_used: bool
    no_clear_driver: bool
    draft: AnalystDraft
    last_draft: AnalystDraft | None
    verifier: VerifierResult | None
    bullets: tuple[str, ...]
    retries: int
    model_analyst: str
    model_verifier: str
    session_id: str
    attempts: tuple[AttemptRecord, ...]
    usage: UsageTotals
    failure_reason: str
    warnings: tuple[str, ...]
    context_json: str
    failure_kind: str = ""
    budget_allowed: bool = True
    budget_spent_usd: float = 0.0
    budget_cap_usd: float | None = None
    budget_reason: str = ""

    @property
    def tokens_in(self) -> int:
        return self.usage.tokens_in

    @property
    def tokens_out(self) -> int:
        return self.usage.tokens_out

    @property
    def cost_usd(self) -> float:
        return self.usage.cost_usd

    @property
    def allowance_usd(self) -> float:
        return self.usage.allowance_usd

    @property
    def billing_source(self) -> str:
        return self.usage.billing_source

    @property
    def transport(self) -> str:
        return self.usage.transport

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "verdict": self.verdict,
            "fallback_used": self.fallback_used,
            "no_clear_driver": self.no_clear_driver,
            "draft": self.draft.to_dict(),
            "last_draft": self.last_draft.to_dict() if self.last_draft else None,
            "verifier": self.verifier.to_dict() if self.verifier else None,
            "bullets": list(self.bullets),
            "retries": self.retries,
            "model_analyst": self.model_analyst,
            "model_verifier": self.model_verifier,
            "session_id": self.session_id,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
            "usage": self.usage.to_dict(),
            "failure_reason": self.failure_reason,
            "failure_kind": self.failure_kind,
            "warnings": list(self.warnings),
            "context_json": self.context_json,
            "budget_allowed": self.budget_allowed,
            "budget_spent_usd": self.budget_spent_usd,
            "budget_cap_usd": self.budget_cap_usd,
            "budget_reason": self.budget_reason,
        }


# ---------------------------------------------------------------------------
# Config helpers (config.py is owned by another agent; read defensively)
# ---------------------------------------------------------------------------


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        value = obj.get(name)
    else:
        value = getattr(obj, name, None)
    return default if value is None else value


def _llm_attr(config: Any, name: str, default: Any = None) -> Any:
    return _attr(_attr(config, "llm", None), name, default)


def _model_for(config: Any, role: str, client: LLMClient) -> str:
    value = _llm_attr(config, f"model_{role}", None)
    if value:
        return str(value)
    value = _attr(_attr(config, "models", None), role, None)
    if value:
        return str(value)
    value = getattr(client, "model", None)
    return str(value) if value else f"unknown-{role}"


def _budget_cap(config: Any) -> float | None:
    value = _llm_attr(config, "daily_spend_cap_usd", None)
    if value is not None:
        return float(value)
    value = _attr(_attr(config, "limits", None), "llm_spend_cap_usd_per_day", None)
    return float(value) if value is not None else None


# ---------------------------------------------------------------------------
# Call recording
# ---------------------------------------------------------------------------


def _request_payload(
    *,
    model: str,
    messages: PromptMessages,
    temperature: float,
    max_tokens: int,
    session_id: str,
    transport: str,
) -> dict[str, Any]:
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": messages.system},
            {"role": "user", "content": messages.user},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
        "session_id": session_id,
        "transport": transport,
    }


def _call(
    client: LLMClient,
    *,
    role: str,
    attempt: int,
    model: str,
    messages: PromptMessages,
    temperature: float,
    max_tokens: int,
    session_id: str,
) -> tuple[AttemptRecord, LLMResponse | None]:
    transport_name = str(getattr(client, "name", "") or "")
    request_payload = _request_payload(
        model=model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
        session_id=session_id,
        transport=transport_name,
    )
    request = LLMRequest(
        system=messages.system,
        user=messages.user,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        session_id=session_id,
    )
    try:
        response = client.complete_json(request)
    except LLMError as exc:
        return (
            AttemptRecord(
                role=role,
                attempt=attempt,
                model=model,
                request=request_payload,
                response_payload=exc.payload,
                error=str(exc),
                request_id=exc.log_id,
                transport=transport_name,
            ),
            None,
        )
    except Exception as exc:  # noqa: BLE001 - a provider bug must not escape the cycle
        return (
            AttemptRecord(
                role=role,
                attempt=attempt,
                model=model,
                request=request_payload,
                error=f"{type(exc).__name__}: {exc}",
                transport=transport_name,
            ),
            None,
        )

    usage = _usage_from_record(response)
    if not usage.transport:
        usage = UsageTotals(
            tokens_in=usage.tokens_in,
            tokens_out=usage.tokens_out,
            reasoning_tokens=usage.reasoning_tokens,
            cost_usd=usage.cost_usd,
            allowance_usd=usage.allowance_usd,
            list_cost_usd=usage.list_cost_usd,
            cache_read_tokens=usage.cache_read_tokens,
            billing_source=usage.billing_source,
            transport=transport_name,
            calls=usage.calls,
        )
    return (
        AttemptRecord(
            role=role,
            attempt=attempt,
            model=str(getattr(response, "model", model) or model),
            request=request_payload,
            response_text=str(getattr(response, "text", "") or ""),
            response_payload=(
                dict(response.raw) if isinstance(getattr(response, "raw", None), Mapping) else None
            ),
            usage=usage,
            request_id=getattr(response, "request_id", None),
            transport=usage.transport,
            latency_ms=int(getattr(response, "latency_ms", 0) or 0),
            finish_reason=getattr(response, "finish_reason", None),
            transport_attempts=int(getattr(response, "transport_attempts", 1) or 1),
        ),
        response,
    )


def _instrument_words(config: Any, instrument: str) -> tuple[str, tuple[str, ...]]:
    """Display name and aliases for the trigger instrument, defensively read."""

    entry = _attr(_attr(config, "instruments", None), instrument, None)
    display = str(_attr(entry, "display_name", "") or "")
    raw_aliases = _attr(entry, "aliases", ()) or ()
    if isinstance(raw_aliases, str):
        aliases = (raw_aliases,)
    else:
        aliases = tuple(str(alias) for alias in raw_aliases if str(alias).strip())
    return display, aliases


def _direction_issues(
    context_pack: ContextPack,
    draft: AnalystDraft | None,
    verifier: VerifierResult,
    config: Any,
) -> list[VerifierIssue]:
    """Deterministic guard run after the verifier says ``pass``.

    The verifier model is fallible; this code check fails a passing result
    when a verified bullet, or an analyst driver claim, states the trigger
    instrument moved opposite to ``trigger.move_pct``.
    """

    trigger = context_pack.trigger
    display, aliases = _instrument_words(config, trigger.instrument)
    texts: list[str] = list(verifier.bullets)
    if draft is not None:
        texts.extend(driver.claim for driver in draft.drivers)

    issues: list[VerifierIssue] = []
    seen: set[tuple[str, str]] = set()
    for text in texts:
        conflict = direction_conflict(
            text,
            instrument=trigger.instrument,
            move_pct=trigger.move_pct,
            display_name=display,
            aliases=aliases,
        )
        if conflict is None:
            continue
        key = (conflict.text, conflict.message)
        if key in seen:
            continue
        seen.add(key)
        issues.append(VerifierIssue(claim=conflict.text, problem=conflict.message))
    return issues


def _verifier_reason(result: VerifierResult) -> str:
    if result.issues:
        first = result.issues[0]
        extra = f" (+{len(result.issues) - 1} more issue(s))" if len(result.issues) > 1 else ""
        return f"Verifier rejected the draft: {first.claim} — {first.problem}{extra}"
    return "Verifier rejected the draft without specific issues"


def _safe_draft() -> AnalystDraft:
    return AnalystDraft(
        no_clear_driver=True,
        summary=FALLBACK_SUMMARY,
        drivers=(),
        other_instruments="",
        unknowns=(FALLBACK_UNKNOWN,),
    )


def _draft_bullets(draft: AnalystDraft) -> tuple[str, ...]:
    """Citation-backed bullets built directly from a valid analyst draft.

    Used when ``llm.verifier_enabled`` is false.  The analyst claim is kept
    verbatim, but its citation ids are rendered into the bullet so the mailer's
    existing citation/number guardrails still apply without a verifier call.
    """

    bullets: list[str] = []
    for driver in draft.drivers:
        text = " ".join(str(driver.claim).split())
        if not text:
            continue
        cites = tuple(str(cite) for cite in driver.cites if str(cite).strip())
        if cites:
            text = f"{text} [{', '.join(cites)}]"
        bullets.append(text)
    return tuple(bullets)


def _trace_attempt(
    trace: TraceContext | None,
    record: AttemptRecord,
    *,
    parsed: Any = None,
    verdict_or_ops: Any = None,
    ok: bool = True,
    error: str | None = None,
) -> None:
    """Record one analyst/verifier invocation, successful or not."""

    if trace is None:
        return
    trace.record(
        agent_role=record.role,
        model=record.model,
        prompt=record.request,
        attempt=record.attempt,
        response_text=record.response_text or None,
        parsed=parsed,
        verdict_or_ops=verdict_or_ops,
        usage=record.usage,
        ok=ok,
        error=error,
        latency_ms=record.latency_ms,
    )


def _outcome(
    *,
    ok: bool,
    verdict: str,
    fallback_used: bool,
    draft: AnalystDraft,
    last_draft: AnalystDraft | None,
    verifier: VerifierResult | None,
    bullets: tuple[str, ...],
    retries: int,
    model_analyst: str,
    model_verifier: str,
    session_id: str,
    attempts: list[AttemptRecord],
    usage: UsageTotals,
    failure_reason: str,
    warnings: list[str],
    context_json: str,
    budget_allowed: bool,
    budget_spent: float,
    budget_cap: float | None,
    budget_reason: str,
    failure_kind: str = "",
) -> AnalysisOutcome:
    final_warnings = list(warnings)
    if (
        budget_allowed
        and budget_cap is not None
        and budget_spent + usage.total_usd > budget_cap
    ):
        final_warnings.append(
            "this analysis took daily LLM spend over the cap: "
            f"${budget_spent + usage.total_usd:.4f} of ${budget_cap:.4f}"
        )
    return AnalysisOutcome(
        ok=ok,
        verdict=verdict,
        fallback_used=fallback_used,
        no_clear_driver=draft.no_clear_driver if not fallback_used else True,
        draft=draft,
        last_draft=last_draft,
        verifier=verifier,
        bullets=tuple(bullets),
        retries=retries,
        model_analyst=model_analyst,
        model_verifier=model_verifier,
        session_id=session_id,
        attempts=tuple(attempts),
        usage=usage,
        failure_reason=failure_reason,
        warnings=tuple(final_warnings),
        context_json=context_json,
        failure_kind=failure_kind,
        budget_allowed=budget_allowed,
        budget_spent_usd=budget_spent,
        budget_cap_usd=budget_cap,
        budget_reason=budget_reason,
    )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def run_analysis(
    context_pack: ContextPack,
    *,
    config: Any,
    analyst_client: LLMClient,
    verifier_client: LLMClient,
    session_id: str,
    prior_usage: Iterable[Any] | None = None,
    trace: TraceContext | None = None,
) -> AnalysisOutcome:
    """Run analyst -> verifier, retry once on failure, then fall back safely.

    ``prior_usage`` is today's history (analyses rows or usage dicts) used only
    for the budget pre-check; this function never touches SQLite directly.
    ``trace`` is an optional :class:`~commodities.llm.traces.TraceContext`
    supplied by the cycle; every analyst/verifier invocation is then persisted
    to ``agent_traces`` and the redacted JSONL stream.
    """

    context_json = context_pack.to_json()
    model_analyst = _model_for(config, "analyst", analyst_client)
    model_verifier = _model_for(config, "verifier", verifier_client)
    temperature = float(_llm_attr(config, "temperature", 0.0) or 0.0)
    max_tokens = int(_llm_attr(config, "max_tokens", 2048) or 2048)
    verifier_enabled = bool(_llm_attr(config, "verifier_enabled", True))
    cap = _budget_cap(config)
    session_id = session_id or new_session_id()

    warnings: list[str] = []
    if plain_model(model_analyst) == plain_model(model_verifier):
        warnings.append(
            f"verifier uses the same model as the analyst ({model_analyst}); "
            "the cross-check is weaker than the spec intends"
        )

    allowed, spent, budget_reason = check_daily_budget(prior_usage, cap)
    if not allowed:
        draft = _safe_draft()
        return _outcome(
            ok=False,
            verdict="blocked",
            fallback_used=False,
            draft=draft,
            last_draft=None,
            verifier=None,
            bullets=(),
            retries=0,
            model_analyst=model_analyst,
            model_verifier=model_verifier,
            session_id=session_id,
            attempts=[],
            usage=UsageTotals(),
            failure_reason=budget_reason,
            warnings=warnings,
            context_json=context_json,
            budget_allowed=False,
            budget_spent=spent,
            budget_cap=cap,
            budget_reason=budget_reason,
            failure_kind="budget_blocked",
        )

    attempts: list[AttemptRecord] = []
    usage = UsageTotals()
    retries = 0
    last_draft: AnalystDraft | None = None
    last_verifier: VerifierResult | None = None
    retry_issues: list[VerifierIssue | str] | None = None
    failure_reason = ""
    failure_kind = ""

    for attempt in (1, 2):
        messages = build_analyst_messages(
            context_pack, retry_issues=retry_issues if attempt == 2 else None
        )
        record, _ = _call(
            analyst_client,
            role="analyst",
            attempt=attempt,
            model=model_analyst,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            session_id=session_id,
        )
        attempts.append(record)
        usage = usage.plus(record.usage)

        if record.error is not None:
            # Transport/config/auth failures are already retried once inside
            # the client and are deliberately *not* charged against the
            # content retry.  They must never become a "no driver" alert.
            _trace_attempt(
                trace,
                record,
                verdict_or_ops="provider_error",
                ok=False,
                error=record.error,
            )
            failure_kind = "provider_error"
            failure_reason = f"Analyst call failed: {record.error}"
            break

        if record.finish_reason in ("length", "max_tokens"):
            failure_kind = "parse_error"
            failure_reason = f"Analyst response was truncated (finish_reason={record.finish_reason})"
            _trace_attempt(
                trace,
                record,
                verdict_or_ops="truncated",
                ok=False,
                error=failure_reason,
            )
            if attempt == 1:
                retries = 1
                retry_issues = [failure_reason]
                continue
            break

        try:
            draft = analyst_module.parse_analyst(record.response_text, context_pack)
        except ContractError as exc:
            failure_kind = "parse_error"
            failure_reason = f"Analyst response failed parsing: {exc}"
            _trace_attempt(
                trace,
                record,
                verdict_or_ops="parse_error",
                ok=False,
                error=str(exc),
            )
            if attempt == 1:
                retries = 1
                retry_issues = [failure_reason]
                continue
            break

        _trace_attempt(
            trace,
            record,
            parsed=draft.to_dict(),
            verdict_or_ops="draft",
            ok=True,
        )
        last_draft = draft

        if not verifier_enabled:
            # Agent 3 is disabled: the valid analyst draft passes straight
            # through.  The skipped verifier is still traced (0 tokens, 0
            # cost) so an A/B evaluation can see it never ran.
            if trace is not None:
                trace.record(
                    agent_role="verifier",
                    model=model_verifier,
                    prompt={"verifier_enabled": False},
                    attempt=attempt,
                    parsed=None,
                    verdict_or_ops="skipped_disabled",
                    usage=None,
                    ok=True,
                )
            guard_issues = _direction_issues(
                context_pack,
                draft,
                VerifierResult(verdict="pass", issues=(), bullets=()),
                config,
            )
            if guard_issues:
                verifier = VerifierResult(
                    verdict="fail",
                    issues=tuple(guard_issues),
                    bullets=(),
                )
                last_verifier = verifier
                failure_kind = "verifier_rejected"
                failure_reason = _verifier_reason(verifier)
                if attempt == 1:
                    retries = 1
                    retry_issues = list(verifier.issues) or [failure_reason]
                    continue
                break
            return _outcome(
                ok=True,
                verdict="pass",
                fallback_used=False,
                draft=draft,
                last_draft=draft,
                verifier=None,
                bullets=_draft_bullets(draft),
                retries=retries,
                model_analyst=model_analyst,
                model_verifier=model_verifier,
                session_id=session_id,
                attempts=attempts,
                usage=usage,
                failure_reason="",
                warnings=warnings,
                context_json=context_json,
                budget_allowed=True,
                budget_spent=spent,
                budget_cap=cap,
                budget_reason=budget_reason,
            )

        verifier_messages = build_verifier_messages(context_pack, draft)
        verifier_record, _ = _call(
            verifier_client,
            role="verifier",
            attempt=attempt,
            model=model_verifier,
            messages=verifier_messages,
            temperature=temperature,
            max_tokens=max_tokens,
            session_id=session_id,
        )
        attempts.append(verifier_record)
        usage = usage.plus(verifier_record.usage)

        if verifier_record.error is not None:
            _trace_attempt(
                trace,
                verifier_record,
                verdict_or_ops="provider_error",
                ok=False,
                error=verifier_record.error,
            )
            failure_kind = "provider_error"
            failure_reason = f"Verifier call failed: {verifier_record.error}"
            break

        if verifier_record.finish_reason in ("length", "max_tokens"):
            failure_kind = "parse_error"
            failure_reason = f"Verifier response was truncated (finish_reason={verifier_record.finish_reason})"
            _trace_attempt(
                trace,
                verifier_record,
                verdict_or_ops="truncated",
                ok=False,
                error=failure_reason,
            )
            if attempt == 1:
                retries = 1
                retry_issues = [failure_reason]
                continue
            break

        try:
            verifier = verifier_module.parse_verifier(
                verifier_record.response_text, context_pack
            )
        except ContractError as exc:
            failure_kind = "parse_error"
            failure_reason = f"Verifier response failed parsing: {exc}"
            _trace_attempt(
                trace,
                verifier_record,
                verdict_or_ops="parse_error",
                ok=False,
                error=str(exc),
            )
            if attempt == 1:
                retries = 1
                retry_issues = [failure_reason]
                continue
            break

        if verifier.verdict == "pass":
            guard_issues = _direction_issues(context_pack, draft, verifier, config)
            if guard_issues:
                verifier = VerifierResult(
                    verdict="fail",
                    issues=tuple(verifier.issues) + tuple(guard_issues),
                    bullets=verifier.bullets,
                )
                _trace_attempt(
                    trace,
                    verifier_record,
                    parsed=verifier.to_dict(),
                    verdict_or_ops="guard_fail",
                    ok=True,
                )
            else:
                _trace_attempt(
                    trace,
                    verifier_record,
                    parsed=verifier.to_dict(),
                    verdict_or_ops=verifier.verdict,
                    ok=True,
                )
        else:
            _trace_attempt(
                trace,
                verifier_record,
                parsed=verifier.to_dict(),
                verdict_or_ops=verifier.verdict,
                ok=True,
            )
        last_verifier = verifier
        if verifier.verdict == "pass":
            return _outcome(
                ok=True,
                verdict="pass",
                fallback_used=False,
                draft=draft,
                last_draft=draft,
                verifier=verifier,
                bullets=verifier.bullets,
                retries=retries,
                model_analyst=model_analyst,
                model_verifier=model_verifier,
                session_id=session_id,
                attempts=attempts,
                usage=usage,
                failure_reason="",
                warnings=warnings,
                context_json=context_json,
                budget_allowed=True,
                budget_spent=spent,
                budget_cap=cap,
                budget_reason=budget_reason,
            )

        failure_kind = "verifier_rejected"
        failure_reason = _verifier_reason(verifier)
        if attempt == 1:
            retries = 1
            retry_issues = list(verifier.issues) or [failure_reason]
            continue
        break

    bullets = last_verifier.bullets if last_verifier is not None else ()
    return _outcome(
        ok=False,
        verdict="fail",
        fallback_used=True,
        draft=_safe_draft(),
        last_draft=last_draft,
        verifier=last_verifier,
        bullets=bullets,
        retries=retries,
        model_analyst=model_analyst,
        model_verifier=model_verifier,
        session_id=session_id,
        attempts=attempts,
        usage=usage,
        failure_reason=failure_reason or "analysis failed without a specific reason",
        warnings=warnings,
        context_json=context_json,
        failure_kind=failure_kind or "unknown_error",
        budget_allowed=True,
        budget_spent=spent,
        budget_cap=cap,
        budget_reason=budget_reason,
    )


__all__ = [
    "AnalysisOutcome",
    "AttemptRecord",
    "UsageTotals",
    "aggregate_usage",
    "check_daily_budget",
    "run_analysis",
]
