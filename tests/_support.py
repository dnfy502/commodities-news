"""Shared test helpers (stdlib only, pytest compatible)."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

# Never load the developer's real ~/.config/commodities-news/env into a test
# process.  Explicit env_file tests still work; this only affects the default
# candidate list.
os.environ.setdefault("COMMODITIES_NO_USER_ENV", "1")

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import yaml  # noqa: E402

from commodities.db import init_db  # noqa: E402

_SECRET_NAMES = (
    "ANTHROPIC_API_KEY",
    "OPENAI_COMPAT_API_KEY",
    "OPENAI_COMPAT_BASE_URL",
    "GMAIL_USER",
    "GMAIL_APP_PASSWORD",
    "MAIL_FROM",
    "MAIL_TO",
    "MAIL_CC",
    "EIA_API_KEY",
    "FRED_API_KEY",
    "KITE_API_KEY",
    "KITE_API_SECRET",
    "KITE_ACCESS_TOKEN",
    "KITE_USER_ID",
    "KITE_PASSWORD",
    "KITE_TOTP_KEY",
    "COMMODITIES_DB",
    "COMMODITIES_CONFIG",
    "COMMODITIES_ENV_FILE",
)


def base_config() -> dict[str, Any]:
    return {
        "instruments": {
            "gold": {
                "display_name": "Gold",
                "kite_symbol": "GOLD_FRONT",
                "floor_pct": 0.6,
                "cooldown_minutes": 60,
                "enabled": True,
                "aliases": ["xau"],
                "session": {"start": "09:00", "end": "23:30", "timezone": "Asia/Kolkata"},
            }
        },
        "feeds": [
            {
                "name": "synthetic_wire",
                "url": "https://example.com/feed.xml",
                "role": "wire",
                "enabled": True,
                "reason": "",
            }
        ],
        "pollers": [],
        "schedule": {
            "timezone": "Asia/Kolkata",
            "morning_brief": "08:30",
            "evening_brief": "22:00",
            "heartbeat": "09:00",
            "cycle_minutes": 30,
        },
        "limits": {
            "context_token_cap": 24000,
            "emails_per_day": 12,
            "llm_spend_cap_usd_per_day": 5,
        },
        "recipients": {
            "sender": "sender@example.com",
            "to": ["reader@example.com"],
            "cc": [],
        },
        "models": {"analyst": "stub-analyst", "verifier": "stub-verifier"},
        "llm": {
            "provider": "stub",
            "base_url": "http://localhost",
            "temperature": 0,
            "max_tokens": 1500,
        },
        "mail": {"provider": "null", "smtp": {}, "imap": {}},
        "paths": {
            "db": "var/test.db",
            "log_dir": "var/log",
            "outbox_dir": "var/outbox",
            "fixtures_dir": "fixtures",
        },
    }


def config_dict(**overrides: Any) -> dict[str, Any]:
    data = copy.deepcopy(base_config())
    data.update(copy.deepcopy(overrides))
    return data


def write_config(tmp_path: Path, data: dict[str, Any] | None = None) -> Path:
    path = tmp_path / "config" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data or base_config(), sort_keys=False), encoding="utf-8")
    return path


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for name in _SECRET_NAMES:
        env.pop(name, None)
    env["PYTHONPATH"] = str(SRC) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONUNBUFFERED"] = "1"
    env["COMMODITIES_NO_USER_ENV"] = "1"
    env.update(extra or {})
    return env


def run_cli(
    *args: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 90,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "commodities", *args],
        cwd=str(cwd or ROOT),
        env=env or clean_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def make_db(tmp_path: Path, name: str = "test.db"):
    return init_db(tmp_path / name)


def json_field(value: str | None) -> Any:
    assert value is not None
    return json.loads(value)
