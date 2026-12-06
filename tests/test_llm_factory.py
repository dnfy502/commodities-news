from __future__ import annotations

import unittest
from types import SimpleNamespace

import _support as support  # noqa: F401

from commodities.llm import build_llm_clients
from commodities.llm.errors import LLMConfigurationError
from commodities.llm.transports import (
    GO_CHAT_URL,
    PAYG_CHAT_URL,
    AnthropicClient,
    OpenAICompatClient,
    OpenCodeClient,
    StubLLM,
)


def config(provider: str, **llm_overrides) -> SimpleNamespace:
    llm = {
        "provider": provider,
        "base_url": "https://opencode.ai/inference/go",
        "model_analyst": "deepseek-v4.1-flash",
        "model_verifier": "verifier-alt-model",
        "temperature": 0,
        "max_tokens": 2048,
        "timeout_seconds": 120,
        "api_key_env": "OPENCODE_API_KEY",
    }
    llm.update(llm_overrides)
    return SimpleNamespace(
        llm=SimpleNamespace(**llm),
        models=SimpleNamespace(analyst=llm["model_analyst"], verifier=llm["model_verifier"]),
        limits=SimpleNamespace(llm_spend_cap_usd_per_day=5.0),
    )


class FactoryTests(unittest.TestCase):
    def test_stub_builds_two_deterministic_clients(self) -> None:
        analyst, verifier = build_llm_clients(
            config("stub", model_analyst="stub-analyst", model_verifier="stub-verifier")
        )
        self.assertIsInstance(analyst, StubLLM)
        self.assertIsInstance(verifier, StubLLM)
        self.assertEqual(analyst.model, "stub-analyst")
        self.assertEqual(verifier.model, "stub-verifier")

    def test_go_clients_share_plan_and_key_env_but_not_model(self) -> None:
        analyst, verifier = build_llm_clients(config("opencode_go"))
        self.assertIsInstance(analyst, OpenCodeClient)
        self.assertIsInstance(verifier, OpenCodeClient)
        self.assertEqual(analyst.plan, "go")
        self.assertEqual(verifier.plan, "go")
        self.assertEqual(analyst.model, "deepseek-v4.1-flash")
        self.assertEqual(verifier.model, "verifier-alt-model")
        self.assertEqual(analyst.api_key_env, "OPENCODE_API_KEY")
        self.assertEqual(analyst.max_tokens, 2048)
        self.assertEqual(analyst._endpoint(), GO_CHAT_URL)

    def test_payg_provider_and_explicit_plan(self) -> None:
        analyst, _ = build_llm_clients(
            config("opencode_payg", base_url="https://opencode.ai/inference")
        )
        self.assertEqual(analyst.plan, "payg")
        self.assertEqual(analyst._endpoint(), PAYG_CHAT_URL)
        override, _ = build_llm_clients(
            config("opencode_go", plan="payg", base_url="https://opencode.ai/inference")
        )
        self.assertEqual(override.plan, "payg")

    def test_openai_compatible_client(self) -> None:
        analyst, _ = build_llm_clients(
            config(
                "openai_compatible",
                base_url="https://api.example.test/v1",
                api_key_env="OPENAI_COMPAT_API_KEY",
            )
        )
        self.assertIsInstance(analyst, OpenAICompatClient)
        self.assertEqual(analyst.api_key_env, "OPENAI_COMPAT_API_KEY")

    def test_anthropic_client(self) -> None:
        analyst, _ = build_llm_clients(
            config(
                "anthropic",
                base_url="https://api.anthropic.com",
                model_analyst="claude-sonnet-4-5",
                model_verifier="claude-haiku-4-5",
                api_key_env="ANTHROPIC_API_KEY",
            )
        )
        self.assertIsInstance(analyst, AnthropicClient)
        self.assertEqual(analyst.model, "claude-sonnet-4-5")

    def test_unknown_provider_is_rejected(self) -> None:
        with self.assertRaises(LLMConfigurationError) as caught:
            build_llm_clients(config("mystery"))
        self.assertIn("mystery", str(caught.exception))

    def test_missing_model_is_rejected(self) -> None:
        cfg = config("opencode_go")
        cfg.llm.model_analyst = ""
        cfg.models.analyst = ""
        with self.assertRaises(LLMConfigurationError):
            build_llm_clients(cfg)

    def test_construction_does_not_need_a_key(self) -> None:
        analyst, verifier = build_llm_clients(config("opencode_go"))
        self.assertNotIn("Authorization", repr(analyst))
        self.assertNotIn("api_key=", repr(verifier))

    def test_mapping_config_is_accepted(self) -> None:
        data = {
            "llm": {
                "provider": "opencode_go",
                "base_url": "https://opencode.ai/inference/go",
                "model_analyst": "deepseek-v4.1-flash",
                "model_verifier": "verifier-alt-model",
                "temperature": 0,
                "max_tokens": 2048,
            },
            "models": {"analyst": "deepseek-v4.1-flash", "verifier": "verifier-alt-model"},
        }
        analyst, verifier = build_llm_clients(data)
        self.assertIsInstance(analyst, OpenCodeClient)
        self.assertEqual(analyst.model, "deepseek-v4.1-flash")
        self.assertEqual(verifier.model, "verifier-alt-model")


if __name__ == "__main__":
    unittest.main()
