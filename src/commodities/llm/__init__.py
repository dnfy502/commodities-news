"""LLM layer: prompts, transports, parsing, orchestration and accounting.

Public surface used by ``jobs/cycle.py`` and the replay command::

    from commodities.llm import run_analysis, check_daily_budget

    outcome = run_analysis(
        pack,
        config=config,
        analyst_client=analyst,
        verifier_client=verifier,
        session_id=session_id,
        prior_usage=today_rows,
    )

Nothing in this package reads the database, the wall clock or a secret store
except :class:`OpenCodeClient`, which reads only its configured key variable,
and :mod:`commodities.llm.traces`, which only writes the optional
``agent_traces`` audit sink supplied by the caller.
"""

from __future__ import annotations

from .analyst import context_ids, parse_analyst
from .direction import DirectionConflict, direction_conflict
from .errors import (
    LLMAuthError,
    LLMBadRequestError,
    LLMConfigurationError,
    LLMConnectionError,
    LLMError,
    LLMProtocolError,
    LLMRateLimitError,
    LLMServerError,
    LLMSessionError,
    LLMTimeoutError,
)
from .orchestrator import (
    AnalysisOutcome,
    AttemptRecord,
    UsageTotals,
    aggregate_usage,
    check_daily_budget,
    run_analysis,
)
from .prompts import (
    ANALYST_SCHEMA_REMINDER,
    ANALYST_SYSTEM_PROMPT,
    VERIFIER_SCHEMA_REMINDER,
    VERIFIER_SYSTEM_PROMPT,
    PromptMessages,
    build_analyst_messages,
    build_verifier_messages,
)
from .transports import (
    AnthropicClient,
    HttpRequest,
    HttpResponse,
    OpenAICompatClient,
    OpenCodeClient,
    StubLLM,
    StubLLMTransport,
    anthropic_messages_url,
    build_llm_clients,
    compat_chat_url,
    new_session_id,
    normalise_plan,
    opencode_chat_url,
    plain_model,
    urllib_transport,
)
from .traces import TraceContext, record_agent_trace
from .verifier import parse_verifier

__all__ = [
    "ANALYST_SCHEMA_REMINDER",
    "ANALYST_SYSTEM_PROMPT",
    "AnalysisOutcome",
    "AnthropicClient",
    "AttemptRecord",
    "DirectionConflict",
    "HttpRequest",
    "HttpResponse",
    "LLMAuthError",
    "LLMBadRequestError",
    "LLMConfigurationError",
    "LLMConnectionError",
    "LLMError",
    "LLMProtocolError",
    "LLMRateLimitError",
    "LLMServerError",
    "LLMSessionError",
    "LLMTimeoutError",
    "OpenAICompatClient",
    "OpenCodeClient",
    "PromptMessages",
    "StubLLM",
    "StubLLMTransport",
    "TraceContext",
    "UsageTotals",
    "VERIFIER_SCHEMA_REMINDER",
    "VERIFIER_SYSTEM_PROMPT",
    "aggregate_usage",
    "anthropic_messages_url",
    "build_analyst_messages",
    "build_llm_clients",
    "build_verifier_messages",
    "check_daily_budget",
    "compat_chat_url",
    "context_ids",
    "direction_conflict",
    "new_session_id",
    "normalise_plan",
    "opencode_chat_url",
    "parse_analyst",
    "parse_verifier",
    "plain_model",
    "record_agent_trace",
    "run_analysis",
    "urllib_transport",
]
