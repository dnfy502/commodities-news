from __future__ import annotations

import json
import unittest

import _support as support

from commodities.llm import parse_verifier
from commodities.models import ContextPack, ContractError, VerifierResult

FIXTURES = support.ROOT / "fixtures" / "llm"


def pack() -> ContextPack:
    return ContextPack.from_json((FIXTURES / "context_pack.json").read_text(encoding="utf-8"))


class VerifierParsingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.context = pack()
        self.pass_text = (FIXTURES / "verifier_pass.json").read_text(encoding="utf-8")

    def test_pass_path(self) -> None:
        result = parse_verifier(self.pass_text, self.context)
        self.assertEqual(result.verdict, "pass")
        self.assertEqual(result.issues, ())
        self.assertEqual(len(result.bullets), 2)

    def test_fail_path_with_issues(self) -> None:
        text = json.dumps(
            {
                "verdict": "fail",
                "issues": [{"claim": "Gold fell on the Fed statement.", "problem": "Direction is unsupported."}],
                "bullets": [],
            }
        )
        result = parse_verifier(text, self.context)
        self.assertEqual(result.verdict, "fail")
        self.assertEqual(result.issues[0].claim, "Gold fell on the Fed statement.")

    def test_fenced_json_is_tolerated(self) -> None:
        result = parse_verifier("```json\n" + self.pass_text + "\n```", self.context)
        self.assertEqual(result.verdict, "pass")

    def test_prose_wrapped_fails(self) -> None:
        with self.assertRaises(ContractError):
            parse_verifier("Verifier result:\n" + self.pass_text, self.context)

    def test_missing_verdict_fails(self) -> None:
        with self.assertRaises(ContractError):
            parse_verifier(json.dumps({"issues": [], "bullets": []}), self.context)

    def test_bad_verdict_enum_fails(self) -> None:
        with self.assertRaises(ContractError) as caught:
            parse_verifier(json.dumps({"verdict": "maybe", "issues": [], "bullets": []}), self.context)
        self.assertIn("verdict", str(caught.exception))

    def test_pass_without_bullets_fails(self) -> None:
        with self.assertRaises(ContractError) as caught:
            parse_verifier(json.dumps({"verdict": "pass", "issues": [], "bullets": []}), self.context)
        self.assertIn("no bullets", str(caught.exception))

    def test_unknown_bullet_citation_fails(self) -> None:
        text = json.dumps(
            {
                "verdict": "pass",
                "issues": [],
                "bullets": ["A claim whose source is not in the pack [H9]."],
            }
        )
        with self.assertRaises(ContractError) as caught:
            parse_verifier(text, self.context)
        self.assertIn("H9", str(caught.exception))

    def test_known_bullet_citations_pass(self) -> None:
        text = json.dumps(
            {
                "verdict": "pass",
                "issues": [],
                "bullets": ["Two supported claims [H1, E1].", "One more [D1]."],
            }
        )
        result = parse_verifier(text, self.context)
        self.assertEqual(len(result.bullets), 2)

    def test_non_id_brackets_are_ignored(self) -> None:
        text = json.dumps(
            {
                "verdict": "pass",
                "issues": [],
                "bullets": ["A supported claim [see note] [H1]."],
            }
        )
        result = parse_verifier(text, self.context)
        self.assertEqual(result.verdict, "pass")

    def test_fail_without_issues_is_still_a_valid_result(self) -> None:
        result = parse_verifier(json.dumps({"verdict": "fail"}), self.context)
        self.assertEqual(result.verdict, "fail")
        self.assertEqual(result.issues, ())

    def test_missing_optional_fields_default(self) -> None:
        result = parse_verifier(json.dumps({"verdict": "fail"}), self.context)
        self.assertIsInstance(result, VerifierResult)
        self.assertEqual(result.bullets, ())

    def test_parse_without_pack_skips_citation_guard(self) -> None:
        text = json.dumps(
            {"verdict": "pass", "issues": [], "bullets": ["Unchecked [H9]."]}
        )
        result = parse_verifier(text)
        self.assertEqual(result.verdict, "pass")


if __name__ == "__main__":
    unittest.main()
