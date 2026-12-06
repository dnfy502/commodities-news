"""Direction consistency guard: pure matrix, orchestration and email defence."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

import _support as support  # noqa: F401

from commodities.jobs.cycle import build_alert_message
from commodities.llm import run_analysis
from commodities.llm.direction import direction_conflict, direction_word, instrument_terms
from commodities.models import ContextPack, Trigger
from test_llm_support import FIXTURES, QueueClient, config, draft_json, verifier_json

UTC = timezone.utc


def pack_with_move(move_pct: float) -> ContextPack:
    data = json.loads((FIXTURES / "context_pack.json").read_text(encoding="utf-8"))
    data["trigger"]["move_pct"] = move_pct
    return ContextPack.from_dict(data)


def trigger_for(move_pct: float) -> Trigger:
    return Trigger(
        instrument="gold",
        kind="price",
        window_start_utc=datetime(2026, 11, 18, 2, 30, tzinfo=UTC),
        window_end_utc=datetime(2026, 11, 18, 3, 0, tzinfo=UTC),
        return_pct=move_pct,
        threshold_used=0.6,
        status="alerted",
    )


class DirectionGuardMatrixTests(unittest.TestCase):
    def _conflict(self, text: str, move_pct: float, **kwargs):
        return direction_conflict(
            text,
            instrument="gold",
            display_name="Gold",
            aliases=("xau", "bullion"),
            move_pct=move_pct,
            **kwargs,
        )

    def test_live_bullet_contradicts_a_positive_move(self) -> None:
        text = "gold fell as the dollar index strengthened, matching the direction of the move"
        conflict = self._conflict(text, 0.9)
        self.assertIsNotNone(conflict)
        assert conflict is not None
        self.assertEqual(
            conflict.message,
            "Direction mismatch: gold fell as the dollar index strengthened, matching the "
            "direction of the move contradicts the trigger move of +0.9%.",
        )

    def test_correct_positive_direction_passes(self) -> None:
        self.assertIsNone(self._conflict("gold rose as the dollar weakened", 0.9))

    def test_correct_negative_direction_passes(self) -> None:
        self.assertIsNone(self._conflict("gold fell as the dollar strengthened", -1.4))

    def test_instrument_without_a_direction_word_is_not_judged(self) -> None:
        self.assertIsNone(self._conflict("gold traded sideways in the window", 0.9))
        self.assertIsNone(self._conflict("Gold was mentioned without a move verb", 0.9))

    def test_other_instrument_is_not_judged_for_the_trigger(self) -> None:
        self.assertIsNone(
            self._conflict("silver fell as the dollar strengthened", 0.9)
        )

    def test_both_directions_are_judged_by_the_word_nearest_the_instrument(self) -> None:
        self.assertIsNotNone(self._conflict("the dollar rose while gold fell", 0.9))
        self.assertIsNone(self._conflict("the dollar fell while gold rose", 0.9))

    def test_direction_beyond_the_window_is_not_judged(self) -> None:
        text = (
            "gold was steady through the open and then after a long quiet stretch "
            "in the session the dollar index strengthened"
        )
        self.assertIsNone(self._conflict(text, 0.9))

    def test_alias_and_display_name_are_instrument_words(self) -> None:
        self.assertIsNotNone(self._conflict("bullion fell in early trade", 0.9))
        self.assertIsNotNone(self._conflict("XAU slipped in early trade", 0.9))

    def test_zero_move_is_never_judged(self) -> None:
        self.assertIsNone(self._conflict("gold fell sharply", 0.0))

    def test_instrument_terms_are_normalised(self) -> None:
        self.assertEqual(
            instrument_terms("crude_oil", "Crude Oil", ("wti",)),
            {"crude", "oil", "wti"},
        )

    def test_nearest_word_helper_is_deterministic(self) -> None:
        terms = instrument_terms("gold")
        self.assertEqual(direction_word("gold rose", terms), ("up", "gold"))
        self.assertEqual(direction_word("gold fell", terms), ("down", "gold"))


class OrchestrationGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = config()

    def _run(self, context: ContextPack, analyst_items, verifier_items):
        analyst = QueueClient(analyst_items, model="model-analyst", name="analyst-client")
        verifier = QueueClient(verifier_items, model="model-verifier", name="verifier-client")
        return (
            run_analysis(
                context,
                config=self.config,
                analyst_client=analyst,
                verifier_client=verifier,
                session_id="ses_01DIRECTION0000000000000000",
            ),
            analyst,
            verifier,
        )

    def test_live_style_pass_is_failed_and_falls_back_safely(self) -> None:
        bullet = (
            "Gold fell as the dollar index strengthened, matching the direction "
            "of the move [H1]"
        )
        claim = (
            "Gold fell as the dollar index strengthened, matching the direction "
            "of the move."
        )
        outcome, analyst, verifier = self._run(
            pack_with_move(0.9),
            [draft_json(claim=claim), draft_json(claim=claim)],
            [verifier_json(bullets=(bullet,)), verifier_json(bullets=(bullet,))],
        )
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.verdict, "fail")
        self.assertTrue(outcome.fallback_used)
        self.assertTrue(outcome.no_clear_driver)
        self.assertIsNotNone(outcome.verifier)
        assert outcome.verifier is not None
        self.assertEqual(outcome.verifier.verdict, "fail")
        self.assertIn("Direction mismatch", outcome.failure_reason)
        self.assertIn("+0.9%", outcome.failure_reason)
        self.assertEqual(outcome.retries, 1)
        self.assertEqual(len(analyst.requests), 2)
        self.assertIn("Direction mismatch", analyst.requests[1].user)
        self.assertIn("+0.9%", analyst.requests[1].user)
        # The contradictory bullet is retained only in the audit trail.
        self.assertEqual(verifier.requests[0].model, "model-verifier")

    def test_retry_with_the_correct_direction_passes(self) -> None:
        bad = "Gold fell as the dollar strengthened [H1]"
        good = "Gold rose as the dollar weakened [H1]"
        outcome, analyst, _ = self._run(
            pack_with_move(0.9),
            [draft_json(claim="Gold fell as the dollar strengthened."), draft_json(claim=good)],
            [verifier_json(bullets=(bad,)), verifier_json(bullets=(good,))],
        )
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.verdict, "pass")
        self.assertFalse(outcome.fallback_used)
        self.assertEqual(outcome.retries, 1)
        self.assertEqual(outcome.bullets, (good,))
        self.assertEqual(len(analyst.requests), 2)

    def test_correct_direction_draft_passes_on_the_first_attempt(self) -> None:
        good = "Gold rose as the dollar weakened [H1]"
        outcome, _, _ = self._run(
            pack_with_move(0.9),
            [draft_json(claim="Gold rose as the dollar weakened.")],
            [verifier_json(bullets=(good,))],
        )
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.bullets, (good,))
        self.assertEqual(outcome.retries, 0)

    def test_negative_trigger_accepts_a_fall(self) -> None:
        good = "Gold fell as the dollar strengthened [H1]"
        outcome, _, _ = self._run(
            pack_with_move(-1.4),
            [draft_json(claim="Gold fell as the dollar strengthened.")],
            [verifier_json(bullets=(good,))],
        )
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.bullets, (good,))

    def test_instrument_without_direction_passes(self) -> None:
        neutral = "Gold traded sideways through the window [H1]"
        outcome, _, _ = self._run(
            pack_with_move(0.9),
            [draft_json(claim="Gold traded sideways through the window.")],
            [verifier_json(bullets=(neutral,))],
        )
        self.assertTrue(outcome.ok)

    def test_silver_in_a_gold_trigger_is_not_judged_for_gold(self) -> None:
        silver = "Silver fell as the dollar strengthened [H1]"
        outcome, _, _ = self._run(
            pack_with_move(0.9),
            [draft_json(claim="Silver fell as the dollar strengthened.")],
            [verifier_json(bullets=(silver,))],
        )
        self.assertTrue(outcome.ok)


class AlertDefenceTests(unittest.TestCase):
    def _config(self) -> SimpleNamespace:
        return SimpleNamespace(
            instruments={
                "gold": SimpleNamespace(display_name="Gold", aliases=("xau",)),
            },
            recipients=SimpleNamespace(
                to=("reader@example.com",), sender="sender@example.com"
            ),
            limits=SimpleNamespace(),
        )

    def test_contradictory_bullet_never_reaches_the_body(self) -> None:
        pack = pack_with_move(0.9)
        outcome = SimpleNamespace(
            ok=True,
            bullets=("Gold fell as the dollar index strengthened [H1]",),
            draft=SimpleNamespace(unknowns=()),
            failure_kind="",
        )
        message = build_alert_message(
            self._config(),
            trigger=trigger_for(0.9),
            pack=pack,
            outcome=outcome,
            analysis_id=1,
        )
        self.assertEqual(message.subject, "[Commodities] Gold +0.9% in 30 min | driver: unclear")
        self.assertNotIn("Gold fell", message.body)
        self.assertNotIn("LIKELY DRIVER", message.body)
        self.assertIn("No supported driver was found", " ".join(message.body.split()))

    def test_valid_bullet_survives_when_another_is_contradictory(self) -> None:
        pack = pack_with_move(0.9)
        outcome = SimpleNamespace(
            ok=True,
            bullets=(
                "Gold fell as the dollar strengthened [H1]",
                "Gold rose as the dollar weakened [H2]",
            ),
            draft=SimpleNamespace(unknowns=()),
            failure_kind="",
        )
        message = build_alert_message(
            self._config(),
            trigger=trigger_for(0.9),
            pack=pack,
            outcome=outcome,
            analysis_id=1,
        )
        self.assertIn("Gold rose as the dollar weakened", message.body)
        self.assertNotIn("Gold fell", message.body)
        self.assertIn("| driver: ", message.subject)
        self.assertNotEqual(message.subject, "[Commodities] Gold +0.9% in 30 min | driver: unclear")


    def test_contradiction_plus_numeric_bullet_still_renders_no_clear(self) -> None:
        pack = pack_with_move(0.9)
        outcome = SimpleNamespace(
            ok=True,
            bullets=(
                "Gold fell as the dollar strengthened [H1]",
                "Gold rose nine percent [H2]",
            ),
            draft=SimpleNamespace(unknowns=()),
            failure_kind="",
        )
        message = build_alert_message(
            self._config(),
            trigger=trigger_for(0.9),
            pack=pack,
            outcome=outcome,
            analysis_id=1,
        )
        self.assertEqual(message.subject, "[Commodities] Gold +0.9% in 30 min | driver: unclear")
        self.assertIn("No supported driver was found", " ".join(message.body.split()))
        self.assertNotIn("nine percent", message.body)
        self.assertNotIn("Gold fell", message.body)


if __name__ == "__main__":
    unittest.main()
