"""Unit tests for the daily Kite auto-login helper (no network)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load_module():
    spec = importlib.util.spec_from_file_location(
        "auto_zerodha_login", ROOT / "scripts" / "auto_zerodha_login.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


auto = load_module()


class TotpTests(unittest.TestCase):
    def test_rfc6238_vector(self) -> None:
        # ASCII "12345678901234567890" as base32.
        secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
        self.assertEqual(auto.totp(secret, at=59, digits=8), "94287082")
        self.assertEqual(auto.totp(secret, at=59, digits=6), "287082")

    def test_accepts_spaces_and_lowercase(self) -> None:
        secret = "gezd gnbv gy3t qojq gezd gnbv gy3t qojq"
        self.assertEqual(auto.totp(secret, at=59), "287082")

    def test_rejects_non_base32(self) -> None:
        with self.assertRaises(Exception):
            auto.totp("not base32 !!!", at=59)


class EnvFileTests(unittest.TestCase):
    def test_quoted_and_plain_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            path.write_text(
                "# comment\n"
                "KITE_USER_ID=AB1234\n"
                "KITE_PASSWORD='a password with spaces'\n"
                'KITE_API_KEY="key#not-a-comment"\n'
            )
            values = auto.load_env_file(path)
            self.assertEqual(values["KITE_USER_ID"], "AB1234")
            self.assertEqual(values["KITE_PASSWORD"], "a password with spaces")
            self.assertEqual(values["KITE_API_KEY"], "key#not-a-comment")

    def test_write_token_preserves_lines_and_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            path.write_text("KITE_USER_ID=AB1234\nKITE_ACCESS_TOKEN=old\nOTHER=value\n")
            auto.write_token(path, "new-token")
            text = path.read_text()
            self.assertIn("KITE_USER_ID=AB1234", text)
            self.assertIn("OTHER=value", text)
            self.assertIn("KITE_ACCESS_TOKEN=new-token", text)
            self.assertNotIn("KITE_ACCESS_TOKEN=old", text)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertFalse(path.with_suffix(".tmp").exists())

    def test_resolve_credentials_reports_missing_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            path.write_text("KITE_USER_ID=AB1234\n")
            with mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(auto.LoginError) as caught:
                    auto.resolve_credentials(path)
            self.assertIn("KITE_PASSWORD", str(caught.exception))
            self.assertNotIn("AB1234", str(caught.exception))


class TokenParseTests(unittest.TestCase):
    def test_request_token_from_redirect(self) -> None:
        self.assertEqual(
            auto._request_token_from_url(
                "http://127.0.0.1/?request_token=abc123&action=login&status=success"
            ),
            "abc123",
        )
        self.assertIsNone(auto._request_token_from_url("http://127.0.0.1/?status=error"))


class TimestampedOutputTests(unittest.TestCase):
    STAMP = "2026-11-22T00:35:00Z"

    def _env_file(self, tmp: str, *, extra: str = "") -> Path:
        path = Path(tmp) / "env"
        path.write_text(
            "KITE_USER_ID=test-user\n"
            "KITE_PASSWORD=test-password\n"
            "KITE_TOTP_KEY=JBSWY3DPEHPK3PXP\n"
            "KITE_API_KEY=test-key\n"
            "KITE_API_SECRET=test-secret\n" + extra
        )
        return path

    def test_check_without_token_is_timestamped_on_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._env_file(tmp)
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch.object(auto, "_utc_timestamp", return_value=self.STAMP),
                mock.patch.dict(os.environ, {}, clear=True),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                code = auto.main(["--check", "--env", str(path)])
        self.assertEqual(code, 2)
        lines = [line for line in err.getvalue().splitlines() if line]
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith(self.STAMP + " "))
        self.assertIn("no KITE_ACCESS_TOKEN", lines[0])
        self.assertEqual(out.getvalue(), "")

    def test_missing_credentials_error_is_timestamped_and_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            path.write_text("KITE_USER_ID=test-user\n")
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch.object(auto, "_utc_timestamp", return_value=self.STAMP),
                mock.patch.dict(os.environ, {}, clear=True),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                code = auto.main(["--env", str(path)])
        self.assertEqual(code, 1)
        line = err.getvalue().strip()
        self.assertTrue(line.startswith(self.STAMP + " "))
        self.assertIn("error:", line)
        self.assertIn("KITE_PASSWORD", line)
        self.assertEqual(out.getvalue(), "")

    def test_log_redacts_secret_values_after_the_timestamp(self) -> None:
        redactor = auto.Secrets(values={"KITE_PASSWORD": "hunter2-secret"})
        err = io.StringIO()
        with (
            mock.patch.object(auto, "_utc_timestamp", return_value=self.STAMP),
            redirect_stderr(err),
        ):
            auto._log(
                "error: password=hunter2-secret rejected",
                err=True,
                redactor=redactor,
            )
        line = err.getvalue().strip()
        self.assertTrue(line.startswith(self.STAMP + " "))
        self.assertNotIn("hunter2-secret", line)
        self.assertIn("<REDACTED>", line)


class _KiteFlowHandler(BaseHTTPRequestHandler):
    """Local stand-in for the three Kite login endpoints (no external network)."""

    def log_message(self, *args) -> None:  # silence test output
        pass

    def _json(self, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        if self.path == "/api/login":
            self._json({"status": "success", "data": {"request_id": "req-1"}})
        elif self.path == "/api/twofa":
            self._json({"status": "success", "data": {}})
        else:
            self.send_error(404)

    def do_GET(self) -> None:
        if not self.path.startswith("/connect/login"):
            self.send_error(404)
            return
        if self.server.login_served:  # type: ignore[attr-defined]
            location = self.server.redirect_location  # type: ignore[attr-defined]
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.server.login_served = True  # type: ignore[attr-defined]
        body = b"<html>login</html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class RedirectFlowTests(unittest.TestCase):
    def _server(self, location: str):
        server = HTTPServer(("127.0.0.1", 0), _KiteFlowHandler)
        server.login_served = False  # type: ignore[attr-defined]
        server.redirect_location = location  # type: ignore[attr-defined]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop() -> None:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(stop)
        return server

    def _creds(self) -> dict[str, str]:
        return {
            "KITE_USER_ID": "test-user",
            "KITE_PASSWORD": "test-password",
            "KITE_TOTP_KEY": "JBSWY3DPEHPK3PXP",
            "KITE_API_KEY": "test-key",
            "KITE_API_SECRET": "test-secret",
        }

    def _patch_urls(self, port: int):
        base = f"http://127.0.0.1:{port}"
        return (
            mock.patch.object(auto, "KITE_LOGIN", f"{base}/connect/login"),
            mock.patch.object(auto, "KITE_LOGIN_API", f"{base}/api/login"),
            mock.patch.object(auto, "KITE_TWOFA_API", f"{base}/api/twofa"),
        )

    def test_location_token_is_used_without_following_an_unreachable_target(self) -> None:
        server = self._server(
            "http://127.0.0.1:1/?request_token=tok-123&action=login&status=success"
        )
        port = int(server.server_address[1])
        login, login_api, twofa = self._patch_urls(port)
        with login, login_api, twofa:
            token = auto.get_request_token(self._creds())
        self.assertEqual(token, "tok-123")
        # The 302 target was never opened: port 1 is not listening.
        self.assertTrue(server.login_served)  # type: ignore[attr-defined]

    def test_unreachable_redirect_without_a_token_is_a_clean_error(self) -> None:
        server = self._server("http://127.0.0.1:1/?status=error")
        port = int(server.server_address[1])
        login, login_api, twofa = self._patch_urls(port)
        with login, login_api, twofa:
            with self.assertRaises(auto.LoginError) as caught:
                auto.get_request_token(self._creds())
        self.assertIn("request_token", str(caught.exception))

    def test_malformed_totp_secret_is_a_clean_configuration_error(self) -> None:
        with self.assertRaises(auto.LoginError) as caught:
            auto._totp_value("not base32 !!!")
        self.assertIn("KITE_TOTP_KEY", str(caught.exception))


class CliCheckTests(unittest.TestCase):
    def test_check_without_token_returns_two(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "env"
            path.write_text(
                "KITE_USER_ID=u\nKITE_PASSWORD=p\nKITE_TOTP_KEY=JBSWY3DPEHPK3PXP\n"
                "KITE_API_KEY=k\nKITE_API_SECRET=s\n"
            )
            self.assertEqual(auto.main(["--check", "--env", str(path)]), 2)


if __name__ == "__main__":
    unittest.main()
