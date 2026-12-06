"""Persistent agent invocation tracing.

Every analyst/verifier (and, from Stage 3, memory-updater) call is written to
the ``agent_traces`` table and optionally appended to
``<log_dir>/agent_traces.jsonl``.  The database row is the queryable audit
trail; the JSONL file is the append-only, secret-redacted stream an operator
can tail or ship without opening SQLite.

Tracing is deliberately fail-soft: a trace failure must never abort an
analysis or a cycle.  Both sinks are best-effort and return ``None``/``False``
instead of raising.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from .. import secrets
from ..timeutil import resolve_now, to_utc_iso

TRACE_FILENAME = "agent_traces.jsonl"
AGENT_ROLES = ("memory_updater", "analyst", "verifier")


def _json_text(value: Any) -> str | None:
    """Serialise a prompt/parsed payload deterministically, or pass text through."""

    if value is None:
        return None
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return json.dumps({"_unserialisable": repr(value)}, ensure_ascii=False)


def _normalise_prompt(prompt: Any) -> Any:
    """Turn prompt messages into a plain JSON-ready object."""

    if prompt is None:
        return {}
    if hasattr(prompt, "system") and hasattr(prompt, "user"):
        return {
            "messages": [
                {"role": "system", "content": str(getattr(prompt, "system", ""))},
                {"role": "user", "content": str(getattr(prompt, "user", ""))},
            ]
        }
    if isinstance(prompt, Mapping):
        return dict(prompt)
    return prompt


def _usage_values(usage: Any) -> tuple[int, int, int, float]:
    """Extract (input, output, reasoning, budget cost) from a usage object."""

    if usage is None:
        return 0, 0, 0, 0.0
    if not isinstance(usage, Mapping) and not any(
        hasattr(usage, name)
        for name in ("tokens_in", "input_tokens", "cost_usd", "allowance_usd")
    ):
        return 0, 0, 0, 0.0

    def get(*names: str, default: Any = 0) -> Any:
        for name in names:
            if isinstance(usage, Mapping):
                if name in usage and usage[name] is not None:
                    return usage[name]
            elif hasattr(usage, name):
                value = getattr(usage, name)
                if value is not None:
                    return value
        return default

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

    tokens_in = as_int(get("tokens_in", "input_tokens"))
    tokens_out = as_int(get("tokens_out", "output_tokens"))
    reasoning = as_int(get("reasoning_tokens"))
    # ``cost_usd`` on a trace is budget-relevant spend: charged cost plus the
    # Go allowance, mirroring analyses/schema accounting.  ``memory_updater``
    # rows therefore roll straight into the daily cap.
    cost = as_float(get("cost_usd")) + as_float(get("allowance_usd"))
    return tokens_in, tokens_out, reasoning, cost


def record_agent_trace(
    conn: sqlite3.Connection | None,
    *,
    agent_role: str,
    model: str,
    prompt: Any = None,
    attempt: int = 1,
    response_text: str | None = None,
    parsed: Any = None,
    verdict_or_ops: Any = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    reasoning_tokens: int = 0,
    cost_usd: float = 0.0,
    latency_ms: int = 0,
    ok: bool = True,
    error: str | None = None,
    cycle_run_id: int | None = None,
    trigger_id: int | None = None,
    instrument: str | None = None,
    log_dir: str | Path | None = None,
    now: datetime | None = None,
) -> int | None:
    """Persist one agent invocation to SQLite and, optionally, JSONL.

    ``prompt`` may be a :class:`commodities.llm.prompts.PromptMessages`, the
    request mapping built by the orchestrator, or any JSON-serialisable object.
    ``parsed`` and ``verdict_or_ops`` accept objects or pre-encoded JSON text.

    Returns the inserted ``agent_traces.id`` when SQLite succeeded, otherwise
    ``None``.  A JSONL write failure is swallowed: tracing never crashes a run.
    """

    if agent_role not in AGENT_ROLES:
        raise ValueError(f"invalid agent_role {agent_role!r}")

    stamp = to_utc_iso(resolve_now(now))
    prompt_obj = _normalise_prompt(prompt)
    prompt_json = _json_text(prompt_obj) or "{}"
    parsed_json = _json_text(parsed)
    verdict_text = _json_text(verdict_or_ops)
    text = None if response_text is None else str(response_text)

    trace_id: int | None = None
    if conn is not None:
        try:
            cursor = conn.execute(
                """
                INSERT INTO agent_traces (
                    ts_utc, cycle_run_id, agent_role, trigger_id, instrument,
                    model, attempt, prompt_json, response_text, parsed_json,
                    verdict_or_ops, input_tokens, output_tokens, reasoning_tokens,
                    cost_usd, latency_ms, ok, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    stamp,
                    cycle_run_id,
                    agent_role,
                    trigger_id,
                    instrument,
                    str(model or ""),
                    max(1, int(attempt)),
                    prompt_json,
                    text,
                    parsed_json,
                    verdict_text,
                    max(0, int(input_tokens)),
                    max(0, int(output_tokens)),
                    max(0, int(reasoning_tokens)),
                    float(cost_usd),
                    max(0, int(latency_ms)),
                    1 if ok else 0,
                    error,
                ),
            )
            conn.commit()
            trace_id = int(cursor.lastrowid)
        except sqlite3.Error:
            # The audit trail is important but never worth losing an alert for.
            # Do not roll back here: a trace failure must not discard a caller's
            # unrelated in-flight transaction.
            pass

    if log_dir is not None:
        record = {
            "id": trace_id,
            "ts_utc": stamp,
            "cycle_run_id": cycle_run_id,
            "agent_role": agent_role,
            "trigger_id": trigger_id,
            "instrument": instrument,
            "model": str(model or ""),
            "attempt": max(1, int(attempt)),
            "prompt": prompt_obj,
            "response_text": text,
            "parsed": parsed,
            "verdict_or_ops": verdict_or_ops,
            "input_tokens": max(0, int(input_tokens)),
            "output_tokens": max(0, int(output_tokens)),
            "reasoning_tokens": max(0, int(reasoning_tokens)),
            "cost_usd": float(cost_usd),
            "latency_ms": max(0, int(latency_ms)),
            "ok": bool(ok),
            "error": error,
        }
        try:
            line = secrets.redact(
                json.dumps(record, ensure_ascii=False, sort_keys=True, default=str)
            )
            path = Path(log_dir).expanduser()
            path.mkdir(parents=True, exist_ok=True)
            with (path / TRACE_FILENAME).open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except (OSError, TypeError, ValueError):
            pass

    return trace_id


@dataclass(frozen=True, slots=True)
class TraceContext:
    """The cycle-scoped coordinates attached to every agent trace.

    ``run_analysis`` is SQLite-free; the cycle passes one of these so the
    orchestrator can record traces without importing database helpers or
    losing the trigger/run attribution.
    """

    conn: sqlite3.Connection | None = None
    log_dir: str | Path | None = None
    cycle_run_id: int | None = None
    trigger_id: int | None = None
    instrument: str | None = None
    now: datetime | None = None

    def record(
        self,
        *,
        agent_role: str,
        model: str,
        prompt: Any = None,
        attempt: int = 1,
        response_text: str | None = None,
        parsed: Any = None,
        verdict_or_ops: Any = None,
        usage: Any = None,
        ok: bool = True,
        error: str | None = None,
        latency_ms: int = 0,
    ) -> int | None:
        input_tokens, output_tokens, reasoning_tokens, cost = _usage_values(usage)
        return record_agent_trace(
            self.conn,
            agent_role=agent_role,
            model=model,
            prompt=prompt,
            attempt=attempt,
            response_text=response_text,
            parsed=parsed,
            verdict_or_ops=verdict_or_ops,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            reasoning_tokens=reasoning_tokens,
            cost_usd=cost,
            latency_ms=latency_ms,
            ok=ok,
            error=error,
            cycle_run_id=self.cycle_run_id,
            trigger_id=self.trigger_id,
            instrument=self.instrument,
            log_dir=self.log_dir,
            now=self.now,
        )


__all__ = ["AGENT_ROLES", "TRACE_FILENAME", "TraceContext", "record_agent_trace"]
