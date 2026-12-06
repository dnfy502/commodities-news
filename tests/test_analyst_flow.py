from __future__ import annotations

import json
import unittest

from test_llm_support import QueueClient, config, draft_json, pack, response, verifier_json

from commodities.llm import run_analysis
from commodities.llm.errors import LLMTimeoutError


class AnalystFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.pack = pack()
        self.config = config()

    def _run(self, analyst_items, verifier_items, **overrides):
        analyst = QueueClient(analyst_items, model="model-analyst")
        verifier = QueueClient(verifier_items, model="model-verifier")
        outcome = run_analysis(
            self.pack,
            config=overrides.pop("config", self.config),
            analyst_client=analyst,
            verifier_client=verifier,
            session_id=overrides.pop("session_id", "ses_01TEST0000000000000000000"),
            **overrides,
        )
        return outcome, analyst, verifier

    def test_prose_response_consumes_one_retry_then_passes(self) -> None:
        outcome, analyst, _ = self._run(
            ["Here is the JSON you asked for: " + draft_json(), draft_json()],
            [verifier_json()],
        )
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.retries, 1)
        self.assertEqual(len(outcome.attempts), 3)
        self.assertEqual(
            [record.role for record in outcome.attempts], ["analyst", "analyst", "verifier"]
        )
        self.assertIn("Analyst response failed parsing", analyst.requests[1].user)
        expected = self.pack.to_dict()
        expected.pop("background", None)
        self.assertIn(
            json.dumps(expected, ensure_ascii=False, sort_keys=True),
            analyst.requests[1].user,
        )
        self.assertEqual(len(analyst.requests), 2)

    def test_unknown_citation_consumes_one_retry_then_passes(self) -> None:
        outcome, analyst, _ = self._run(
            [draft_json(cites=("H99",)), draft_json()],
            [verifier_json()],
        )
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.retries, 1)
        self.assertIn("H99", analyst.requests[1].user)
        self.assertIn("not present in the context pack", analyst.requests[1].user)

    def test_obvious_prediction_consumes_one_retry(self) -> None:
        outcome, analyst, _ = self._run(
            [
                draft_json(summary="Gold will rise to 5,000 next week."),
                draft_json(),
            ],
            [verifier_json()],
        )
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.retries, 1)
        self.assertIn("prediction", analyst.requests[1].user)

    def test_truncated_analyst_response_consumes_one_retry(self) -> None:
        outcome, analyst, _ = self._run(
            [response(draft_json(), finish_reason="length"), draft_json()],
            [verifier_json()],
        )
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.retries, 1)
        self.assertIn("truncated", analyst.requests[1].user)

    def test_two_bad_analyst_responses_fall_back_without_calling_verifier(self) -> None:
        outcome, analyst, verifier = self._run(
            ["not json at all", "still not json"],
            [],
        )
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.verdict, "fail")
        self.assertTrue(outcome.fallback_used)
        self.assertTrue(outcome.no_clear_driver)
        self.assertEqual(outcome.draft.drivers, ())
        self.assertIsNone(outcome.last_draft)
        self.assertIsNone(outcome.verifier)
        self.assertEqual(outcome.bullets, ())
        self.assertEqual(outcome.retries, 1)
        self.assertEqual(len(outcome.attempts), 2)
        self.assertEqual(len(analyst.requests), 2)
        self.assertEqual(verifier.requests, [])
        self.assertIn("Analyst response failed parsing", outcome.failure_reason)

    def test_missing_fields_are_a_parse_failure(self) -> None:
        bad = '{"no_clear_driver": false, "drivers": []}'
        outcome, _, _ = self._run([bad, bad], [])
        self.assertTrue(outcome.fallback_used)
        self.assertIn("summary", outcome.failure_reason.lower())

    def test_analyst_transport_timeout_falls_back_without_content_retry(self) -> None:
        outcome, analyst, verifier = self._run([LLMTimeoutError("slow")], [])
        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.fallback_used)
        self.assertEqual(outcome.retries, 0)
        self.assertEqual(len(outcome.attempts), 1)
        self.assertEqual(len(analyst.requests), 1)
        self.assertEqual(verifier.requests, [])
        self.assertIn("Analyst call failed", outcome.failure_reason)

    def test_retry_uses_the_same_session_and_configured_models(self) -> None:
        outcome, analyst, verifier = self._run(
            [draft_json(cites=("H99",)), draft_json()],
            [verifier_json()],
        )
        self.assertTrue(outcome.ok)
        self.assertEqual({request.session_id for request in analyst.requests}, {"ses_01TEST0000000000000000000"})
        self.assertEqual({request.model for request in analyst.requests}, {"model-analyst"})
        self.assertEqual({request.model for request in verifier.requests}, {"model-verifier"})


if __name__ == "__main__":
    unittest.main()
