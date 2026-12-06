from __future__ import annotations

import json
import os
import unittest

import _support as support

from commodities.llm.errors import (
    LLMAuthError,
    LLMBadRequestError,
    LLMConfigurationError,
    LLMProtocolError,
    LLMRateLimitError,
    LLMServerError,
    LLMSessionError,
    LLMTimeoutError,
)
from commodities.llm.transports import (
    GO_CHAT_URL,
    PAYG_CHAT_URL,
    AnthropicClient,
    HttpRequest,
    HttpResponse,
    OpenAICompatClient,
    OpenCodeClient,
    new_session_id,
    opencode_chat_url,
)
from commodities.providers.llm import LLMRequest

FIXTURES = support.ROOT / "fixtures" / "llm"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def body_response(status: int = 200, payload: dict | None = None, headers: dict | None = None) -> HttpResponse:
    body = json.dumps(payload if payload is not None else fixture("go_success.json")).encode("utf-8")
    return HttpResponse(status=status, headers=headers or {}, body=body)


def error_response(status: int, name: str, headers: dict | None = None) -> HttpResponse:
    return HttpResponse(
        status=status,
        headers=headers or {},
        body=json.dumps(fixture(name)).encode("utf-8"),
    )


class FakeTransport:
    def __init__(self, responses: list[HttpResponse | BaseException]) -> None:
        self.responses = list(responses)
        self.requests: list[HttpRequest] = []

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        if not self.responses:
            raise AssertionError("unexpected extra transport call")
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, BaseException):
            raise item
        return item


def make_client(
    responses: list[HttpResponse | BaseException],
    **overrides,
) -> tuple[OpenCodeClient, FakeTransport, list[float]]:
    transport = FakeTransport(responses)
    sleeps: list[float] = []
    options = {
        "api_key": "oc_sk_test_secret_value",
        "transport": transport,
        "sleep": sleeps.append,
        "jitter": lambda: 0.0,
        "clock": lambda: 0.0,
    }
    options.update(overrides)
    return OpenCodeClient(**options), transport, sleeps


def request(session: str | None = None, model: str = "deepseek-v4.1-flash") -> LLMRequest:
    return LLMRequest(
        system="SYSTEM PROMPT",
        user="USER PROMPT",
        model=model,
        temperature=0,
        max_tokens=2048,
        session_id=session or new_session_id(),
    )


class OpenCodeUrlTests(unittest.TestCase):
    def test_go_default(self) -> None:
        self.assertEqual(opencode_chat_url("go"), GO_CHAT_URL)
        self.assertEqual(
            GO_CHAT_URL, "https://opencode.ai/inference/go/openai/v1/chat/completions"
        )

    def test_payg_default(self) -> None:
        self.assertEqual(opencode_chat_url("payg"), PAYG_CHAT_URL)
        self.assertEqual(
            PAYG_CHAT_URL, "https://opencode.ai/inference/openai/v1/chat/completions"
        )

    def test_plan_root_base_urls(self) -> None:
        self.assertEqual(opencode_chat_url("go", "https://opencode.ai/inference/go"), GO_CHAT_URL)
        self.assertEqual(opencode_chat_url("payg", "https://opencode.ai/inference"), PAYG_CHAT_URL)
        self.assertEqual(
            opencode_chat_url("go", "https://opencode.ai/inference/go/openai/v1"),
            GO_CHAT_URL,
        )

    def test_models_base_url_is_corrected_to_the_chat_path(self) -> None:
        self.assertEqual(
            opencode_chat_url("go", "https://opencode.ai/inference/go/v1"),
            GO_CHAT_URL,
        )
        self.assertEqual(
            opencode_chat_url("payg", "https://opencode.ai/inference/v1"),
            PAYG_CHAT_URL,
        )
        self.assertNotIn(
            "/go/v1/chat/completions",
            opencode_chat_url("go", "https://opencode.ai/inference/go/v1"),
        )

    def test_session_id_shape(self) -> None:
        value = new_session_id()
        self.assertTrue(value.startswith("ses_"))
        self.assertEqual(len(value), 30)
        self.assertNotEqual(value, new_session_id())


class OpenCodeRequestTests(unittest.TestCase):
    def test_go_request_shape_and_headers(self) -> None:
        session = new_session_id()
        client, transport, _ = make_client([body_response()])
        client.complete_json(request(session=session))
        self.assertEqual(len(transport.requests), 1)
        sent = transport.requests[0]
        self.assertEqual(sent.method, "POST")
        self.assertEqual(sent.url, GO_CHAT_URL)
        self.assertEqual(sent.headers["Authorization"], "Bearer oc_sk_test_secret_value")
        self.assertEqual(sent.headers["Content-Type"], "application/json")
        self.assertEqual(sent.headers["User-Agent"], "commodities-news/0.1")
        self.assertEqual(sent.headers["x-opencode-session"], session)
        body = json.loads(sent.body.decode("utf-8"))
        self.assertEqual(body["model"], "deepseek-v4.1-flash")
        self.assertEqual(body["temperature"], 0)
        self.assertEqual(body["max_tokens"], 2048)
        self.assertIs(body["stream"], False)
        self.assertNotIn("response_format", body)
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
        self.assertEqual(body["messages"][0]["content"], "SYSTEM PROMPT")
        self.assertEqual(body["messages"][1]["content"], "USER PROMPT")

    def test_headers_use_plan_go(self) -> None:
        client, transport, _ = make_client([body_response()], plan="go")
        client.complete_json(request())
        self.assertEqual(transport.requests[0].url, GO_CHAT_URL)
        self.assertEqual(client.name, "opencode_go")

    def test_client_config_is_the_default_and_request_overrides(self) -> None:
        client, transport, _ = make_client(
            [body_response(), body_response()],
            max_tokens=3072,
            temperature=0.1,
        )
        client.complete_json(LLMRequest(system="s", user="u", model="m"))
        default_body = json.loads(transport.requests[0].body.decode("utf-8"))
        self.assertEqual(default_body["max_tokens"], 3072)
        self.assertEqual(default_body["temperature"], 0.1)
        client.complete_json(
            LLMRequest(system="s", user="u", model="m", max_tokens=64, temperature=0)
        )
        override_body = json.loads(transport.requests[1].body.decode("utf-8"))
        self.assertEqual(override_body["max_tokens"], 64)
        self.assertEqual(override_body["temperature"], 0)

    def test_payg_uses_payg_url(self) -> None:
        client, transport, _ = make_client([body_response()], plan="payg")
        client.complete_json(request())
        self.assertEqual(transport.requests[0].url, PAYG_CHAT_URL)
        self.assertEqual(client.name, "opencode_payg")

    def test_namespace_prefix_is_stripped_from_body(self) -> None:
        client, transport, _ = make_client([body_response()])
        client.complete_json(request(model="opencode-go/deepseek-v4.1-flash"))
        body = json.loads(transport.requests[0].body.decode("utf-8"))
        self.assertEqual(body["model"], "deepseek-v4.1-flash")

    def test_session_id_generated_once_per_call_when_absent(self) -> None:
        client, transport, _ = make_client([body_response()])
        first = LLMRequest(system="s", user="u", model="m")
        second = LLMRequest(system="s", user="u", model="m")
        client.complete_json(first)
        client.complete_json(second)
        one = transport.requests[0].headers["x-opencode-session"]
        two = transport.requests[1].headers["x-opencode-session"]
        self.assertTrue(one.startswith("ses_"))
        self.assertNotEqual(one, two)

    def test_missing_key_fails_before_network(self) -> None:
        env_name = "COMMODITIES_TEST_NO_SUCH_KEY"
        os.environ.pop(env_name, None)
        transport = FakeTransport([body_response()])
        client = OpenCodeClient(api_key_env=env_name, transport=transport)
        with self.assertRaises(LLMConfigurationError) as caught:
            client.complete_json(request())
        self.assertIn(env_name, str(caught.exception))
        self.assertEqual(transport.requests, [])

    def test_key_is_absent_from_repr_and_errors(self) -> None:
        secret = "oc_sk_do_not_leak_this"
        client, _, _ = make_client([error_response(401, "go_auth_error.json")], api_key=secret)
        self.assertNotIn(secret, repr(client))
        with self.assertRaises(LLMAuthError) as caught:
            client.complete_json(request())
        self.assertNotIn(secret, str(caught.exception))


class OpenCodeErrorTests(unittest.TestCase):
    def test_missing_session_400(self) -> None:
        client, transport, sleeps = make_client([error_response(400, "go_missing_session.json")])
        with self.assertRaises(LLMSessionError) as caught:
            client.complete_json(request())
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(caught.exception.code, "MissingSessionID")
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(sleeps, [])

    def test_401_is_auth_error_without_retry(self) -> None:
        client, transport, _ = make_client([error_response(401, "go_auth_error.json")])
        with self.assertRaises(LLMAuthError) as caught:
            client.complete_json(request())
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(len(transport.requests), 1)

    def test_403_is_auth_error(self) -> None:
        response = HttpResponse(status=403, headers={}, body=b'{"error":{"type":"permission","message":"no"}}')
        client, transport, _ = make_client([response])
        with self.assertRaises(LLMAuthError):
            client.complete_json(request())
        self.assertEqual(len(transport.requests), 1)

    def test_429_carries_retry_after_and_is_not_retried(self) -> None:
        client, transport, sleeps = make_client(
            [error_response(429, "go_rate_limit.json", headers={"retry-after": "30"})]
        )
        with self.assertRaises(LLMRateLimitError) as caught:
            client.complete_json(request())
        self.assertEqual(caught.exception.retry_after, 30.0)
        self.assertIn("30", str(caught.exception))
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(sleeps, [])

    def test_400_other_than_missing_session_is_not_retried(self) -> None:
        response = HttpResponse(status=400, headers={}, body=b'{"error":{"type":"bad","message":"bad request"}}')
        client, transport, sleeps = make_client([response])
        with self.assertRaises(LLMBadRequestError):
            client.complete_json(request())
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(sleeps, [])

    def test_5xx_is_retried_once_then_succeeds(self) -> None:
        server_error = HttpResponse(status=503, headers={"x-opencode-log-id": "log-503"}, body=b"down")
        client, transport, sleeps = make_client([server_error, body_response()])
        response = client.complete_json(request())
        self.assertEqual(response.text, '{"ok": true}')
        self.assertEqual(len(transport.requests), 2)
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 2.0)
        self.assertEqual(response.transport_attempts, 2)

    def test_5xx_error_carries_the_log_id(self) -> None:
        server_error = HttpResponse(status=503, headers={"x-opencode-log-id": "log-503"}, body=b"down")
        client, _, _ = make_client([server_error, server_error])
        with self.assertRaises(LLMServerError) as caught:
            client.complete_json(request())
        self.assertEqual(caught.exception.log_id, "log-503")

    def test_5xx_is_retried_only_once(self) -> None:
        server_error = HttpResponse(status=500, headers={}, body=b"down")
        client, transport, sleeps = make_client([server_error, server_error])
        with self.assertRaises(LLMServerError) as caught:
            client.complete_json(request())
        self.assertEqual(len(transport.requests), 2)
        self.assertEqual(len(sleeps), 1)
        self.assertEqual(caught.exception.attempts, 2)

    def test_transport_retry_is_hard_capped_at_one(self) -> None:
        server_error = HttpResponse(status=500, headers={}, body=b"down")
        client, transport, _ = make_client(
            [server_error, server_error], max_transport_retries=5
        )
        with self.assertRaises(LLMServerError):
            client.complete_json(request())
        self.assertEqual(client.max_transport_retries, 1)
        self.assertEqual(len(transport.requests), 2)

    def test_timeout_is_retried_once_then_succeeds(self) -> None:
        client, transport, sleeps = make_client([TimeoutError("slow"), body_response()])
        response = client.complete_json(request())
        self.assertEqual(response.text, '{"ok": true}')
        self.assertEqual(len(transport.requests), 2)
        self.assertEqual(len(sleeps), 1)

    def test_timeout_exhausts_one_retry(self) -> None:
        client, transport, sleeps = make_client([TimeoutError("slow"), TimeoutError("slow")])
        with self.assertRaises(LLMTimeoutError) as caught:
            client.complete_json(request())
        self.assertEqual(len(transport.requests), 2)
        self.assertEqual(len(sleeps), 1)
        self.assertEqual(caught.exception.attempts, 2)

    def test_connection_reset_is_retried(self) -> None:
        client, transport, _ = make_client([ConnectionResetError("reset"), body_response()])
        response = client.complete_json(request())
        self.assertEqual(response.text, '{"ok": true}')
        self.assertEqual(len(transport.requests), 2)


class OpenCodeUsageTests(unittest.TestCase):
    def test_usage_on_go_has_zero_cost_and_allowance(self) -> None:
        client, _, _ = make_client(
            [body_response(headers={"x-opencode-log-id": "log-123"})]
        )
        response = client.complete_json(request())
        self.assertEqual(response.tokens_in, 120)
        self.assertEqual(response.tokens_out, 30)
        self.assertEqual(response.cost_usd, 0.0)
        self.assertEqual(response.allowance_usd, 0.00012)
        self.assertEqual(response.list_cost_usd, 0.0001)
        self.assertEqual(response.billing_source, "go")
        self.assertEqual(response.cache_read_tokens, 8000)
        self.assertEqual(response.reasoning_tokens, 10)
        self.assertEqual(response.request_id, "log-123")
        self.assertEqual(response.transport, "opencode_go")
        self.assertEqual(response.total_cost_usd, 0.00012)

    def test_injected_clock_measures_latency(self) -> None:
        ticks = iter([0.0, 0.125])
        client, _, _ = make_client([body_response()], clock=lambda: next(ticks))
        response = client.complete_json(request())
        self.assertEqual(response.latency_ms, 125)

    def test_payg_balance_cost_is_extracted(self) -> None:
        payload = {
            "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 200,
                "cost": 0.00412,
                "opencode": {"billing_source": "balance", "list_cost": 0.00412},
            },
        }
        client, _, _ = make_client([body_response(payload=payload)], plan="payg")
        response = client.complete_json(request())
        self.assertEqual(response.cost_usd, 0.00412)
        self.assertIsNone(response.allowance_usd)
        self.assertEqual(response.billing_source, "balance")
        self.assertEqual(response.transport, "opencode_payg")

    def test_opencode_nested_cost_is_a_fallback(self) -> None:
        payload = {
            "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "opencode": {"cost": 0.0007, "billing_source": "balance"},
            },
        }
        client, _, _ = make_client([body_response(payload=payload)])
        response = client.complete_json(request())
        self.assertEqual(response.cost_usd, 0.0007)

    def test_empty_content_with_reasoning_is_not_parsed(self) -> None:
        payload = {
            "choices": [
                {
                    "message": {"content": "", "reasoning_content": "scratch reasoning"},
                    "finish_reason": "length",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        }
        client, _, _ = make_client([body_response(payload=payload)])
        response = client.complete_json(request())
        self.assertEqual(response.text, "")
        self.assertEqual(response.finish_reason, "length")

    def test_missing_choices_is_a_protocol_error(self) -> None:
        client, _, _ = make_client([body_response(payload={"id": "x"})])
        with self.assertRaises(LLMProtocolError):
            client.complete_json(request())

    def test_empty_body_is_a_protocol_error(self) -> None:
        client, _, _ = make_client([HttpResponse(status=200, headers={}, body=b"")])
        with self.assertRaises(LLMProtocolError):
            client.complete_json(request())


class OtherClientTests(unittest.TestCase):
    def test_openai_compatible_shape(self) -> None:
        transport = FakeTransport([body_response()])
        client = OpenAICompatClient(
            base_url="https://api.example.test/v1",
            api_key="sk-compat",
            transport=transport,
            sleep=lambda _: None,
            jitter=lambda: 0.0,
            clock=lambda: 0.0,
        )
        response = client.complete_json(request())
        sent = transport.requests[0]
        self.assertEqual(sent.url, "https://api.example.test/v1/chat/completions")
        self.assertEqual(sent.headers["Authorization"], "Bearer sk-compat")
        self.assertNotIn("x-opencode-session", sent.headers)
        self.assertEqual(response.transport, "openai_compatible")

    def test_anthropic_shape(self) -> None:
        payload = {
            "content": [{"type": "text", "text": '{"ok": true}'}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
            "stop_reason": "end_turn",
        }
        transport = FakeTransport([body_response(payload=payload)])
        client = AnthropicClient(
            base_url="https://api.anthropic.test",
            api_key="sk-ant-test",
            model="claude-test",
            transport=transport,
            sleep=lambda _: None,
            jitter=lambda: 0.0,
            clock=lambda: 0.0,
        )
        response = client.complete_json(
            LLMRequest(system="sys", user="usr", model="claude-test", max_tokens=100)
        )
        sent = transport.requests[0]
        self.assertEqual(sent.url, "https://api.anthropic.test/v1/messages")
        self.assertEqual(sent.headers["x-api-key"], "sk-ant-test")
        self.assertEqual(sent.headers["anthropic-version"], "2023-06-01")
        body = json.loads(sent.body.decode("utf-8"))
        self.assertEqual(body["system"], "sys")
        self.assertEqual(body["messages"], [{"role": "user", "content": "usr"}])
        self.assertNotIn("x-opencode-session", sent.headers)
        self.assertEqual(response.text, '{"ok": true}')
        self.assertEqual((response.tokens_in, response.tokens_out), (10, 5))
        self.assertEqual(response.transport, "anthropic")

    def test_anthropic_url_accepts_a_versioned_base(self) -> None:
        transport = FakeTransport([body_response(payload={"content": [], "usage": {}})])
        client = AnthropicClient(
            base_url="https://api.anthropic.test/v1",
            api_key="sk-ant-test",
            transport=transport,
            sleep=lambda _: None,
            jitter=lambda: 0.0,
            clock=lambda: 0.0,
        )
        response = client.complete_json(LLMRequest(system="s", user="u", model="m"))
        self.assertEqual(transport.requests[0].url, "https://api.anthropic.test/v1/messages")
        self.assertEqual(response.text, "")


if __name__ == "__main__":
    unittest.main()
