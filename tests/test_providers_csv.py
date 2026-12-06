from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import _support as support

from commodities.config import load_config
from commodities.models import (
    AnalystDraft,
    ContextDataPoint,
    ContextEvent,
    ContextItem,
    ContextPack,
    ContextPrice,
    ContextTrigger,
    EmailMessage,
    VerifierResult,
)
from commodities.providers import (
    CsvReplayProvider,
    KiteProvider,
    NullMailer,
    StubLLM,
    build_llm_client,
    build_mailer,
)
from commodities.providers.llm import LLMRequest
from commodities.providers.prices import PriceProvider
from commodities.timeutil import parse_utc

FIXTURES = support.ROOT / "fixtures"


def sample_pack() -> ContextPack:
    return ContextPack(
        trigger=ContextTrigger(
            instrument="gold",
            move_pct=-1.4,
            window_start_utc=parse_utc("2026-11-18T02:30:00Z"),
            window_end_utc=parse_utc("2026-11-18T03:00:00Z"),
        ),
        prices=(
            ContextPrice("silver", -2.1),
            ContextPrice("copper", -0.4),
            ContextPrice("crude", 0.1),
        ),
        items=(
            ContextItem(
                id="H1",
                source="Synthetic Wire",
                pub_utc=parse_utc("2026-11-18T02:22:00Z"),
                seen_utc=parse_utc("2026-11-18T02:31:00Z"),
                title="Fed officials signal slower tightening",
                text="Synthetic description.",
            ),
        ),
        data=(
            ContextDataPoint(
                id="D1",
                series="COMEX gold registered stocks",
                value=1234.5,
                as_of_utc=parse_utc("2026-11-17T00:00:00Z"),
                unit="oz",
                change=-12.0,
                source="CME",
            ),
        ),
        events=(
            ContextEvent(id="E1", name="FOMC statement", time_utc=parse_utc("2026-11-18T02:00:00Z")),
        ),
    )


class CsvProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = CsvReplayProvider(FIXTURES / "prices")

    def test_discovers_four_fixtures(self) -> None:
        self.assertEqual(
            self.provider.available_instruments(),
            ["copper", "crude", "gold", "silver"],
        )

    def test_parses_500_bars_and_skips_comments(self) -> None:
        bars = self.provider.bars("gold")
        self.assertEqual(len(bars), 500)
        self.assertEqual(bars[0].ts_utc, parse_utc("2026-11-09T00:00:00Z"))
        self.assertEqual(bars[-1].ts_utc, parse_utc("2026-11-10T17:35:00Z"))
        self.assertEqual(bars[0].source, "csv_replay")
        self.assertTrue(all(bars[i].ts_utc < bars[i + 1].ts_utc for i in range(len(bars) - 1)))

    def test_gold_has_known_30_minute_move(self) -> None:
        bars = self.provider.bars("gold")
        returns = [
            (bars[index].close / bars[index - 6].close - 1.0) * 100.0
            for index in range(6, len(bars))
        ]
        best = max(returns)
        self.assertGreaterEqual(best, 1.0)
        self.assertLess(best, 2.5)
        index = returns.index(best) + 6
        self.assertEqual(bars[index].ts_utc, parse_utc("2026-11-10T01:25:00Z"))

    def test_other_fixtures_have_no_large_move(self) -> None:
        for instrument in ("silver", "copper", "crude"):
            bars = self.provider.bars(instrument)
            best = max(
                abs((bars[index].close / bars[index - 6].close - 1.0) * 100.0)
                for index in range(6, len(bars))
            )
            self.assertLess(best, 1.0, instrument)

    def test_latest_ticks_follow_input_order(self) -> None:
        ticks = self.provider.latest_ticks(["crude", "gold"])
        self.assertEqual([tick.instrument for tick in ticks], ["crude", "gold"])
        self.assertEqual(ticks[0].ts_utc, parse_utc("2026-11-10T17:35:00Z"))
        self.assertEqual(ticks[0].price, self.provider.bars("crude")[-1].close)

    def test_range_is_inclusive(self) -> None:
        start = parse_utc("2026-11-10T01:00:00Z")
        end = parse_utc("2026-11-10T01:30:00Z")
        bars = self.provider.bars("gold", start, end)
        self.assertEqual(len(bars), 7)
        self.assertEqual(bars[0].ts_utc, start)
        self.assertEqual(bars[-1].ts_utc, end)

    def test_missing_instrument_raises(self) -> None:
        with self.assertRaises(FileNotFoundError):
            self.provider.bars("platinum")
        with self.assertRaises(ValueError):
            self.provider.bars("../gold")

    def test_protocol_shape(self) -> None:
        self.assertIsInstance(self.provider, PriceProvider)


class StubLlmTests(unittest.TestCase):
    def setUp(self) -> None:
        self.llm = StubLLM(model="stub-test")
        self.pack = sample_pack()
        self.user = "CONTEXT PACK:\n" + self.pack.to_json()

    def test_analyst_response_is_schema_valid_and_cites_pack(self) -> None:
        response = self.llm.complete_json(
            LLMRequest(
                system="You explain why a commodity price moved, using only the context pack.",
                user=self.user,
                model="stub-analyst",
            )
        )
        draft = AnalystDraft.from_json(response.text)
        self.assertFalse(draft.no_clear_driver)
        self.assertEqual(draft.drivers[0].cites, ("H1",))
        self.assertEqual(draft.drivers[0].timing, "before")
        self.assertEqual(response.model, "stub-analyst")
        self.assertGreater(response.tokens_in, 0)
        self.assertGreater(response.tokens_out, 0)

    def test_analyst_is_deterministic(self) -> None:
        request = LLMRequest(system="analyst", user=self.user, model="stub")
        first = self.llm.complete_json(request)
        second = self.llm.complete_json(request)
        self.assertEqual(first.text, second.text)

    def test_analyst_without_context_says_no_clear_driver(self) -> None:
        response = self.llm.complete_json(
            LLMRequest(system="analyst", user="No context here.", model="stub")
        )
        draft = AnalystDraft.from_json(response.text)
        self.assertTrue(draft.no_clear_driver)
        self.assertEqual(draft.drivers, ())

    def test_verifier_passes_a_supported_draft(self) -> None:
        draft = AnalystDraft.from_json(
            self.llm.complete_json(
                LLMRequest(system="analyst", user=self.user, model="stub")
            ).text
        )
        response = self.llm.complete_json(
            LLMRequest(
                system="You are a strict fact-checker. Return JSON only.",
                user=self.user + "\nDRAFT:\n" + draft.to_json(),
                model="stub-verifier",
            )
        )
        result = VerifierResult.from_json(response.text)
        self.assertEqual(result.verdict, "pass")
        self.assertTrue(result.bullets)
        self.assertIn("H1", result.bullets[0])

    def test_verifier_rejects_unknown_citation(self) -> None:
        bad = AnalystDraft.from_dict(
            {
                "no_clear_driver": False,
                "summary": "A claim.",
                "drivers": [
                    {
                        "rank": 1,
                        "claim": "Unsupported claim.",
                        "cites": ["H9"],
                        "timing": "before",
                        "confidence": "high",
                    }
                ],
                "other_instruments": "",
                "unknowns": [],
            }
        )
        response = self.llm.complete_json(
            LLMRequest(
                system="You are a strict fact-checker.",
                user=self.user + "\nDRAFT:\n" + bad.to_json(),
                model="stub-verifier",
            )
        )
        result = VerifierResult.from_json(response.text)
        self.assertEqual(result.verdict, "fail")
        self.assertIn("H9", result.issues[0].problem)


class MailerTests(unittest.TestCase):
    def test_null_mailer_writes_eml_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mailer = NullMailer(Path(tmp) / "outbox", sender="sender@example.com")
            message = EmailMessage(
                kind="alert",
                subject="[Commodities] Gold -1.4% in 30 min | driver: Fed",
                body="MOVE\n- Gold -1.4% (30 min to 21:35 IST)",
                recipients=("reader@example.com", "second@example.com"),
                analysis_id=7,
            )
            result = mailer.send(message)
            self.assertEqual(result.status, "dry_run")
            self.assertIsNotNone(result.path)
            assert result.path is not None
            self.assertTrue(result.path.is_file())
            raw = result.path.read_text(encoding="utf-8")
            self.assertIn("Subject: [Commodities] Gold -1.4% in 30 min | driver: Fed", raw)
            self.assertIn("To: reader@example.com, second@example.com", raw)
            self.assertIn("X-Commodities-Dry-Run: true", raw)
            self.assertIn("Gold -1.4%", raw)
            self.assertEqual(message.status, "dry_run")
            self.assertEqual(len(list((Path(tmp) / "outbox").glob("*.eml"))), 1)


class FactoryTests(unittest.TestCase):
    def _config(self, data: dict):
        with tempfile.TemporaryDirectory() as tmp:
            path = support.write_config(Path(tmp), data)
            return load_config(path, load_env=False)

    def test_stub_llm_selected_by_config(self) -> None:
        client = build_llm_client(self._config(support.config_dict()))
        self.assertIsInstance(client, StubLLM)

    def test_anthropic_is_not_implemented_in_foundation(self) -> None:
        data = support.config_dict()
        data["llm"]["provider"] = "anthropic"
        data["llm"]["base_url"] = "https://api.anthropic.com"
        with self.assertRaises(NotImplementedError) as caught:
            build_llm_client(self._config(data))
        self.assertIn("phase 5", str(caught.exception))

    def test_mailer_null_and_dry_run_smtp_both_write_files(self) -> None:
        config = self._config(support.config_dict())
        self.assertIsInstance(build_mailer(config, dry_run=False), NullMailer)
        self.assertIsInstance(build_mailer(config, dry_run=True), NullMailer)
        data = support.config_dict()
        data["mail"]["provider"] = "smtp"
        smtp_config = self._config(data)
        self.assertIsInstance(build_mailer(smtp_config, dry_run=True), NullMailer)
        with self.assertRaises(NotImplementedError):
            build_mailer(smtp_config, dry_run=False)


class KiteStubTests(unittest.TestCase):
    def test_constructor_is_safe_but_data_methods_raise(self) -> None:
        provider = KiteProvider(api_key="k", api_secret="s", access_token="t")
        self.assertIn("redacted", repr(provider))
        with self.assertRaises(NotImplementedError) as caught:
            provider.latest_ticks(["gold"])
        self.assertIn("phase 2", str(caught.exception))
        with self.assertRaises(NotImplementedError):
            provider.bars("gold")


if __name__ == "__main__":
    unittest.main()
