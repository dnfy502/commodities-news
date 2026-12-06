from __future__ import annotations

import unittest
from dataclasses import dataclass

import _support as support  # noqa: F401  (puts src on sys.path)

from commodities.llm import aggregate_usage, check_daily_budget
from commodities.providers.llm import LLMResponse


class BudgetTests(unittest.TestCase):
    def test_empty_history_is_under_cap(self) -> None:
        allowed, spent, reason = check_daily_budget([], 1.0)
        self.assertTrue(allowed)
        self.assertEqual(spent, 0.0)
        self.assertIn("under", reason)

    def test_under_cap_aggregates_cost_and_allowance(self) -> None:
        history = [
            {"cost_usd": 0.10},
            {"allowance_usd": 0.20},
            {"cost_usd": 0.05, "allowance_usd": 0.01},
        ]
        allowed, spent, reason = check_daily_budget(history, 1.0)
        self.assertTrue(allowed)
        self.assertAlmostEqual(spent, 0.36)
        self.assertIn("0.3600", reason)

    def test_at_cap_is_not_allowed(self) -> None:
        allowed, spent, reason = check_daily_budget([{"cost_usd": 0.4}, {"cost_usd": 0.6}], 1.0)
        self.assertFalse(allowed)
        self.assertAlmostEqual(spent, 1.0)
        self.assertIn("cap reached", reason)

    def test_over_cap_is_not_allowed(self) -> None:
        allowed, spent, reason = check_daily_budget([{"allowance_usd": 2.5}], 1.0)
        self.assertFalse(allowed)
        self.assertEqual(spent, 2.5)
        self.assertIn("2.5000", reason)

    def test_no_cap_allows_any_spend(self) -> None:
        allowed, spent, reason = check_daily_budget([{"cost_usd": 99.0}], None)
        self.assertTrue(allowed)
        self.assertEqual(spent, 99.0)
        self.assertIn("no daily LLM cap", reason)

    def test_zero_cap_blocks_even_zero_spend(self) -> None:
        allowed, spent, reason = check_daily_budget([], 0.0)
        self.assertFalse(allowed)
        self.assertEqual(spent, 0.0)
        self.assertIn("0.0000", reason)

    def test_response_objects_are_aggregated(self) -> None:
        history = [
            LLMResponse(text="{}", model="m", tokens_in=10, tokens_out=5, cost_usd=0.0, allowance_usd=0.25),
            LLMResponse(text="{}", model="m", tokens_in=20, tokens_out=10, cost_usd=0.10),
        ]
        total = aggregate_usage(history)
        self.assertEqual(total.tokens_in, 30)
        self.assertEqual(total.tokens_out, 15)
        self.assertAlmostEqual(total.cost_usd, 0.10)
        self.assertAlmostEqual(total.allowance_usd, 0.25)
        self.assertAlmostEqual(total.total_usd, 0.35)
        self.assertEqual(total.calls, 2)

    def test_nested_usage_mapping_is_not_double_counted(self) -> None:
        total = aggregate_usage(
            [{"usage": {"tokens_in": 7, "tokens_out": 3, "cost_usd": 0.5}, "cost_usd": 9.0}]
        )
        self.assertEqual(total.tokens_in, 7)
        self.assertEqual(total.tokens_out, 3)
        self.assertAlmostEqual(total.cost_usd, 0.5)

    def test_prompt_token_aliases_are_accepted(self) -> None:
        total = aggregate_usage(
            [{"prompt_tokens": 11, "completion_tokens": 4, "cost": 0.02}]
        )
        self.assertEqual(total.tokens_in, 11)
        self.assertEqual(total.tokens_out, 4)
        self.assertAlmostEqual(total.cost_usd, 0.02)

    def test_unknown_values_are_ignored(self) -> None:
        total = aggregate_usage([{}, {"cost_usd": None}, {"cost_usd": "not-a-number"}, None])
        self.assertEqual(total.total_usd, 0.0)

    def test_billing_source_and_transport_are_merged(self) -> None:
        total = aggregate_usage(
            [
                {"cost_usd": 0.1, "billing_source": "go", "transport": "opencode_go"},
                {"cost_usd": 0.2, "billing_source": "balance", "transport": "opencode_payg"},
            ]
        )
        self.assertEqual(total.billing_source, "balance,go")
        self.assertEqual(total.transport, "opencode_go,opencode_payg")

    def test_object_records_are_aggregated(self) -> None:
        @dataclass
        class Row:
            cost_usd: float
            allowance_usd: float

        total = aggregate_usage([Row(0.1, 0.2)])
        self.assertAlmostEqual(total.total_usd, 0.3)

    def test_plain_number_is_treated_as_cost(self) -> None:
        allowed, spent, _ = check_daily_budget([0.25], 0.5)
        self.assertTrue(allowed)
        self.assertEqual(spent, 0.25)

    def test_single_mapping_is_accepted(self) -> None:
        allowed, spent, _ = check_daily_budget({"cost_usd": 0.25}, 0.5)
        self.assertTrue(allowed)
        self.assertEqual(spent, 0.25)

    def test_single_usage_object_is_accepted(self) -> None:
        total = aggregate_usage(
            LLMResponse(text="{}", model="m", cost_usd=0.2, allowance_usd=0.1)
        )
        self.assertAlmostEqual(total.total_usd, 0.3)
        self.assertEqual(total.calls, 1)

    def test_object_with_usage_attribute_is_accepted(self) -> None:
        @dataclass
        class OutcomeLike:
            usage: object

        total = aggregate_usage([OutcomeLike(LLMResponse(text="{}", model="m", cost_usd=0.4))])
        self.assertAlmostEqual(total.total_usd, 0.4)


if __name__ == "__main__":
    unittest.main()
