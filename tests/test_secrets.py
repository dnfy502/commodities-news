"""Tests for the canonical secrets interface and env-backed configuration."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _support as support

from commodities.config import ConfigError, load_config
from commodities.secrets import (
    SECRET_GROUPS,
    SecretError,
    Secrets,
    audit_env_file,
    candidate_env_files,
    load_env_files,
    parse_env_text,
    redact,
    resolve_env_file,
)


class RegistryTests(unittest.TestCase):
    def test_every_documented_group_is_present(self) -> None:
        for group in ("llm", "kite", "kite_autologin", "mail", "eia", "fred"):
            self.assertIn(group, SECRET_GROUPS)
        for name in (
            "OPENCODE_API_KEY",
            "KITE_API_KEY",
            "KITE_API_SECRET",
            "KITE_ACCESS_TOKEN",
            "KITE_USER_ID",
            "KITE_PASSWORD",
            "KITE_TOTP_KEY",
            "GMAIL_USER",
            "GMAIL_APP_PASSWORD",
            "MAIL_FROM",
            "MAIL_TO",
            "MAIL_CC",
            "EIA_API_KEY",
            "FRED_API_KEY",
        ):
            self.assertTrue(any(name in names for names in SECRET_GROUPS.values()), name)


class LoaderTests(unittest.TestCase):
    def test_process_env_wins_over_an_explicit_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            path.write_text("SECRETS_TEST=from-file\nOTHER=value\n", encoding="utf-8")
            target = {"SECRETS_TEST": "from-process"}
            loaded = load_env_files(
                path, include_user=False, environ=target, require_explicit=True
            )
            self.assertEqual(target["SECRETS_TEST"], "from-process")
            self.assertEqual(target["OTHER"], "value")
            self.assertEqual(loaded["SECRETS_TEST"], "from-file")

    def test_explicit_missing_file_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SecretError):
                load_env_files(
                    Path(tmp) / "missing", include_user=False, environ={}, require_explicit=True
                )

    def test_explicit_beats_user_and_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            explicit = root / "explicit"
            explicit.write_text("A=1\n", encoding="utf-8")
            self.assertEqual(candidate_env_files(explicit, repo_root=root), [explicit])
            self.assertEqual(
                resolve_env_file(explicit, repo_root=root), explicit
            )

    def test_parse_quotes_and_comments(self) -> None:
        values = parse_env_text(
            "# c\nKEY='a # b'\nOTHER=\"x#y\"\nTHIRD=plain # comment\n"
        )
        self.assertEqual(values, {"KEY": "a # b", "OTHER": "x#y", "THIRD": "plain"})


class SecretsTests(unittest.TestCase):
    def test_repr_and_str_never_include_values(self) -> None:
        secrets = Secrets(values={"OPENCODE_API_KEY": "sk-super-secret-value"})
        self.assertNotIn("sk-super-secret-value", repr(secrets))
        self.assertNotIn("sk-super-secret-value", str(secrets))

    def test_redact_masks_loaded_values_of_four_chars_or_more(self) -> None:
        secrets = Secrets(values={"OPENCODE_API_KEY": "abcd", "KITE_PASSWORD": "abc"})
        text = secrets.redact("key=abcd short=abc")
        self.assertEqual(text, "key=<REDACTED> short=abc")

    def test_require_names_only_missing_keys(self) -> None:
        secrets = Secrets(values={"KITE_API_KEY": "key"})
        with self.assertRaises(SecretError) as caught:
            secrets.require("kite")
        message = str(caught.exception)
        self.assertIn("KITE_API_SECRET", message)
        self.assertIn("KITE_ACCESS_TOKEN", message)
        self.assertNotIn("key", message)

    def test_module_redact_uses_process_environment(self) -> None:
        with mock.patch.dict(
            os.environ, {"OPENCODE_API_KEY": "sk-process-secret"}, clear=False
        ):
            self.assertNotIn("sk-process-secret", redact("token sk-process-secret"))


class AuditTests(unittest.TestCase):
    def test_file_and_directory_modes_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            path = directory / "env"
            path.write_text(
                "OPENCODE_API_KEY=value\nUNKNOWN_THING=value\nGMAIL_APP_PASSWORD=value\n",
                encoding="utf-8",
            )
            os.chmod(path, 0o644)
            os.chmod(directory, 0o755)
            audit = audit_env_file(
                path, required={"OPENCODE_API_KEY", "GMAIL_USER"}, used={"OPENCODE_API_KEY"}
            )
            self.assertTrue(audit.exists)
            self.assertEqual(audit.file_mode, 0o644)
            self.assertEqual(audit.dir_mode, 0o755)
            self.assertIn("GMAIL_USER", audit.missing_keys)
            self.assertIn("UNKNOWN_THING", audit.unknown_keys)
            self.assertIn("GMAIL_APP_PASSWORD", audit.unused_keys)
            self.assertTrue(any("0600" in problem for problem in audit.problems))
            self.assertTrue(any("0700" in problem for problem in audit.problems))

    def test_tight_modes_are_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            path.write_text("OPENCODE_API_KEY=value\n", encoding="utf-8")
            os.chmod(path, 0o600)
            os.chmod(tmp, 0o700)
            audit = audit_env_file(
                path, required={"OPENCODE_API_KEY"}, used={"OPENCODE_API_KEY"}
            )
            self.assertTrue(audit.ok, audit.problems)


class EnvBackedConfigTests(unittest.TestCase):
    def _load(self, data: dict) -> object:
        with tempfile.TemporaryDirectory() as tmp:
            path = support.write_config(Path(tmp), data)
            return load_config(path, load_env=False)

    def test_mail_recipients_come_from_env_overrides(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "MAIL_FROM": "env-sender@example.com",
                "MAIL_TO": "one@example.com, two@example.com",
                "MAIL_CC": "cc@example.com",
            },
            clear=False,
        ):
            config = self._load(support.config_dict())
        self.assertEqual(config.recipients.sender, "env-sender@example.com")
        self.assertEqual(
            list(config.recipients.to), ["one@example.com", "two@example.com"]
        )
        self.assertEqual(list(config.recipients.cc), ["cc@example.com"])

    def test_empty_env_override_keeps_yaml(self) -> None:
        with mock.patch.dict(
            os.environ, {"MAIL_FROM": "", "MAIL_TO": "", "MAIL_CC": ""}, clear=False
        ):
            config = self._load(support.config_dict())
        self.assertEqual(config.recipients.sender, "sender@example.com")
        self.assertEqual(list(config.recipients.to), ["reader@example.com"])

    def test_invalid_env_address_is_rejected(self) -> None:
        with mock.patch.dict(os.environ, {"MAIL_TO": "not-an-address"}, clear=False):
            with self.assertRaises(ConfigError):
                self._load(support.config_dict())

    def test_seed_config_locks_the_model_budget_and_verifier(self) -> None:
        with mock.patch.dict(os.environ, {"COMMODITIES_DB": ""}):
            config = load_config(support.ROOT / "config" / "config.yaml", load_env=False)
        self.assertEqual(config.models.analyst, "deepseek-v4.1-flash")
        self.assertEqual(config.models.verifier, "deepseek-v4.1-flash")
        self.assertEqual(config.llm.model_analyst, "deepseek-v4.1-flash")
        self.assertEqual(config.llm.model_verifier, "deepseek-v4.1-flash")
        self.assertEqual(config.limits.llm_spend_cap_usd_per_day, 1.0)
        self.assertEqual(config.limits.daily_llm_budget_usd, 1.0)
        self.assertTrue(config.llm.verifier_enabled)
        self.assertEqual(config.llm.transport_retries, 1)

    def test_verifier_can_be_disabled_and_defaults_true(self) -> None:
        data = support.config_dict()
        data["llm"]["verifier_enabled"] = False
        self.assertFalse(self._load(data).llm.verifier_enabled)
        data["llm"].pop("verifier_enabled")
        self.assertTrue(self._load(data).llm.verifier_enabled)

    def test_omitted_models_default_to_the_locked_model(self) -> None:
        data = support.config_dict()
        data.pop("models")
        data["llm"].pop("model_analyst", None)
        data["llm"].pop("model_verifier", None)
        config = self._load(data)
        self.assertEqual(config.models.analyst, "deepseek-v4.1-flash")
        self.assertEqual(config.models.verifier, "deepseek-v4.1-flash")
        self.assertEqual(config.llm.model_analyst, "deepseek-v4.1-flash")
        self.assertEqual(config.llm.model_verifier, "deepseek-v4.1-flash")

    def test_omitted_budget_defaults_to_one_dollar(self) -> None:
        data = support.config_dict()
        data["limits"].pop("llm_spend_cap_usd_per_day")
        self.assertEqual(self._load(data).limits.llm_spend_cap_usd_per_day, 1.0)


if __name__ == "__main__":
    unittest.main()
