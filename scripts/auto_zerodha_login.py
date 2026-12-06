#!/usr/bin/env python3
"""Refresh the daily Zerodha Kite access token without a browser.

This is the thin CLI wrapper around :mod:`commodities.prices.kite_login`; the
same flow is reused for the bounded in-process refresh on a Kite
``TokenException``.  It performs the three steps the Kite web login does
(password, TOTP, request_token) and writes only ``KITE_ACCESS_TOKEN`` back to
the operator's env file.

Credentials are read from the process environment first, then the env file
(``~/.config/commodities-news/env`` by default, or ``--env PATH``).  Parsing and
redaction go through :mod:`commodities.secrets`, so an error can never print a
key, password or token.  Standard library only (no ``requests``).

Usage:
    python3 scripts/auto_zerodha_login.py            # login and refresh token
    python3 scripts/auto_zerodha_login.py --check    # verify the current token
    python3 scripts/auto_zerodha_login.py --env PATH # use another env file

Exit codes: 0 success, 1 login/network failure, 2 missing configuration.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Mapping

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from commodities.prices import kite_login  # noqa: E402 - path setup precedes the import
from commodities.secrets import (  # noqa: E402 - re-exported for CLI/test compatibility
    SecretError,
    Secrets,
    load_env_files,
    read_env_file,
    redact,
    resolve_env_file,
)

DEFAULT_ENV = kite_login.DEFAULT_ENV
KITE_LOGIN = kite_login.KITE_LOGIN
KITE_LOGIN_API = kite_login.KITE_LOGIN_API
KITE_TWOFA_API = kite_login.KITE_TWOFA_API
KITE_API = kite_login.KITE_API
BROWSER_UA = kite_login.BROWSER_UA
REQUIRED = kite_login.REQUIRED
LoginError = kite_login.LoginError
totp = kite_login.totp
_NoRedirect = kite_login._NoRedirect
_Response = kite_login._Response
_opener = kite_login._opener
_opener_pair = kite_login._opener_pair
_request = kite_login._request


def load_env_file(path: Path) -> dict[str, str]:
    """Backward-compatible wrapper around the canonical env-file parser."""

    return kite_login.load_env_file(path)


def resolve_credentials(env_path: Path) -> dict[str, str]:
    """Process env wins; then the explicit env file.  Names only in errors."""

    return kite_login.resolve_credentials(env_path)


def _env_values(env_path: Path) -> dict[str, str]:
    """Process env plus the env file, without mutating this process."""

    return kite_login.env_values(env_path)


def _utc_timestamp() -> str:
    """One ISO-8601 UTC stamp for a cron log line."""

    return kite_login.utc_timestamp()


def _log(
    message: str,
    *,
    err: bool = False,
    redactor: Secrets | None = None,
) -> None:
    """Print one timestamped, redacted status/error line."""

    text = redact(message, secrets=redactor)
    print(f"{_utc_timestamp()} {text}", file=sys.stderr if err else sys.stdout)


def _request_token_from_url(url: str) -> str | None:
    return kite_login.request_token_from_url(url)


def get_request_token(creds: dict[str, str]) -> str:
    # The URL constants stay module attributes so tests (and operators) can
    # point the flow at a local stand-in without touching the shared module.
    return kite_login.get_request_token(
        creds,
        login_url=KITE_LOGIN,
        login_api=KITE_LOGIN_API,
        twofa_api=KITE_TWOFA_API,
    )


def _totp_value(secret: str) -> str:
    """Generate the TOTP, mapping a malformed shared secret to a clean error."""

    return kite_login.totp_value(secret)


def exchange_token(creds: dict[str, str], request_token: str) -> str:
    return kite_login.exchange_token(creds, request_token, api_url=KITE_API)


def profile(creds: dict[str, str], access_token: str) -> dict:
    return kite_login.profile(creds, access_token, api_url=KITE_API)


def write_token(env_path: Path, access_token: str) -> None:
    kite_login.write_token(env_path, access_token)


def _resolved_env_path(explicit: Path | None) -> Path:
    return kite_login.resolved_env_path(explicit)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Refresh the daily Kite access token.")
    parser.add_argument("--env", type=Path, default=None, help="env file to read/write")
    parser.add_argument("--check", action="store_true", help="verify the current token only")
    args = parser.parse_args(argv)
    env_path = _resolved_env_path(args.env)

    redactor = Secrets()
    try:
        creds = resolve_credentials(env_path)
        redactor = Secrets(values=creds)
        if args.check:
            token = _env_values(env_path).get("KITE_ACCESS_TOKEN", "")
            if not token:
                _log(
                    "no KITE_ACCESS_TOKEN in the env file",
                    err=True,
                    redactor=redactor,
                )
                return 2
            data = profile(creds, token)
            _log(
                f"Kite token OK for user {data.get('user_id', '?')} "
                f"({data.get('user_name', '')})",
                redactor=redactor,
            )
            return 0

        request_token = get_request_token(creds)
        access_token = exchange_token(creds, request_token)
        data = profile(creds, access_token)
        write_token(env_path, access_token)
        _log(
            f"Kite access token refreshed for {data.get('user_id', '?')} "
            f"({data.get('user_name', '')}); written to {env_path} "
            "(mode 0600; value not printed)",
            redactor=redactor,
        )
        return 0
    except LoginError as exc:
        _log(f"error: {exc}", err=True, redactor=redactor)
        return 1
    except (SecretError, TimeoutError, OSError) as exc:
        # URLError is an OSError, so network failures land here too.
        _log(
            f"error: network failure: {type(exc).__name__}: {exc}",
            err=True,
            redactor=redactor,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
