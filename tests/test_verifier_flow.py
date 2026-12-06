from __future__ import annotations

import json
import unittest

from test_llm_support import QueueClient, config, draft_json, pack, response, verifier_json

from commodities.llm import run_analysis
from commodities.llm.errors import LLMTimeoutError


class VerifierFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.pack = pack()
        self.config = config()

    def _run(self, analyst_items, verifier_items, **overrides):
        analyst = QueueClient(analyst_items, model="model-analyst", name="analyst-client")
        verifier = QueueClient(verifier_items, model="model-verifier", name="verifier-client")
        outcome = run_analysis(
            self.pack,
            config=overrides.pop("config", self.config),
            analyst_client=analyst,
            verifier_client=verifier,
            session_id=overrides.pop("session_id", "ses_01TEST0000000000000000000"),
            **overrides,
        )
        return outcome, analyst, verifier

    def test_pass_path(self) -> None:
        outcome, analyst, verifier = self._run([draft_json()], [verifier_json()])
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.verdict, "pass")
        self.assertFalse(outcome.fallback_used)
        self.assertFalse(outcome.no_clear_driver)
        self.assertEqual(outcome.retries, 0)
        self.assertEqual(len(outcome.bullets), 1)
        self.assertEqual([record.role for record in outcome.attempts], ["analyst", "verifier"])
        self.assertEqual(outcome.model_analyst, "model-analyst")
        self.assertEqual(outcome.model_verifier, "model-verifier")
        self.assertEqual(outcome.usage.tokens_in, 20)
        self.assertEqual(outcome.usage.tokens_out, 10)
        self.assertEqual(outcome.usage.calls, 2)
        self.assertAlmostEqual(outcome.usage.cost_usd, 0.002)
        self.assertEqual(outcome.tokens_in, 20)
        self.assertEqual(outcome.tokens_out, 10)
        self.assertEqual(outcome.cost_usd, 0.002)
        self.assertEqual(len(analyst.requests), 1)
        self.assertEqual(len(verifier.requests), 1)
        self.assertEqual(analyst.requests[0].session_id, "ses_01TEST0000000000000000000")
        self.assertEqual(verifier.requests[0].session_id, "ses_01TEST0000000000000000000")

    def test_verifier_fails_then_analyst_retry_passes(self) -> None:
        issue = {"claim": "The headline caused the move.", "problem": "Published after the move started."}
        outcome, analyst, verifier = self._run(
            [draft_json(), draft_json()],
            [verifier_json(verdict="fail", bullets=(), issues=[issue]), verifier_json()],
        )
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.verdict, "pass")
        self.assertFalse(outcome.fallback_used)
        self.assertEqual(outcome.retries, 1)
        self.assertEqual(len(outcome.attempts), 4)
        self.assertEqual(
            [record.role for record in outcome.attempts],
            ["analyst", "verifier", "analyst", "verifier"],
        )
        retry_prompt = analyst.requests[1].user
        self.assertIn("PREVIOUS ATTEMPT FAILED", retry_prompt)
        self.assertIn("Published after the move started.", retry_prompt)
        expected = self.pack.to_dict()
        expected.pop("background", None)
        self.assertIn(
            json.dumps(expected, ensure_ascii=False, sort_keys=True), retry_prompt
        )
        # The retry reuses one session id, as the Go gateway expects.
        sessions = {request.session_id for request in analyst.requests + verifier.requests}
        self.assertEqual(sessions, {"ses_01TEST0000000000000000000"})

    def test_second_verifier_fail_uses_safe_fallback(self) -> None:
        first = {"claim": "First claim.", "problem": "First problem."}
        second = {"claim": "Second claim.", "problem": "Second problem."}
        outcome, _, _ = self._run(
            [draft_json(), draft_json()],
            [
                verifier_json(verdict="fail", bullets=(), issues=[first]),
                verifier_json(
                    verdict="fail",
                    bullets=("The only verified statement is that a headline exists [H1].",),
                    issues=[second],
                ),
            ],
        )
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.verdict, "fail")
        self.assertTrue(outcome.fallback_used)
        self.assertTrue(outcome.no_clear_driver)
        self.assertEqual(outcome.draft.drivers, ())
        self.assertIsNotNone(outcome.last_draft)
        self.assertEqual(outcome.retries, 1)
        self.assertEqual(outcome.verifier.verdict if outcome.verifier else None, "fail")
        self.assertEqual(len(outcome.bullets), 1)
        self.assertIn("headline exists", outcome.bullets[0])
        self.assertIn("Second problem.", outcome.failure_reason)
        self.assertEqual(len(outcome.attempts), 4)

    def test_verifier_parse_failure_consumes_the_content_retry(self) -> None:
        outcome, analyst, _ = self._run(
            [draft_json(), draft_json()],
            ["Here is the verdict: " + verifier_json(), verifier_json()],
        )
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.retries, 1)
        self.assertEqual(len(outcome.attempts), 4)
        self.assertIn("Verifier response failed parsing", analyst.requests[1].user)

    def test_no_clear_driver_draft_can_pass(self) -> None:
        outcome, _, _ = self._run(
            [draft_json(no_clear_driver=True)],
            [verifier_json(bullets=("No supported driver was found in the pack.",))],
        )
        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.no_clear_driver)
        self.assertFalse(outcome.fallback_used)
        self.assertEqual(outcome.draft.drivers, ())

    def test_same_model_config_records_a_warning(self) -> None:
        same = config(analyst="same-model", verifier="same-model")
        outcome, _, _ = self._run([draft_json()], [verifier_json()], config=same)
        self.assertTrue(outcome.ok)
        self.assertTrue(any("same model" in warning for warning in outcome.warnings))

    def test_different_models_have_no_warning(self) -> None:
        outcome, _, _ = self._run([draft_json()], [verifier_json()])
        self.assertEqual(outcome.warnings, ())

    def test_budget_precheck_blocks_without_calling_a_model(self) -> None:
        outcome, analyst, verifier = self._run(
            [], [], prior_usage=[{"cost_usd": 5.0}]
        )
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.verdict, "blocked")
        self.assertFalse(outcome.budget_allowed)
        self.assertTrue(outcome.no_clear_driver)
        self.assertEqual(outcome.attempts, ())
        self.assertIn("cap", outcome.failure_reason)
        self.assertEqual(analyst.requests, [])
        self.assertEqual(verifier.requests, [])

    def test_transport_error_on_verifier_falls_back_without_content_retry(self) -> None:
        outcome, analyst, _ = self._run([draft_json()], [LLMTimeoutError("slow")])
        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.fallback_used)
        self.assertEqual(outcome.retries, 0)
        self.assertEqual(len(outcome.attempts), 2)
        self.assertEqual(len(analyst.requests), 1)
        self.assertIn("Verifier call failed", outcome.failure_reason)

    def test_generic_provider_bug_falls_back(self) -> None:
        outcome, _, _ = self._run([RuntimeError("provider bug")], [])
        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.fallback_used)
        self.assertIn("RuntimeError", outcome.failure_reason)
        self.assertEqual(outcome.retries, 0)

    def test_usage_includes_allowance_and_cost(self) -> None:
        analyst = QueueClient(
            [response(draft_json(), cost_usd=0.0, allowance_usd=0.001, billing_source="go", transport="opencode_go")],
            model="model-analyst",
        )
        verifier = QueueClient(
            [response(verifier_json(), cost_usd=0.0, allowance_usd=0.002, billing_source="go", transport="opencode_go")],
            model="model-verifier",
        )
        outcome = run_analysis(
            self.pack,
            config=self.config,
            analyst_client=analyst,
            verifier_client=verifier,
            session_id="ses_01TEST0000000000000000000",
            prior_usage=[{"cost_usd": 0.5}],
        )
        self.assertTrue(outcome.ok)
        self.assertAlmostEqual(outcome.usage.cost_usd, 0.0)
        self.assertAlmostEqual(outcome.usage.allowance_usd, 0.003)
        self.assertAlmostEqual(outcome.usage.total_usd, 0.003)
        self.assertEqual(outcome.usage.billing_source, "go")
        self.assertEqual(outcome.usage.transport, "opencode_go")
        # prior_usage affects the budget check only, not this run's accounting.
        self.assertAlmostEqual(outcome.budget_spent_usd, 0.5)

    def test_config_controls_temperature_and_max_tokens(self) -> None:
        outcome, analyst, verifier = self._run(
            [draft_json()],
            [verifier_json()],
            config=config(max_tokens=4096),
        )
        self.assertTrue(outcome.ok)
        for request in analyst.requests + verifier.requests:
            self.assertEqual(request.max_tokens, 4096)
            self.assertEqual(request.temperature, 0)

    def test_attempts_store_full_request_and_response_payloads(self) -> None:
        outcome, _, _ = self._run([draft_json()], [verifier_json()])
        first = outcome.attempts[0]
        self.assertEqual(first.request["stream"], False)
        self.assertEqual(first.request["messages"][0]["role"], "system")
        expected = self.pack.to_dict()
        expected.pop("background", None)
        self.assertIn(
            json.dumps(expected, ensure_ascii=False, sort_keys=True),
            first.request["messages"][1]["content"],
        )
        self.assertIsNotNone(first.response_payload)
        self.assertEqual(first.response_payload["provider"], "queue")
        self.assertNotIn("Authorization", json.dumps(first.to_dict()))

    def test_outcome_is_json_serialisable(self) -> None:
        outcome, _, _ = self._run([draft_json()], [verifier_json()])
        payload = json.loads(json.dumps(outcome.to_dict()))
        self.assertEqual(payload["verdict"], "pass")
        self.assertEqual(payload["usage"]["calls"], 2)

    def test_empty_session_id_is_generated(self) -> None:
        outcome, _, _ = self._run([draft_json()], [verifier_json()], session_id="")
        self.assertTrue(outcome.session_id.startswith("ses_"))
        self.assertEqual(len(outcome.session_id), 30)

    def test_mapping_config_is_accepted(self) -> None:
        mapping = {
            "llm": {
                "model_analyst": "mapping-analyst",
                "model_verifier": "mapping-verifier",
                "temperature": 0,
                "max_tokens": 2048,
            },
            "models": {"analyst": "mapping-analyst", "verifier": "mapping-verifier"},
            "limits": {"llm_spend_cap_usd_per_day": 5.0},
        }
        outcome, analyst, _ = self._run([draft_json()], [verifier_json()], config=mapping)
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.model_analyst, "mapping-analyst")
        self.assertEqual(analyst.requests[0].model, "mapping-analyst")


if __name__ == "__main__":
    unittest.main()
