from __future__ import annotations

import copy
import json
import unittest

import _support as support

from commodities.llm import context_ids, parse_analyst
from commodities.models import ContextPack, ContractError

FIXTURES = support.ROOT / "fixtures" / "llm"


def pack() -> ContextPack:
    return ContextPack.from_json((FIXTURES / "context_pack.json").read_text(encoding="utf-8"))


def base_draft() -> dict:
    return json.loads((FIXTURES / "analyst_pass.json").read_text(encoding="utf-8"))


def rendered(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False)


class AnalystParsingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.context = pack()

    def test_valid_draft_parses(self) -> None:
        draft = parse_analyst(rendered(base_draft()), self.context)
        self.assertFalse(draft.no_clear_driver)
        self.assertEqual(draft.drivers[0].cites, ("E1",))
        self.assertEqual(draft.drivers[0].timing, "before")
        self.assertEqual(draft.unknowns, ("The pack has no consensus forecast.",))

    def test_fenced_json_is_tolerated(self) -> None:
        fenced = "```json\n" + rendered(base_draft()) + "\n```"
        draft = parse_analyst(fenced, self.context)
        self.assertEqual(draft.drivers[0].rank, 1)

    def test_prose_wrapped_json_fails(self) -> None:
        with self.assertRaises(ContractError) as caught:
            parse_analyst("Here is the analysis:\n" + rendered(base_draft()), self.context)
        self.assertIn("analyst response", str(caught.exception).lower())

    def test_trailing_prose_fails(self) -> None:
        with self.assertRaises(ContractError):
            parse_analyst(rendered(base_draft()) + "\nHope this helps!", self.context)

    def test_empty_response_fails(self) -> None:
        with self.assertRaises(ContractError):
            parse_analyst("   ", self.context)

    def test_missing_required_fields_fail(self) -> None:
        for field_name in ("no_clear_driver", "summary"):
            data = base_draft()
            del data[field_name]
            with self.subTest(field=field_name):
                with self.assertRaises(ContractError):
                    parse_analyst(rendered(data), self.context)

    def test_bad_timing_enum_fails(self) -> None:
        data = base_draft()
        data["drivers"][0]["timing"] = "soon"
        with self.assertRaises(ContractError) as caught:
            parse_analyst(rendered(data), self.context)
        self.assertIn("timing", str(caught.exception))

    def test_bad_confidence_enum_fails(self) -> None:
        data = base_draft()
        data["drivers"][0]["confidence"] = "certain"
        with self.assertRaises(ContractError) as caught:
            parse_analyst(rendered(data), self.context)
        self.assertIn("confidence", str(caught.exception))

    def test_driver_with_no_cites_fails(self) -> None:
        data = base_draft()
        data["drivers"][0]["cites"] = []
        with self.assertRaises(ContractError) as caught:
            parse_analyst(rendered(data), self.context)
        self.assertIn("cite", str(caught.exception).lower())

    def test_unknown_citation_is_rejected(self) -> None:
        data = base_draft()
        data["drivers"][0]["cites"] = ["H1", "H99"]
        with self.assertRaises(ContractError) as caught:
            parse_analyst(rendered(data), self.context)
        message = str(caught.exception)
        self.assertIn("H99", message)
        self.assertIn("not present in the context pack", message)

    def test_data_and_event_citations_are_allowed(self) -> None:
        data = base_draft()
        data["drivers"][0]["cites"] = ["D1", "E1"]
        draft = parse_analyst(rendered(data), self.context)
        self.assertEqual(draft.drivers[0].cites, ("D1", "E1"))

    def test_obvious_price_prediction_in_summary_is_rejected(self) -> None:
        data = base_draft()
        data["summary"] = "Gold will rise to 5,000 next week as the dollar weakens."
        with self.assertRaises(ContractError) as caught:
            parse_analyst(rendered(data), self.context)
        self.assertIn("prediction", str(caught.exception))

    def test_obvious_price_prediction_in_driver_is_rejected(self) -> None:
        data = base_draft()
        data["drivers"][0]["claim"] = "Gold may fall further next month."
        with self.assertRaises(ContractError):
            parse_analyst(rendered(data), self.context)

    def test_price_target_is_rejected(self) -> None:
        data = base_draft()
        data["summary"] = "The analyst set a price target of 5,000."
        with self.assertRaises(ContractError):
            parse_analyst(rendered(data), self.context)

    def test_timing_honesty_and_scheduled_events_are_not_filtered(self) -> None:
        data = base_draft()
        data["summary"] = (
            "The late headline may be a consequence, not a cause. "
            "The Fed is scheduled to meet next week."
        )
        draft = parse_analyst(rendered(data), self.context)
        self.assertIn("consequence", draft.summary)

    def test_non_price_forward_looking_language_is_not_filtered(self) -> None:
        data = base_draft()
        data["summary"] = "The Fed will signal a rise in rates, according to the scheduled statement."
        draft = parse_analyst(rendered(data), self.context)
        self.assertIn("Fed", draft.summary)

    def test_unknowns_may_name_a_future_question(self) -> None:
        data = base_draft()
        data["unknowns"] = ["Whether gold will rise next week is outside the pack."]
        draft = parse_analyst(rendered(data), self.context)
        self.assertEqual(len(draft.unknowns), 1)

    def test_no_clear_driver_draft_with_no_drivers_parses(self) -> None:
        data = {
            "no_clear_driver": True,
            "summary": "No headline in the pack explains the move.",
            "drivers": [],
            "other_instruments": "",
            "unknowns": ["The pack has no consensus forecast."],
        }
        draft = parse_analyst(rendered(data), self.context)
        self.assertTrue(draft.no_clear_driver)
        self.assertEqual(draft.drivers, ())

    def test_parse_without_pack_skips_citation_guard(self) -> None:
        data = base_draft()
        data["drivers"][0]["cites"] = ["H99"]
        draft = parse_analyst(rendered(data))
        self.assertEqual(draft.drivers[0].cites, ("H99",))

    def test_context_ids_cover_items_data_events(self) -> None:
        self.assertEqual(context_ids(self.context), {"H1", "H2", "D1", "E1"})

    def test_guard_does_not_mutate_the_input(self) -> None:
        data = copy.deepcopy(base_draft())
        parse_analyst(rendered(data), self.context)
        self.assertEqual(data, base_draft())


if __name__ == "__main__":
    unittest.main()
