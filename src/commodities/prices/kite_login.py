"""Reusable Zerodha Kite auto-login flow.

The retail Kite Connect flow has no refresh token: the access token expires
daily and must be minted from a fresh password + TOTP login.  This module is
the standard-library implementation behind both
``scripts/auto_zerodha_login.py`` (the cron/systemd entry point) and the
bounded in-process refresh path in :class:`commodities.prices.kite.KiteClient`.

The flow is the same three steps the Kite web login performs:

1. password login and TOTP;
2. ``request_token`` from the login redirect;
3. exchange for ``access_token`` and verify it with ``/user/profile``.

Only ``KITE_ACCESS_TOKEN`` is written back to the operator's env file
(atomically, mode ``0600``).  Credentials and tokens are never printed; all
errors are passed through :func:`commodities.secrets.redact` by the CLI wrapper.

Standard library only: no ``requests``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import struct
import time
from datetime import datetime, timezone
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener

from ..secrets import (
    SecretError,
    Secrets,
    load_env_files,
    read_env_file,
    redact,
    resolve_env_file,
)

DEFAULT_ENV = Path.home() / ".config" / "commodities-news" / "env"
KITE_LOGIN = "https://kite.zerodha.com/connect/login"
KITE_LOGIN_API = "https://kite.zerodha.com/api/login"
KITE_TWOFA_API = "https://kite.zerodha.com/api/twofa"
KITE_API = "https://api.kite.trade"
BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
REQUIRED: tuple[str, ...] = (
    "KITE_USER_ID",
    "KITE_PASSWORD",
    "KITE_TOTP_KEY",
    "KITE_API_KEY",
    "KITE_API_SECRET",
)


class LoginError(RuntimeError):
    """A login step failed; the message never contains a credential value."""


class _NoRedirect(HTTPRedirectHandler):
    """Return the 3xx itself instead of following it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


class _Response:
    """Minimal response value object."""

    __slots__ = ("status", "headers", "body", "url")

    def __init__(
        self,
        status: int,
        headers: Mapping[str, str],
        body: bytes,
        url: str = "",
    ) -> None:
        self.status = int(status)
        self.headers = dict(headers)
        self.body = body
        self.url = url

    def json(self) -> dict[str, Any]:
        try:
            value = json.loads(self.body.decode("utf-8", "replace"))
        except (ValueError, UnicodeDecodeError):
            return {}
        return value if isinstance(value, dict) else {}


def _opener(*, follow_redirects: bool = True):
    handlers = [HTTPCookieProcessor(CookieJar())]
    if not follow_redirects:
        handlers.append(_NoRedirect())
    return build_opener(*handlers)


def _opener_pair():
    """Two openers sharing one cookie jar: normal and redirect-preserving."""

    jar = CookieJar()
    following = build_opener(HTTPCookieProcessor(jar))
    preserving = build_opener(HTTPCookieProcessor(jar), _NoRedirect())
    return following, preserving


def _request(
    opener,
    url: str,
    *,
    data: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 30.0,
) -> _Response:
    """One HTTP call, returning 4xx/5xx as data rather than raising."""

    body = None
    request_headers = {"User-Agent": BROWSER_UA, "Accept": "application/json"}
    if data is not None:
        body = urlencode(data, doseq=True).encode("utf-8")
        request_headers["Content-Type"] = "application/x-www-form-urlencoded"
    if headers:
        request_headers.update(headers)
    request = Request(
        url,
        data=body,
        headers=request_headers,
        method="POST" if data is not None else "GET",
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            return _Response(
                status=int(getattr(response, "status", 0) or response.getcode()),
                headers=dict(response.headers.items()),
                body=response.read(),
                url=str(response.geturl()),
            )
    except HTTPError as exc:
        try:
            return _Response(
                status=int(exc.code),
                headers=dict((exc.headers or {}).items()),
                body=exc.read() if exc.fp is not None else b"",
                url=str(getattr(exc, "url", "") or ""),
            )
        finally:
            # A 3xx held open for header inspection must not leak its socket.
            try:
                exc.close()
            except Exception:  # noqa: BLE001 - closing is best effort
                pass


# ---------------------------------------------------------------------------
# Env-file handling
# ---------------------------------------------------------------------------


def load_env_file(path: Path) -> dict[str, str]:
    """Read one env file, mapping parse errors to a clean :class:`LoginError`."""

    try:
        return read_env_file(path)
    except SecretError as exc:
        raise LoginError(redact(exc)) from exc


def env_values(env_path: Path, *, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Process env plus the env file, without mutating the process by default."""

    target = dict(os.environ if environ is None else environ)
    try:
        load_env_files(env_path, require_explicit=False, environ=target)
    except SecretError as exc:
        raise LoginError(redact(exc)) from exc
    return target


def resolve_credentials(
    env_path: Path,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Process env wins; then the explicit env file.  Names only in errors."""

    target = env_values(env_path, environ=environ)
    secrets = Secrets(environ=target)
    values = {key: secrets.get(key) for key in REQUIRED}
    missing = [key for key, value in values.items() if not value]
    if missing:
        raise LoginError(
            "missing " + ", ".join(missing) + f"; put them in {env_path} (mode 0600)"
        )
    return values


def resolved_env_path(explicit: str | Path | None = None) -> Path:
    """The active env file: explicit, then ``COMMODITIES_ENV_FILE``, then user."""

    if explicit is not None:
        return Path(explicit).expanduser()
    return resolve_env_file() or DEFAULT_ENV


def utc_timestamp() -> str:
    """One ISO-8601 UTC stamp for a cron log line."""

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_token(env_path: Path, access_token: str) -> None:
    """Atomically replace ``KITE_ACCESS_TOKEN`` in ``env_path`` (mode 0600)."""

    lines: list[str] = []
    if env_path.exists():
        lines = [
            line
            for line in env_path.read_text(encoding="utf-8").splitlines()
            if not line.startswith("KITE_ACCESS_TOKEN=")
        ]
    lines.append(f"KITE_ACCESS_TOKEN={access_token}")
    env_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(env_path.parent, 0o700)
    except OSError:
        pass
    tmp = env_path.with_suffix(env_path.suffix + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, env_path)
    os.chmod(env_path, 0o600)


# ---------------------------------------------------------------------------
# Login steps
# ---------------------------------------------------------------------------


def totp(secret: str, *, at: float | None = None, digits: int = 6, period: int = 30) -> str:
    """RFC 6238 TOTP with the standard SHA-1/6-digit/30-second settings."""

    cleaned = re.sub(r"\s+", "", secret).upper()
    padding = "=" * ((8 - len(cleaned) % 8) % 8)
    key = base64.b32decode(cleaned + padding, casefold=True)
    counter = int((time.time() if at is None else at) // period)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(code % (10**digits)).zfill(digits)


def totp_value(secret: str, *, at: float | None = None) -> str:
    """Generate the TOTP, mapping a malformed secret to a clean error."""

    try:
        return totp(secret, at=at)
    except (TypeError, ValueError) as exc:
        raise LoginError("KITE_TOTP_KEY is not a valid base32 TOTP secret") from exc


def request_token_from_url(url: str) -> str | None:
    query = parse_qs(urlparse(url).query)
    token = query.get("request_token")
    return token[0] if token else None


def _data(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    value = payload.get("data")
    return value if isinstance(value, Mapping) else {}


def get_request_token(
    creds: Mapping[str, str],
    *,
    login_url: str = KITE_LOGIN,
    login_api: str = KITE_LOGIN_API,
    twofa_api: str = KITE_TWOFA_API,
    totp_factory: Callable[[str], str] | None = None,
) -> str:
    api_key = creds["KITE_API_KEY"]
    session, preserving = _opener_pair()
    start_url = f"{login_url}?{urlencode({'api_key': api_key, 'v': '3'})}"

    _request(session, start_url)

    login = _request(
        session,
        login_api,
        data={"user_id": creds["KITE_USER_ID"], "password": creds["KITE_PASSWORD"]},
    )
    if login.status != 200:
        raise LoginError(f"password step failed: HTTP {login.status}")
    request_id = _data(login.json()).get("request_id")
    if not request_id:
        raise LoginError("password step returned no request_id")

    maker = totp_factory or totp_value
    twofa = _request(
        session,
        twofa_api,
        data={
            "user_id": creds["KITE_USER_ID"],
            "request_id": request_id,
            "twofa_value": maker(creds["KITE_TOTP_KEY"]),
            "twofa_type": "totp",
            "skip_session": "true",
        },
    )
    if twofa.status != 200:
        raise LoginError(f"TOTP step failed: HTTP {twofa.status}")

    # The login URL now redirects to the registered redirect URL with
    # request_token.  Do not follow it first: the target is usually a
    # localhost page that is not running on this host.
    redirect = _request(preserving, start_url)
    token = request_token_from_url(redirect.headers.get("Location", ""))
    if token is None:
        # Some flows follow the redirect before returning.  Check the final URL
        # and the redirect chain as a fallback.  That follow can itself fail
        # when the registered redirect URL is an unreachable localhost page, so
        # it must not replace the accurate "no request_token" error.
        try:
            followed = _request(session, start_url)
        except (URLError, OSError):
            followed = None
        if followed is not None:
            token = request_token_from_url(followed.url)
    if token is None:
        raise LoginError("login succeeded but no request_token was returned")
    return token


def exchange_token(
    creds: Mapping[str, str],
    request_token: str,
    *,
    api_url: str = KITE_API,
) -> str:
    checksum = hashlib.sha256(
        (creds["KITE_API_KEY"] + request_token + creds["KITE_API_SECRET"]).encode()
    ).hexdigest()
    response = _request(
        _opener(),
        f"{api_url}/session/token",
        data={
            "api_key": creds["KITE_API_KEY"],
            "request_token": request_token,
            "checksum": checksum,
        },
        headers={"X-Kite-Version": "3"},
    )
    if response.status != 200:
        raise LoginError(f"token exchange failed: HTTP {response.status}")
    token = _data(response.json()).get("access_token")
    if not token:
        raise LoginError("token exchange returned no access_token")
    return str(token)


def profile(
    creds: Mapping[str, str],
    access_token: str,
    *,
    api_url: str = KITE_API,
) -> dict:
    response = _request(
        _opener(),
        f"{api_url}/user/profile",
        headers={
            "X-Kite-Version": "3",
            "Authorization": f"token {creds['KITE_API_KEY']}:{access_token}",
        },
    )
    if response.status != 200:
        raise LoginError(f"profile check failed: HTTP {response.status}")
    return dict(_data(response.json()))


# ---------------------------------------------------------------------------
# High-level refresh and the KiteClient callback
# ---------------------------------------------------------------------------


def refresh_access_token(
    creds: Mapping[str, str] | None = None,
    *,
    env_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    login_url: str = KITE_LOGIN,
    login_api: str = KITE_LOGIN_API,
    twofa_api: str = KITE_TWOFA_API,
    api_url: str = KITE_API,
    totp_factory: Callable[[str], str] | None = None,
) -> tuple[str, Mapping[str, Any]]:
    """Log in, verify, write the token and return ``(token, profile)``.

    ``environ`` is the credential source (default: ``os.environ``).  The new
    token is written to the active env file with mode ``0600`` and also
    published to its mapping, so later clients in this process see it.
    """

    path = resolved_env_path(env_path)
    source = os.environ if environ is None else environ
    credentials = dict(creds) if creds is not None else resolve_credentials(path, environ=source)
    request_token = get_request_token(
        credentials,
        login_url=login_url,
        login_api=login_api,
        twofa_api=twofa_api,
        totp_factory=totp_factory,
    )
    access_token = exchange_token(credentials, request_token, api_url=api_url)
    data = profile(credentials, access_token, api_url=api_url)
    write_token(path, access_token)
    _publish_token(access_token, source)
    return access_token, data


def _publish_token(access_token: str, environ: Mapping[str, str] | None = None) -> None:
    """Update ``os.environ`` (and a mutable supplied mapping) with the token."""

    os.environ["KITE_ACCESS_TOKEN"] = access_token
    if environ is not None and environ is not os.environ:
        try:
            environ["KITE_ACCESS_TOKEN"] = access_token  # type: ignore[index]
        except (TypeError, KeyError):
            pass


def credentials_available(values: Mapping[str, str] | None = None) -> bool:
    """True when the five auto-login variables are all non-empty."""

    source = os.environ if values is None else values
    secrets = Secrets(environ=source)
    return all(secrets.get(name).strip() for name in REQUIRED)


def default_token_refresher(
    *,
    env_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Callable[[], str]:
    """Build the callback :class:`KiteClient` uses after a 403 token error.

    The returned callable never logs or returns anything but the token; errors
    propagate as :class:`LoginError` for the client to redact and report.
    """

    target_path = resolved_env_path(env_path)
    source = os.environ if env is None else env

    def refresher() -> str:
        token, _ = refresh_access_token(env_path=target_path, environ=source)
        return token

    return refresher


__all__ = [
    "BROWSER_UA",
    "DEFAULT_ENV",
    "KITE_API",
    "KITE_LOGIN",
    "KITE_LOGIN_API",
    "KITE_TWOFA_API",
    "LoginError",
    "REQUIRED",
    "credentials_available",
    "default_token_refresher",
    "env_values",
    "exchange_token",
    "get_request_token",
    "load_env_file",
    "profile",
    "refresh_access_token",
    "request_token_from_url",
    "resolve_credentials",
    "resolved_env_path",
    "totp",
    "totp_value",
    "utc_timestamp",
    "write_token",
]
