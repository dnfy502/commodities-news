from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _support as support

from commodities.config import AppConfig, ConfigError, config_root, load_config, load_dotenv


class SeedConfigTests(unittest.TestCase):
    def test_seed_config_loads_and_matches_spec(self) -> None:
        with mock.patch.dict(os.environ, {"COMMODITIES_DB": ""}):
            config = load_config(support.ROOT / "config" / "config.yaml", load_env=False)
        self.assertEqual(set(config.instruments), {"gold", "silver", "copper", "crude"})
        self.assertEqual(config.instruments["gold"].floor_pct, 0.6)
        self.assertEqual(config.instruments["silver"].floor_pct, 1.2)
        self.assertEqual(config.instruments["copper"].floor_pct, 1.0)
        self.assertEqual(config.instruments["crude"].floor_pct, 1.5)
        self.assertEqual(config.instruments["gold"].cooldown_minutes, 60)
        self.assertEqual(config.instruments["gold"].session.start, "09:00")
        self.assertEqual(config.instruments["gold"].session.end, "23:30")
        self.assertEqual(config.instruments["gold"].session.timezone, "Asia/Kolkata")
        self.assertEqual(config.instruments["gold"].kite_underlying, "GOLD")
        self.assertEqual(config.instruments["silver"].kite_underlying, "SILVER")
        self.assertEqual(config.instruments["copper"].kite_underlying, "COPPER")
        self.assertEqual(config.instruments["crude"].kite_underlying, "CRUDEOIL")
        self.assertEqual(len(config.feeds), 68)
        self.assertEqual(len(config.enabled_feeds()), 36)
        self.assertEqual(config.limits.context_token_cap, 24000)
        self.assertEqual(config.limits.emails_per_day, 12)
        self.assertEqual(config.limits.llm_spend_cap_usd_per_day, 1.0)
        self.assertEqual(config.limits.daily_llm_budget_usd, 1.0)
        self.assertEqual(config.schedule.morning_brief, "08:30")
        self.assertEqual(config.schedule.evening_brief, "22:00")
        self.assertEqual(config.schedule.heartbeat, "09:00")
        self.assertEqual(config.recipients.sender, "sender@example.com")
        self.assertEqual(
            list(config.recipients.to),
            [
                "recipient1@example.com",
                "recipient2@example.com",
                "recipient3@example.com",
            ],
        )
        self.assertEqual(config.llm.provider, "opencode_go")
        self.assertEqual(config.llm.base_url, "https://opencode.ai/inference/go")
        self.assertEqual(config.llm.model_analyst, "deepseek-v4.1-flash")
        self.assertEqual(config.llm.model_verifier, "deepseek-v4.1-flash")
        self.assertEqual(config.llm.model_analyst, config.models.analyst)
        self.assertEqual(config.llm.model_verifier, config.models.verifier)
        self.assertEqual(config.llm.temperature, 0)
        self.assertEqual(config.llm.max_tokens, 262144)
        self.assertEqual(config.llm.timeout_seconds, 120)
        self.assertEqual(config.llm.max_retries, 1)
        self.assertEqual(config.llm.transport_retries, 1)
        self.assertTrue(config.llm.verifier_enabled)
        self.assertEqual(config.llm.api_key_env, "OPENCODE_API_KEY")
        self.assertEqual(config.mail.configured_provider, "auto")
        self.assertIn(config.mail.provider, ("null", "smtp"))
        self.assertEqual(config.mail.smtp.host, "smtp.gmail.com")
        self.assertEqual(config.mail.smtp.password_env, "GMAIL_APP_PASSWORD")
        self.assertEqual(config.prices.provider, "kite")
        self.assertEqual(config.prices.fixtures_dir, support.ROOT / "fixtures" / "prices")
        self.assertEqual(config.prices.initial_lookback_days, 30)
        self.assertEqual(config.prices.overlap_minutes, 60)
        self.assertEqual(config.paths.db, support.ROOT / "var" / "commodities.db")
        self.assertEqual(config.paths.fixtures_dir, support.ROOT / "fixtures")
        self.assertTrue(config.memory.enabled)
        self.assertEqual(config.memory.episodic_ttl_days, 14)
        self.assertEqual(config.memory.transient_ttl_days, 3)
        self.assertEqual(config.memory.structural_stale_days, 45)
        self.assertEqual(config.memory.max_pack_facts, 0)
        self.assertEqual(config.memory.token_cap, 20000)
        self.assertEqual(config.memory.bootstrap_days, 14)
        self.assertEqual(config.memory.bootstrap_max_items, 60)
        self.assertEqual(config.memory.max_items_per_cycle, 40)
        self.assertEqual(config.memory.markdown_path, support.ROOT / "var" / "state" / "memory.md")

    def test_opencode_output_budget_is_large_enough_for_a_full_draft(self) -> None:
        with mock.patch.dict(os.environ, {"COMMODITIES_DB": ""}):
            config = load_config(support.ROOT / "config" / "config.yaml", load_env=False)
        self.assertIn(config.llm.provider, ("opencode_go", "opencode_payg"))
        # A live replay truncated the analyst at 2048 output tokens
        # (finish_reason=length).  OpenCode providers must leave a very large
        # ceiling; reasoning tokens count against this budget.
        self.assertGreaterEqual(config.llm.max_tokens, 262144)

    def test_seed_feed_verdicts_are_respected(self) -> None:
        with mock.patch.dict(os.environ, {"COMMODITIES_DB": ""}):
            config = load_config(support.ROOT / "config" / "config.yaml", load_env=False)
        by_name = {feed.name: feed for feed in config.feeds}
        self.assertTrue(by_name["fed_monetary"].enabled)
        self.assertEqual(by_name["fed_monetary"].role, "official")
        self.assertTrue(by_name["oilprice_main"].enabled)
        self.assertFalse(by_name["googlenews_gold"].enabled)
        self.assertIn("BLOCKED", by_name["googlenews_gold"].reason)
        self.assertFalse(by_name["moneycontrol_commodities"].enabled)
        self.assertIn("STALE", by_name["moneycontrol_commodities"].reason)
        self.assertFalse(by_name["kitco_rss"].enabled)
        self.assertIn("DEAD", by_name["kitco_rss"].reason)
        self.assertFalse(by_name["businessrecorder_commodities"].enabled)
        self.assertIn("UNREACHABLE", by_name["businessrecorder_commodities"].reason)


class ValidationTests(unittest.TestCase):
    def _load(self, data: dict) -> AppConfig:
        with tempfile.TemporaryDirectory() as tmp:
            path = support.write_config(Path(tmp), data)
            return load_config(path, load_env=False)

    def test_unknown_key_is_actionable(self) -> None:
        data = support.config_dict()
        data["instruments"]["gold"]["floor"] = 0.5
        with self.assertRaises(ConfigError) as caught:
            self._load(data)
        message = str(caught.exception)
        self.assertIn("unknown key", message)
        self.assertIn("floor", message)
        self.assertIn("floor_pct", message)

    def test_missing_required_key_is_actionable(self) -> None:
        data = support.config_dict()
        del data["instruments"]["gold"]["cooldown_minutes"]
        with self.assertRaises(ConfigError) as caught:
            self._load(data)
        self.assertIn("missing required key 'cooldown_minutes'", str(caught.exception))

    def test_invalid_feed_role(self) -> None:
        data = support.config_dict()
        data["feeds"][0]["role"] = "blog"
        with self.assertRaises(ConfigError) as caught:
            self._load(data)
        self.assertIn("wire, official or context", str(caught.exception))

    def test_unknown_top_level_key(self) -> None:
        data = support.config_dict()
        data["providers"] = {}
        with self.assertRaises(ConfigError) as caught:
            self._load(data)
        self.assertIn("unknown key", str(caught.exception))
        self.assertIn("providers", str(caught.exception))

    def test_models_and_llm_model_disagreement(self) -> None:
        data = support.config_dict()
        data["llm"]["model_analyst"] = "different-model"
        with self.assertRaises(ConfigError) as caught:
            self._load(data)
        self.assertIn("disagrees", str(caught.exception))

    def test_yaml_null_mail_provider_means_null_mailer(self) -> None:
        data = support.config_dict()
        data["mail"]["provider"] = None
        config = self._load(data)
        self.assertEqual(config.mail.provider, "null")

    def test_memory_block_is_optional_and_defaults_are_safe(self) -> None:
        data = support.config_dict()
        self.assertNotIn("memory", data)
        config = self._load(data)
        self.assertTrue(config.memory.enabled)
        self.assertEqual(config.memory.markdown_path.name, "memory.md")
        self.assertTrue(str(config.memory.markdown_path).endswith("var/state/memory.md"))

    def test_memory_block_parses_and_resolves_its_path(self) -> None:
        data = support.config_dict()
        data["memory"] = {
            "enabled": False,
            "episodic_ttl_days": 21,
            "transient_ttl_days": 2,
            "structural_stale_days": 60,
            "max_pack_facts": 4,
            "token_cap": 300,
            "bootstrap_days": 7,
            "bootstrap_max_items": 10,
            "max_items_per_cycle": 12,
            "markdown_path": "var/state/custom-memory.md",
        }
        config = self._load(data)
        self.assertFalse(config.memory.enabled)
        self.assertEqual(config.memory.episodic_ttl_days, 21)
        self.assertEqual(config.memory.transient_ttl_days, 2)
        self.assertEqual(config.memory.structural_stale_days, 60)
        self.assertEqual(config.memory.max_pack_facts, 4)
        self.assertEqual(config.memory.token_cap, 300)
        self.assertEqual(config.memory.bootstrap_days, 7)
        self.assertEqual(config.memory.bootstrap_max_items, 10)
        self.assertEqual(config.memory.max_items_per_cycle, 12)
        self.assertTrue(str(config.memory.markdown_path).endswith("var/state/custom-memory.md"))

    def test_unknown_memory_key_is_actionable(self) -> None:
        data = support.config_dict()
        data["memory"] = {"enabled": True, "ttl_days": 4}
        with self.assertRaises(ConfigError) as caught:
            self._load(data)
        self.assertIn("memory", str(caught.exception))
        self.assertIn("ttl_days", str(caught.exception))

    def test_invalid_memory_integer_is_rejected(self) -> None:
        data = support.config_dict()
        data["memory"] = {"enabled": True, "episodic_ttl_days": 0}
        with self.assertRaises(ConfigError) as caught:
            self._load(data)
        self.assertIn("episodic_ttl_days", str(caught.exception))

    def test_invalid_timezone(self) -> None:
        data = support.config_dict()
        data["schedule"]["timezone"] = "Mars/Olympus"
        with self.assertRaises(ConfigError) as caught:
            self._load(data)
        self.assertIn("timezone", str(caught.exception))

    def test_opencode_payg_defaults_and_required_key(self) -> None:
        data = support.config_dict()
        data["llm"] = {
            "provider": "opencode_payg",
            "model_analyst": data["models"]["analyst"],
            "model_verifier": data["models"]["verifier"],
        }
        config = self._load(data)
        self.assertEqual(config.llm.base_url, "https://opencode.ai/inference")
        self.assertEqual(config.llm.api_key_env, "OPENCODE_API_KEY")
        self.assertIn("OPENCODE_API_KEY", config.required_env_names())

    def test_opencode_go_defaults_are_used_when_llm_block_omits_them(self) -> None:
        data = support.config_dict()
        data["llm"] = {
            "provider": "opencode_go",
            "model_analyst": data["models"]["analyst"],
            "model_verifier": data["models"]["verifier"],
        }
        config = self._load(data)
        self.assertEqual(config.llm.base_url, "https://opencode.ai/inference/go")
        self.assertEqual(config.llm.api_key_env, "OPENCODE_API_KEY")

    def test_auto_mail_resolves_null_without_credentials(self) -> None:
        data = support.config_dict()
        data["mail"]["provider"] = "auto"
        with mock.patch.dict(
            os.environ, {"GMAIL_USER": "", "GMAIL_APP_PASSWORD": ""}, clear=False
        ):
            config = self._load(data)
        self.assertEqual(config.mail.configured_provider, "auto")
        self.assertEqual(config.mail.provider, "null")

    def test_auto_mail_resolves_smtp_with_credentials(self) -> None:
        data = support.config_dict()
        data["mail"]["provider"] = "auto"
        with mock.patch.dict(
            os.environ,
            {"GMAIL_USER": "sender@example.com", "GMAIL_APP_PASSWORD": "not-a-real-password"},
            clear=False,
        ):
            config = self._load(data)
        self.assertEqual(config.mail.configured_provider, "auto")
        self.assertEqual(config.mail.provider, "smtp")
        self.assertIn("GMAIL_USER", config.required_env_names())
        self.assertIn("GMAIL_APP_PASSWORD", config.required_env_names())

    def test_prices_section_is_parsed_and_validated(self) -> None:
        data = support.config_dict()
        data["prices"] = {
            "provider": "csv",
            "fixtures_dir": "fixtures/prices",
            "initial_lookback_days": 10,
            "overlap_minutes": 5,
        }
        config = self._load(data)
        self.assertEqual(config.prices.provider, "csv")
        self.assertTrue(config.prices.fixtures_dir.name == "prices")
        self.assertEqual(config.prices.initial_lookback_days, 10)
        self.assertEqual(config.prices.overlap_minutes, 5)

        data["prices"]["provider"] = "ftp"
        with self.assertRaises(ConfigError) as caught:
            self._load(data)
        self.assertIn("kite or csv", str(caught.exception))

    def test_api_key_env_must_be_a_name_not_a_secret(self) -> None:
        data = support.config_dict()
        data["llm"]["provider"] = "anthropic"
        data["llm"]["api_key_env"] = "${ANTHROPIC_API_KEY}"
        with self.assertRaises(ConfigError) as caught:
            self._load(data)
        self.assertIn("not an environment variable name", str(caught.exception))


class EnvTests(unittest.TestCase):
    def test_env_expansion_and_path_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            data = support.config_dict()
            data["paths"]["db"] = "${TEST_DB_PATH}/nested/test.db"
            path = support.write_config(base, data)
            with mock.patch.dict(os.environ, {"TEST_DB_PATH": str(base)}):
                config = load_config(path, load_env=False)
            self.assertEqual(config.paths.db, base / "nested" / "test.db")
            self.assertEqual(config_root(path), base.resolve())

    def test_missing_env_var_without_default_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = support.config_dict()
            data["paths"]["db"] = "${DEFINITELY_NOT_SET_12345}/x.db"
            path = support.write_config(Path(tmp), data)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DEFINITELY_NOT_SET_12345", None)
                with self.assertRaises(ConfigError) as caught:
                    load_config(path, load_env=False)
            self.assertIn("DEFINITELY_NOT_SET_12345", str(caught.exception))

    def test_commodities_db_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            path = support.write_config(base, support.config_dict())
            target = base / "override.db"
            with mock.patch.dict(os.environ, {"COMMODITIES_DB": str(target)}):
                config = load_config(path, load_env=False)
            self.assertEqual(config.paths.db, target)

    def test_dotenv_loader_and_no_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text(
                "# comment\nCOMFROM_ONE=hello\nCOMFROM_QUOTED='a # b'\nCOMFROM_EMPTY=\nCOMFROM_EXISTING=replace\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"COMFROM_EXISTING": "keep"}):
                loaded = load_dotenv(path)
                self.assertEqual(loaded["COMFROM_ONE"], "hello")
                self.assertEqual(os.environ["COMFROM_ONE"], "hello")
                self.assertEqual(loaded["COMFROM_QUOTED"], "a # b")
                self.assertEqual(loaded["COMFROM_EMPTY"], "")
                self.assertEqual(os.environ["COMFROM_EXISTING"], "keep")


if __name__ == "__main__":
    unittest.main()
