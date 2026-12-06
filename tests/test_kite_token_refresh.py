"""Bounded Kite 403 auto-refresh tests (offline, no sockets)."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _support as support

from commodities.config import load_config
from commodities.prices import kite_login
from commodities.prices.kite import (
    HttpRequest,
    HttpResponse,
    KiteAPIError,
    KiteClient,
    RateLimited,
    TokenException,
    TokenExpired,
    TransportError,
    Unreachable,
)
from commodities.providers.prices import KiteProvider

TOKEN_ERROR_BODY = json.dumps(
    {
        "status": "error",
        "error_type": "TokenException",
        "message": "Token is invalid or has expired",
    }
)
QUOTE_BODY = json.dumps(
    {
        "status": "success",
        "data": {
            "MCX:GOLD26DECFUT": {
                "instrument_token": 126774535,
                "last_price": 60000.25,
                "last_trade_time": "2026-11-18 14:05:12",
            }
        },
    }
)


def response(status: int, body: str = "", **headers: str) -> HttpResponse:
    return HttpResponse(status=status, headers=dict(headers), body=body.encode("utf-8"))


class FakeTransport:
    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.requests: list[HttpRequest] = []

    def send(self, request: HttpRequest, *, timeout: float) -> HttpResponse:
        self.requests.append(request)
        if not self.responses:
            raise AssertionError(f"unexpected request: {request.url}")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str, tuple]] = []

    def _record(self, level: str, message: str, *args) -> None:
        self.records.append((level, message, args))

    def debug(self, message: str, *args) -> None:
        self._record("debug", message, *args)

    def info(self, message: str, *args) -> None:
        self._record("info", message, *args)

    def warning(self, message: str, *args) -> None:
        self._record("warning", message, *args)

    def error(self, message: str, *args) -> None:
        self._record("error", message, *args)

    def text(self, level: str | None = None) -> str:
        return "\n".join(
            " ".join([record[1], *[str(arg) for arg in record[2]]])
            for record in self.records
            if level is None or record[0] == level
        )


class RefreshTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._saved_token = os.environ.get("KITE_ACCESS_TOKEN")

    def tearDown(self) -> None:
        if self._saved_token is None:
            os.environ.pop("KITE_ACCESS_TOKEN", None)
        else:
            os.environ["KITE_ACCESS_TOKEN"] = self._saved_token

    def client(
        self,
        transport: FakeTransport,
        *,
        refresher=None,
        logger=None,
        max_retries: int = 0,
    ) -> KiteClient:
        return KiteClient(
            api_key="api-key",
            access_token="old-token",
            transport=transport,
            cache_dir=self.root / "cache",
            state_dir=self.root / "state",
            clock=lambda: None,
            sleep=lambda seconds: None,
            rate_limit=False,
            max_retries=max_retries,
            logger=logger,
            token_refresher=refresher,
        )

    def quote(self, client: KiteClient):
        return client.ltp(["MCX:GOLD26DECFUT"])


class TokenRefreshBehaviourTests(RefreshTestCase):
    def test_403_token_exception_refreshes_once_updates_token_and_retries(self) -> None:
        transport = FakeTransport(response(403, TOKEN_ERROR_BODY), response(200, QUOTE_BODY))
        calls: list[int] = []
        logger = FakeLogger()

        def refresher() -> str:
            calls.append(1)
            return "new-token"

        client = self.client(transport, refresher=refresher, logger=logger)
        with mock.patch.dict(os.environ, {}, clear=False):
            quotes = self.quote(client)
            self.assertEqual(os.environ["KITE_ACCESS_TOKEN"], "new-token")

        self.assertEqual(calls, [1])
        self.assertEqual(len(transport.requests), 2)
        self.assertEqual(transport.requests[0].headers["Authorization"], "token api-key:old-token")
        self.assertEqual(transport.requests[1].headers["Authorization"], "token api-key:new-token")
        self.assertEqual(client._access_token, "new-token")
        self.assertEqual(quotes["MCX:GOLD26DECFUT"].last_price, 60000.25)
        self.assertIn("refreshed", logger.text("info"))
        self.assertNotIn("new-token", logger.text())
        self.assertNotIn("old-token", logger.text())

    def test_persistent_403_after_refresh_fails_with_exactly_one_call(self) -> None:
        transport = FakeTransport(response(403, TOKEN_ERROR_BODY), response(403, TOKEN_ERROR_BODY))
        calls: list[int] = []

        def refresher() -> str:
            calls.append(1)
            return "new-token"

        client = self.client(transport, refresher=refresher)
        with self.assertRaises(TokenException):
            self.quote(client)
        self.assertEqual(calls, [1])
        self.assertEqual(len(transport.requests), 2)
        self.assertTrue(client._token_refreshed)

    def test_non_token_errors_never_refresh(self) -> None:
        cases = (
            ("500", response(500, "boom"), KiteAPIError),
            ("429", response(429, "slow down"), RateLimited),
            ("400", response(400, json.dumps({"status": "error", "message": "bad symbol"})), KiteAPIError),
            ("timeout", TimeoutError("timed out"), Unreachable),
            ("network", TransportError("connection reset"), Unreachable),
            ("401", response(401, json.dumps({"status": "error", "error_type": "InputException"})), TokenExpired),
        )
        for label, item, expected in cases:
            with self.subTest(case=label):
                transport = FakeTransport(item)
                calls: list[int] = []
                client = self.client(transport, refresher=lambda: calls.append(1) or "new-token")
                with self.assertRaises(expected):
                    self.quote(client)
                self.assertEqual(calls, [], label)
                self.assertEqual(len(transport.requests), 1, label)

    def test_refresher_exception_is_logged_without_secrets_and_raises_original(self) -> None:
        transport = FakeTransport(response(403, TOKEN_ERROR_BODY), response(403, TOKEN_ERROR_BODY))
        calls: list[int] = []
        logger = FakeLogger()

        def refresher() -> str:
            calls.append(1)
            raise RuntimeError("super-secret-refresh-failure")

        client = self.client(transport, refresher=refresher, logger=logger)
        with self.assertRaises(TokenException):
            self.quote(client)
        self.assertEqual(calls, [1])
        self.assertEqual(len(transport.requests), 1)
        self.assertIn("RuntimeError", logger.text("warning"))
        self.assertNotIn("super-secret-refresh-failure", logger.text())

        # The single attempt is consumed: the next 403 does not call the
        # refresher again (and still fails cleanly).
        with self.assertRaises(TokenException):
            self.quote(client)
        self.assertEqual(calls, [1])
        self.assertEqual(len(transport.requests), 2)

    def test_403_without_a_refresher_is_unchanged(self) -> None:
        transport = FakeTransport(response(403, "Session expired"))
        client = self.client(transport)
        with self.assertRaises(TokenExpired):
            self.quote(client)
        self.assertEqual(len(transport.requests), 1)
        self.assertFalse(client._token_refreshed)


class DefaultRefresherTests(RefreshTestCase):
    CREDS = {
        "KITE_USER_ID": "user-id",
        "KITE_PASSWORD": "password",
        "KITE_TOTP_KEY": "JBSWY3DPEHPK3PXP",
        "KITE_API_KEY": "api-key",
        "KITE_API_SECRET": "api-secret",
    }

    def _env_file(self) -> Path:
        path = self.root / "config" / "env"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("KITE_USER_ID=user-id\nOTHER=value\n", encoding="utf-8")
        return path

    def test_default_refresher_mints_writes_and_publishes_the_token(self) -> None:
        path = self._env_file()
        refresher = kite_login.default_token_refresher(env_path=path, env=dict(self.CREDS))
        with (
            mock.patch.object(kite_login, "get_request_token", return_value="request-token"),
            mock.patch.object(kite_login, "exchange_token", return_value="minted-token"),
            mock.patch.object(kite_login, "profile", return_value={"user_id": "user-id"}),
        ):
            token = refresher()

        self.assertEqual(token, "minted-token")
        text = path.read_text(encoding="utf-8")
        self.assertIn("KITE_ACCESS_TOKEN=minted-token", text)
        self.assertIn("OTHER=value", text)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(os.environ["KITE_ACCESS_TOKEN"], "minted-token")

    def test_client_retry_uses_the_default_refresher_path(self) -> None:
        path = self._env_file()
        refresher = kite_login.default_token_refresher(env_path=path, env=dict(self.CREDS))
        transport = FakeTransport(response(403, TOKEN_ERROR_BODY), response(200, QUOTE_BODY))
        client = self.client(transport, refresher=refresher)
        with (
            mock.patch.object(kite_login, "get_request_token", return_value="request-token"),
            mock.patch.object(kite_login, "exchange_token", return_value="minted-token"),
            mock.patch.object(kite_login, "profile", return_value={"user_id": "user-id"}),
        ):
            self.quote(client)

        self.assertEqual(transport.requests[1].headers["Authorization"], "token api-key:minted-token")
        self.assertIn("KITE_ACCESS_TOKEN=minted-token", path.read_text(encoding="utf-8"))


class ProviderWiringTests(RefreshTestCase):
    def _config(self):
        path = support.write_config(self.root, support.config_dict())
        return load_config(path)

    def _env(self, **overrides: str) -> dict[str, str]:
        env = {
            "KITE_API_KEY": "api-key",
            "KITE_API_SECRET": "api-secret",
            "KITE_ACCESS_TOKEN": "access-token",
            "KITE_USER_ID": "user-id",
            "KITE_PASSWORD": "password",
            "KITE_TOTP_KEY": "JBSWY3DPEHPK3PXP",
        }
        env.update(overrides)
        for key, value in list(env.items()):
            if not value:
                env.pop(key)
        return env

    def test_wires_a_refresher_when_autologin_secrets_are_present(self) -> None:
        provider = KiteProvider.from_config(self._config(), env=self._env())
        self.assertIsNotNone(provider.token_refresher)
        self.assertIsNotNone(provider._client.token_refresher)

    def test_leaves_refresher_none_when_autologin_secret_is_missing(self) -> None:
        provider = KiteProvider.from_config(self._config(), env=self._env(KITE_TOTP_KEY=""))
        self.assertIsNone(provider.token_refresher)
        self.assertIsNone(provider._client.token_refresher)

    def test_explicit_callback_is_preserved(self) -> None:
        def refresher() -> str:
            return "explicit-token"

        provider = KiteProvider(
            api_key="api-key",
            access_token="access-token",
            config=self._config(),
            token_refresher=refresher,
        )
        self.assertIs(provider.token_refresher, refresher)


if __name__ == "__main__":
    unittest.main()
