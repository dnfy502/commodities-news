"""Typed LLM transport errors.

The orchestrator turns every one of these into a fallback analysis outcome
instead of letting an exception escape a cycle.  Error messages never contain
an API key: only the HTTP status, the provider's error code/message, the
``x-opencode-log-id`` and (optionally) the parsed error body are kept.
"""

from __future__ import annotations

from typing import Any, Mapping


class LLMError(Exception):
    """Base class for every provider/transport failure."""

    retryable = False

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str = "",
        log_id: str | None = None,
        retry_after: float | None = None,
        payload: Mapping[str, Any] | None = None,
        attempts: int = 0,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.log_id = log_id
        self.retry_after = retry_after
        self.payload = dict(payload) if isinstance(payload, Mapping) else None
        self.attempts = attempts

    def __str__(self) -> str:
        parts = [self.message]
        if self.status is not None:
            parts.append(f"status={self.status}")
        if self.code:
            parts.append(f"code={self.code}")
        if self.log_id:
            parts.append(f"log_id={self.log_id}")
        return "; ".join(parts)


class LLMConfigurationError(LLMError):
    """A key, base URL or model is missing or unusable before any I/O."""


class LLMBadRequestError(LLMError):
    """400/404/422 and other non-retryable client errors."""


class LLMSessionError(LLMBadRequestError):
    """Go rejected the request for a missing/invalid ``x-opencode-session``."""


class LLMAuthError(LLMError):
    """401/403: bad key, revoked key, permissions, region or billing policy."""


class LLMRateLimitError(LLMError):
    """429: budget/allowance/rate stop.  ``retry_after`` is seconds if given."""


class LLMServerError(LLMError):
    """5xx: retried once by the transport, then surfaced."""

    retryable = True


class LLMTimeoutError(LLMError):
    """The HTTP call exceeded its deadline.  Retried once by the transport."""

    retryable = True


class LLMConnectionError(LLMError):
    """Connection reset/refused.  Retried once by the transport."""

    retryable = True


class LLMProtocolError(LLMError):
    """HTTP 200 with a body that does not look like a completion."""


__all__ = [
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
]
