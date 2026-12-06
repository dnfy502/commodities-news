"""HTTP transports for the analyst and verifier.

The primary path is OpenCode's OpenAI-compatible Chat Completions endpoint.
Two plan prefixes exist and they are easy to confuse:

* Go      ``https://opencode.ai/inference/go/openai/v1/chat/completions``
* PAYG    ``https://opencode.ai/inference/openai/v1/chat/completions``

Go requires ``x-opencode-session: ses_<ulid>``; one id per analysis is reused
by the analyst call, the verifier call and the content retry.  The transport
retries a 5xx, a timeout or a connection reset **once** and never retries
400/401/403/429.  That is separate from the orchestrator's single *content*
retry.

Only the standard library is used.  Tests inject a fake ``transport`` and a
fake ``clock``/``sleep`` so no socket is ever opened.
"""

from __future__ import annotations

import json
import os
import random
import secrets
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Mapping

from ..providers.llm import LLMClient, LLMRequest, LLMResponse, StubLLM
from ..secrets import redact as _redact_secret
from .errors import (
    LLMAuthError,
    LLMBadRequestError,
    LLMConfigurationError,
    LLMConnectionError,
    LLMProtocolError,
    LLMRateLimitError,
    LLMServerError,
    LLMSessionError,
    LLMTimeoutError,
)

DEFAULT_MODEL = "deepseek-v4.1-flash"
DEFAULT_USER_AGENT = "commodities-news/0.1"
GO_CHAT_URL = "https://opencode.ai/inference/go/openai/v1/chat/completions"
PAYG_CHAT_URL = "https://opencode.ai/inference/openai/v1/chat/completions"
ANTHROPIC_VERSION = "2023-06-01"

#: Offline deterministic transport; the memory-updater docs use this spelling.
StubLLMTransport = StubLLM

_ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_MODEL_PREFIXES = ("opencode-go/", "opencode/")


# ---------------------------------------------------------------------------
# Small HTTP value objects and the default urllib transport
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HttpRequest:
    method: str
    url: str
    headers: Mapping[str, str]
    body: bytes
    timeout: float


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes

    def header(self, name: str) -> str | None:
        wanted = name.lower()
        for key, value in self.headers.items():
            if key.lower() == wanted:
                return value
        return None

    def json(self) -> dict[str, Any]:
        text = self.body.decode("utf-8", "replace")
        if not text.strip():
            return {}
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            return {}
        return value if isinstance(value, dict) else {}


HttpTransport = Callable[[HttpRequest], HttpResponse]


def urllib_transport(request: HttpRequest) -> HttpResponse:
    """The only function in this package that opens a socket."""

    http_request = urllib.request.Request(
        request.url,
        data=request.body,
        headers=dict(request.headers),
        method=request.method,
    )
    try:
        with urllib.request.urlopen(http_request, timeout=request.timeout) as response:
            headers = {key.lower(): value for key, value in response.headers.items()}
            return HttpResponse(status=int(response.status), headers=headers, body=response.read())
    except urllib.error.HTTPError as exc:
        body = exc.read() if exc.fp is not None else b""
        headers = {key.lower(): value for key, value in (exc.headers or {}).items()}
        return HttpResponse(status=int(exc.code), headers=headers, body=body)
    except (TimeoutError, socket.timeout) as exc:
        raise TimeoutError(str(exc) or "request timed out") from exc
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise TimeoutError(str(reason) or "request timed out") from exc
        raise ConnectionError(str(reason) or "connection failed") from exc


# ---------------------------------------------------------------------------
# Session ids, model names, URLs
# ---------------------------------------------------------------------------


def new_session_id() -> str:
    """Return ``ses_`` + a 26-character Crockford-base32 ULID."""

    timestamp = int(time.time() * 1000) & ((1 << 48) - 1)
    value = (timestamp << 80) | secrets.randbits(80)
    chars: list[str] = []
    for _ in range(26):
        chars.append(_ULID_ALPHABET[value & 0x1F])
        value >>= 5
    return "ses_" + "".join(reversed(chars))


def is_session_id(value: str) -> bool:
    return value.startswith("ses_") and len(value) > 4


def plain_model(model: str) -> str:
    """Strip an OpenCode namespace prefix; the HTTP body wants the plain id."""

    value = (model or "").strip()
    for prefix in _MODEL_PREFIXES:
        if value.startswith(prefix):
            return value[len(prefix) :]
    return value


def normalise_plan(plan: str) -> str:
    value = (plan or "").strip().lower()
    if value in ("go", "opencode_go", "opencode-go"):
        return "go"
    if value in ("payg", "pay-as-you-go", "console", "opencode", "opencode_payg", "opencode-payg"):
        return "payg"
    raise LLMConfigurationError(f"unknown OpenCode plan {plan!r}; use 'go' or 'payg'")


def opencode_chat_url(plan: str, base_url: str | None = None) -> str:
    """Resolve the chat-completions URL for a plan or an explicit base URL."""

    if base_url:
        base = base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        if base.endswith("/openai/v1"):
            return base + "/chat/completions"
        if base.endswith("/inference/go/v1") or base.endswith("/inference/v1"):
            # ``/go/v1`` is the models-list base, not a chat base.  Do not
            # produce the known-wrong ``/go/v1/chat/completions`` path.
            return base[: -len("/v1")] + "/openai/v1/chat/completions"
        if base.endswith("/inference") or base.endswith("/inference/go"):
            return base + "/openai/v1/chat/completions"
        # An OpenAI-style base (``.../openai/v1``) or a plan root.
        if base.endswith("/v1"):
            return base + "/chat/completions"
        return base + "/openai/v1/chat/completions"
    return GO_CHAT_URL if normalise_plan(plan) == "go" else PAYG_CHAT_URL


def compat_chat_url(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise LLMConfigurationError("openai_compatible base_url is required")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def anthropic_messages_url(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise LLMConfigurationError("anthropic base_url is required")
    if base.endswith("/v1/messages") or base.endswith("/messages"):
        return base
    if base.endswith("/v1"):
        return base + "/messages"
    return base + "/v1/messages"


# ---------------------------------------------------------------------------
# Error parsing
# ---------------------------------------------------------------------------


def _maybe_json(text: str) -> dict[str, Any]:
    if not text.strip():
        return {}
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _error_fields(payload: Mapping[str, Any], raw_text: str) -> tuple[str, str]:
    error = payload.get("error")
    if isinstance(error, Mapping):
        code = error.get("type") or error.get("code") or ""
        message = error.get("message") or ""
    else:
        code = payload.get("type") or payload.get("code") or ""
        message = payload.get("message") or ""
    if not message:
        message = raw_text.strip()[:500] or "no response body"
    return str(code), str(message)


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    raw = value.strip()
    try:
        seconds = float(raw)
    except ValueError:
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, seconds)


def error_for_response(response: HttpResponse, *, transport: str, attempts: int = 1) -> LLMError:
    """Map one HTTP response to a typed error (never contains the key)."""

    raw_text = response.body.decode("utf-8", "replace")
    payload = _maybe_json(raw_text)
    code, message = _error_fields(payload, raw_text)
    # Never let a provider echo a key back into a log or an email.
    message = _redact_secret(message)
    log_id = response.header("x-opencode-log-id")
    retry_after = _parse_retry_after(response.header("retry-after"))
    common = {
        "status": response.status,
        "code": code,
        "log_id": log_id,
        "retry_after": retry_after,
        "payload": payload or None,
        "attempts": attempts,
    }
    if response.status == 400 and (
        code == "MissingSessionID" or "missingsessionid" in raw_text.lower()
    ):
        return LLMSessionError(
            "OpenCode rejected the request: x-opencode-session is missing or invalid",
            **common,
        )
    if response.status in (401, 403):
        return LLMAuthError(f"{transport} auth/permission error: {message}", **common)
    if response.status == 429:
        suffix = f"; retry after {retry_after:g}s" if retry_after is not None else ""
        return LLMRateLimitError(f"{transport} rate/budget limit: {message}{suffix}", **common)
    if 500 <= response.status <= 599:
        return LLMServerError(f"{transport} server error: {message}", **common)
    if 400 <= response.status <= 499:
        return LLMBadRequestError(f"{transport} rejected the request: {message}", **common)
    return LLMProtocolError(f"{transport} returned unexpected HTTP {response.status}: {message}", **common)


# ---------------------------------------------------------------------------
# Retry (transport only; separate from the content retry)
# ---------------------------------------------------------------------------


def _backoff(attempt: int, jitter: Callable[[], float] | None) -> float:
    extra = jitter() if jitter is not None else random.random()
    return min(10.0, 2.0 * attempt + max(0.0, float(extra)))


def _send_with_retry(
    *,
    transport: HttpTransport,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    jitter: Callable[[], float] | None,
    max_retries: int,
    request: HttpRequest,
) -> tuple[HttpResponse, int, int]:
    """Send once, retrying only 5xx and timeout/connection failures."""

    attempts = 0
    while True:
        attempts += 1
        started = clock()
        try:
            response = transport(request)
        except LLMTimeoutError as exc:
            exc.attempts = attempts
            if attempts <= max_retries:
                sleep(_backoff(attempts, jitter))
                continue
            raise
        except (TimeoutError, socket.timeout) as exc:
            error = LLMTimeoutError(
                _redact_secret(f"request timed out after {request.timeout:g}s: {exc}"),
                attempts=attempts,
            )
            if attempts <= max_retries:
                sleep(_backoff(attempts, jitter))
                continue
            raise error from exc
        except LLMConnectionError as exc:
            exc.attempts = attempts
            if attempts <= max_retries:
                sleep(_backoff(attempts, jitter))
                continue
            raise
        except (ConnectionError, OSError) as exc:
            error = LLMConnectionError(
                _redact_secret(f"connection failed: {exc}"), attempts=attempts
            )
            if attempts <= max_retries:
                sleep(_backoff(attempts, jitter))
                continue
            raise error from exc
        elapsed_ms = int(round(max(0.0, clock() - started) * 1000))
        if 500 <= response.status <= 599 and attempts <= max_retries:
            sleep(_backoff(attempts, jitter))
            continue
        return response, elapsed_ms, attempts


# ---------------------------------------------------------------------------
# Usage extraction
# ---------------------------------------------------------------------------


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _integer(value: Any) -> int:
    number = _number(value)
    return int(number) if number is not None else 0


def _content_text(message: Mapping[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "".join(parts)
    if content is None:
        return ""
    return str(content)


def parse_openai_completion(
    payload: Mapping[str, Any],
    *,
    model: str,
    transport: str,
    request_id: str | None,
    latency_ms: int,
    attempts: int,
) -> LLMResponse:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LLMProtocolError(
            f"{transport} returned no choices; raw keys: {', '.join(sorted(payload)) or 'none'}"
        )
    first = choices[0]
    if not isinstance(first, Mapping):
        raise LLMProtocolError(f"{transport} choice is not an object")
    message = first.get("message")
    if not isinstance(message, Mapping):
        raise LLMProtocolError(f"{transport} choice has no message object")

    usage = payload.get("usage")
    usage = usage if isinstance(usage, Mapping) else {}
    opencode = usage.get("opencode")
    opencode = opencode if isinstance(opencode, Mapping) else {}
    opencode_tokens = opencode.get("tokens")
    opencode_tokens = opencode_tokens if isinstance(opencode_tokens, Mapping) else {}
    prompt_details = usage.get("prompt_tokens_details")
    prompt_details = prompt_details if isinstance(prompt_details, Mapping) else {}

    cost = _number(usage.get("cost"))
    if cost is None:
        cost = _number(opencode.get("cost"))
    allowance = _number(opencode.get("allowance"))
    list_cost = _number(opencode.get("list_cost"))
    cache_read = _integer(opencode_tokens.get("cache_read"))
    if not cache_read:
        cache_read = _integer(prompt_details.get("cached_tokens"))
    completion_details = usage.get("completion_tokens_details")
    completion_details = completion_details if isinstance(completion_details, Mapping) else {}
    reasoning_tokens = _integer(opencode_tokens.get("reasoning"))
    if not reasoning_tokens:
        reasoning_tokens = _integer(completion_details.get("reasoning_tokens"))
    if not reasoning_tokens:
        reasoning_tokens = _integer(usage.get("reasoning_tokens"))

    # ``reasoning_content`` is scratch reasoning and must never be parsed as
    # the answer.  An empty ``content`` is returned as an empty string so the
    # analyst/verifier parser counts it as a failed attempt.
    return LLMResponse(
        text=_content_text(message),
        model=model,
        tokens_in=_integer(usage.get("prompt_tokens")),
        tokens_out=_integer(usage.get("completion_tokens")),
        raw=dict(payload),
        cost_usd=cost or 0.0,
        allowance_usd=allowance,
        list_cost_usd=list_cost,
        billing_source=str(opencode.get("billing_source") or ""),
        transport=transport,
        request_id=request_id,
        latency_ms=latency_ms,
        finish_reason=str(first.get("finish_reason") or "") or None,
        cache_read_tokens=cache_read,
        transport_attempts=attempts,
        reasoning_tokens=reasoning_tokens,
    )


# ---------------------------------------------------------------------------
# OpenCode (Go / PAYG)
# ---------------------------------------------------------------------------


class OpenCodeClient:
    """OpenCode Console Chat Completions client.

    ``api_key`` is injected (tests) or read from ``api_key_env`` at call time
    (production).  The key is never placed in ``repr``, logs or error strings.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_key_env: str = "OPENCODE_API_KEY",
        plan: str = "go",
        base_url: str | None = None,
        model: str = DEFAULT_MODEL,
        temperature: float = 0.0,
        max_tokens: int = 2048,
        timeout_seconds: float = 120.0,
        user_agent: str = DEFAULT_USER_AGENT,
        session_id: str | None = None,
        transport: HttpTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] | None = None,
        max_transport_retries: int = 1,
    ) -> None:
        self.plan = normalise_plan(plan)
        self.base_url = base_url
        self.model = model
        self.temperature = float(temperature)
        self.max_tokens = int(max_tokens)
        self.timeout_seconds = float(timeout_seconds)
        self.user_agent = user_agent
        self.session_id = session_id
        self.transport = transport or urllib_transport
        self.clock = clock
        self.sleep = sleep
        self.jitter = jitter
        # The spec allows exactly one transport retry.  Keep it impossible to
        # turn this into a retry storm from config.
        self.max_transport_retries = max(0, min(1, int(max_transport_retries)))
        self.api_key_env = api_key_env
        self._api_key = api_key
        self.name = "opencode_go" if self.plan == "go" else "opencode_payg"

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(plan={self.plan!r}, model={self.model!r}, "
            f"base_url={self.base_url!r})"
        )

    def _resolve_key(self) -> str:
        key = self._api_key or os.environ.get(self.api_key_env, "")
        if not key.strip():
            raise LLMConfigurationError(
                f"{self.api_key_env} is not set; cannot call {self.name}"
            )
        return key.strip()

    def _endpoint(self) -> str:
        return opencode_chat_url(self.plan, self.base_url)

    def _headers(self, key: str, session_id: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": self.user_agent,
            "x-opencode-session": session_id,
        }

    @property
    def transport_name(self) -> str:
        return self.name

    def _build_body(self, request: LLMRequest) -> dict[str, Any]:
        model = plain_model(request.model or self.model)
        if not model:
            raise LLMConfigurationError("no model id configured for the analyst/verifier call")
        temperature = self.temperature if request.temperature is None else float(request.temperature)
        max_tokens = self.max_tokens if request.max_tokens is None else int(request.max_tokens)
        return {
            "model": model,
            "messages": [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.user},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }

    def complete_json(self, request: LLMRequest) -> LLMResponse:
        key = self._resolve_key()
        session_id = request.session_id or self.session_id or new_session_id()
        body = self._build_body(request)
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        http_request = HttpRequest(
            method="POST",
            url=self._endpoint(),
            headers=self._headers(key, session_id),
            body=encoded,
            timeout=self.timeout_seconds,
        )
        response, latency_ms, attempts = _send_with_retry(
            transport=self.transport,
            clock=self.clock,
            sleep=self.sleep,
            jitter=self.jitter,
            max_retries=self.max_transport_retries,
            request=http_request,
        )
        if not 200 <= response.status <= 299:
            raise error_for_response(
                response, transport=self.transport_name, attempts=attempts
            )
        payload = response.json()
        if not payload:
            raise LLMProtocolError(
                f"{self.transport_name} returned HTTP {response.status} with an empty/non-JSON body"
            )
        return parse_openai_completion(
            payload,
            model=body["model"],
            transport=self.transport_name,
            request_id=response.header("x-opencode-log-id"),
            latency_ms=latency_ms,
            attempts=attempts,
        )


class OpenAICompatClient(OpenCodeClient):
    """Any OpenAI-compatible ``/chat/completions`` endpoint.

    ``base_url`` must be the OpenAI base (normally ending in ``/v1``); the
    client appends ``/chat/completions`` unless it is already present.
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str | None = None,
        api_key_env: str = "OPENAI_COMPAT_API_KEY",
        model: str = DEFAULT_MODEL,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            api_key=api_key,
            api_key_env=api_key_env,
            plan="payg",
            base_url=base_url,
            model=model,
            **kwargs,
        )
        self.name = "openai_compatible"

    def _endpoint(self) -> str:
        return compat_chat_url(self.base_url or "")

    def _headers(self, key: str, session_id: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": self.user_agent,
        }

    @property
    def transport_name(self) -> str:
        return "openai_compatible"


# ---------------------------------------------------------------------------
# Anthropic Messages API (optional provider)
# ---------------------------------------------------------------------------


class AnthropicClient:
    """Native Messages API client, no SDK dependency."""

    name = "anthropic"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_key_env: str = "ANTHROPIC_API_KEY",
        base_url: str = "https://api.anthropic.com",
        model: str = "claude-sonnet-4-5",
        temperature: float = 0.0,
        max_tokens: int = 1500,
        timeout_seconds: float = 120.0,
        user_agent: str = DEFAULT_USER_AGENT,
        transport: HttpTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] | None = None,
        max_transport_retries: int = 1,
    ) -> None:
        self.base_url = base_url
        self.model = model
        self.temperature = float(temperature)
        self.max_tokens = int(max_tokens)
        self.timeout_seconds = float(timeout_seconds)
        self.user_agent = user_agent
        self.transport = transport or urllib_transport
        self.clock = clock
        self.sleep = sleep
        self.jitter = jitter
        self.max_transport_retries = max(0, min(1, int(max_transport_retries)))
        self.api_key_env = api_key_env
        self._api_key = api_key

    def __repr__(self) -> str:
        return f"AnthropicClient(model={self.model!r}, base_url={self.base_url!r})"

    def _resolve_key(self) -> str:
        key = self._api_key or os.environ.get(self.api_key_env, "")
        if not key.strip():
            raise LLMConfigurationError(f"{self.api_key_env} is not set; cannot call anthropic")
        return key.strip()

    def complete_json(self, request: LLMRequest) -> LLMResponse:
        key = self._resolve_key()
        model = plain_model(request.model or self.model)
        body = {
            "model": model,
            "max_tokens": int(request.max_tokens) if request.max_tokens is not None else self.max_tokens,
            "temperature": float(request.temperature) if request.temperature is not None else self.temperature,
            "system": request.system,
            "messages": [{"role": "user", "content": request.user}],
        }
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        http_request = HttpRequest(
            method="POST",
            url=anthropic_messages_url(self.base_url),
            headers={
                "x-api-key": key,
                "anthropic-version": ANTHROPIC_VERSION,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": self.user_agent,
            },
            body=encoded,
            timeout=self.timeout_seconds,
        )
        response, latency_ms, attempts = _send_with_retry(
            transport=self.transport,
            clock=self.clock,
            sleep=self.sleep,
            jitter=self.jitter,
            max_retries=self.max_transport_retries,
            request=http_request,
        )
        if not 200 <= response.status <= 299:
            raise error_for_response(response, transport=self.name, attempts=attempts)
        payload = response.json()
        if not payload:
            raise LLMProtocolError("anthropic returned an empty/non-JSON body")
        content = payload.get("content")
        text = ""
        if isinstance(content, list):
            text = "".join(
                block.get("text", "")
                for block in content
                if isinstance(block, Mapping) and block.get("type", "text") == "text"
            )
        usage = payload.get("usage")
        usage = usage if isinstance(usage, Mapping) else {}
        return LLMResponse(
            text=text,
            model=model,
            tokens_in=_integer(usage.get("input_tokens")),
            tokens_out=_integer(usage.get("output_tokens")),
            raw=dict(payload),
            cost_usd=0.0,
            allowance_usd=None,
            billing_source="",
            transport=self.name,
            request_id=response.header("request-id") or response.header("x-request-id"),
            latency_ms=latency_ms,
            finish_reason=str(payload.get("stop_reason") or "") or None,
            transport_attempts=attempts,
        )


# ---------------------------------------------------------------------------
# Config -> clients
# ---------------------------------------------------------------------------

_GO_PROVIDERS = {"opencode_go", "opencode-go", "go"}
_PAYG_PROVIDERS = {
    "opencode_payg",
    "opencode-payg",
    "opencode",
    "payg",
    "console",
    "pay-as-you-go",
}


def _config_models(config: Any) -> tuple[str, str]:
    llm = _config_value(config, "llm")
    models = _config_value(config, "models")

    def pick(role: str) -> str:
        value = _config_value(llm, f"model_{role}") or _config_value(models, role)
        if not value:
            raise LLMConfigurationError(f"no model configured for the {role} (llm.model_{role} / models.{role})")
        return str(value)

    return pick("analyst"), pick("verifier")


def _config_value(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        value = obj.get(name)
    else:
        value = getattr(obj, name, None)
    return default if value is None else value


def _default_key_env(provider: str) -> str:
    if provider in _GO_PROVIDERS or provider in _PAYG_PROVIDERS:
        return "OPENCODE_API_KEY"
    if provider == "anthropic":
        return "ANTHROPIC_API_KEY"
    if provider in ("openai_compatible", "openai"):
        return "OPENAI_COMPAT_API_KEY"
    return ""


def build_llm_clients(config: Any) -> tuple[LLMClient, LLMClient]:
    """Build ``(analyst_client, verifier_client)`` from an ``AppConfig``.

    The two clients differ only in model id, so the verifier can run on a
    different model where the plan allows it.  Construction never reads a key
    and never opens a socket; the key is read from ``api_key_env`` at call time.
    """

    llm = _config_value(config, "llm")
    if llm is None:
        raise LLMConfigurationError("config has no llm section")
    provider = str(_config_value(llm, "provider", "") or "").strip().lower()
    if not provider:
        raise LLMConfigurationError("llm.provider is required")

    model_analyst, model_verifier = _config_models(config)
    temperature = float(_config_value(llm, "temperature", 0.0) or 0.0)
    max_tokens = int(_config_value(llm, "max_tokens", 2048) or 2048)
    timeout_seconds = float(_config_value(llm, "timeout_seconds", 120.0) or 120.0)
    base_url = _config_value(llm, "base_url", None) or None
    user_agent = str(_config_value(llm, "user_agent", DEFAULT_USER_AGENT) or DEFAULT_USER_AGENT)
    api_key_env = str(_config_value(llm, "api_key_env", "") or "") or _default_key_env(provider)
    # Transport retries are capped at one by design; the content retry is
    # separate and always at most one.  ``llm.max_retries`` is not used here.
    transport_retries = int(_config_value(llm, "transport_retries", 1) or 0)
    max_transport_retries = max(0, min(1, transport_retries))

    def make(model: str) -> LLMClient:
        if provider == "stub":
            return StubLLM(model=model)
        common = {
            "api_key_env": api_key_env,
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "timeout_seconds": timeout_seconds,
            "user_agent": user_agent,
            "max_transport_retries": max_transport_retries,
        }
        if provider in _GO_PROVIDERS or provider in _PAYG_PROVIDERS:
            explicit_plan = _config_value(llm, "plan")
            if explicit_plan:
                plan = normalise_plan(str(explicit_plan))
            else:
                plan = "go" if provider in _GO_PROVIDERS else "payg"
            return OpenCodeClient(plan=plan, base_url=base_url, **common)
        if provider in ("openai_compatible", "openai"):
            if not base_url:
                raise LLMConfigurationError("llm.base_url is required for provider openai_compatible")
            return OpenAICompatClient(base_url=base_url, **common)
        if provider == "anthropic":
            return AnthropicClient(
                base_url=base_url or "https://api.anthropic.com",
                api_key_env=api_key_env or "ANTHROPIC_API_KEY",
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout_seconds=timeout_seconds,
                user_agent=user_agent,
                max_transport_retries=max_transport_retries,
            )
        raise LLMConfigurationError(
            f"unknown llm.provider {provider!r}; expected opencode_go, opencode_payg, "
            "openai_compatible, anthropic or stub"
        )

    return make(model_analyst), make(model_verifier)


__all__ = [
    "ANTHROPIC_VERSION",
    "AnthropicClient",
    "DEFAULT_MODEL",
    "DEFAULT_USER_AGENT",
    "GO_CHAT_URL",
    "HttpRequest",
    "HttpResponse",
    "HttpTransport",
    "LLMClient",
    "LLMRequest",
    "LLMResponse",
    "OpenAICompatClient",
    "OpenCodeClient",
    "PAYG_CHAT_URL",
    "StubLLM",
    "StubLLMTransport",
    "anthropic_messages_url",
    "build_llm_clients",
    "compat_chat_url",
    "error_for_response",
    "is_session_id",
    "new_session_id",
    "normalise_plan",
    "opencode_chat_url",
    "parse_openai_completion",
    "plain_model",
    "urllib_transport",
]
