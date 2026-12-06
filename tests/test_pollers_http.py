"""HTTP client tests: retries, Retry-After, User-Agent and host throttling."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from commodities.pollers.http import (
    BROWSER_USER_AGENT,
    HttpClient,
    HttpRequest,
    HttpResponse,
    TransportFailure,
)

UTC = timezone.utc
NOW = datetime(2026, 11, 18, 15, 30, tzinfo=UTC)


def response(status: int, *, body: bytes = b"ok", headers: dict[str, str] | None = None) -> HttpResponse:
    return HttpResponse(
        url="https://example.test/data",
        status=status,
        body=body,
        headers=headers or {},
        fetched_at=NOW,
    )


class SequenceTransport:
    def __init__(self, items):
        self.items = list(items)
        self.requests: list[HttpRequest] = []

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        item = self.items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class HttpClientTests(unittest.TestCase):
    def test_browser_user_agent_and_no_gzip(self):
        transport = SequenceTransport([response(200)])
        client = HttpClient(transport=transport, clock=lambda: NOW, sleep=lambda _: None)
        client.get("https://example.test/data")
        request = transport.requests[0]
        self.assertEqual(request.headers["User-Agent"], BROWSER_USER_AGENT)
        self.assertIn("Mozilla/5.0", request.headers["User-Agent"])
        self.assertEqual(request.headers["Accept-Encoding"], "identity")
        self.assertEqual(request.timeout, 25.0)

    def test_retries_5xx_then_returns_200(self):
        transport = SequenceTransport([response(500), response(200)])
        sleeps: list[float] = []
        client = HttpClient(
            transport=transport,
            clock=lambda: NOW,
            sleep=sleeps.append,
            min_host_interval_seconds=0,
        )
        result = client.get("https://example.test/data")
        self.assertEqual(result.status, 200)
        self.assertEqual(len(transport.requests), 2)
        self.assertEqual(sleeps, [1.0])

    def test_does_not_retry_403(self):
        transport = SequenceTransport([response(403, body=b"forbidden"), response(200)])
        client = HttpClient(
            transport=transport,
            clock=lambda: NOW,
            sleep=lambda _: None,
            min_host_interval_seconds=0,
        )
        result = client.get("https://example.test/data")
        self.assertEqual(result.status, 403)
        self.assertEqual(len(transport.requests), 1)

    def test_honours_retry_after_on_429(self):
        transport = SequenceTransport([response(429, headers={"Retry-After": "3"}), response(200)])
        sleeps: list[float] = []
        client = HttpClient(
            transport=transport,
            clock=lambda: NOW,
            sleep=sleeps.append,
            min_host_interval_seconds=0,
        )
        result = client.get("https://example.test/data")
        self.assertEqual(result.status, 200)
        self.assertEqual(sleeps, [3.0])

    def test_retry_after_http_date(self):
        future = (NOW + timedelta(seconds=20)).strftime("%a, %d %b %Y %H:%M:%S GMT")
        transport = SequenceTransport([response(429, headers={"Retry-After": future}), response(200)])
        sleeps: list[float] = []
        client = HttpClient(
            transport=transport,
            clock=lambda: NOW,
            sleep=sleeps.append,
            min_host_interval_seconds=0,
        )
        result = client.get("https://example.test/data")
        self.assertEqual(result.status, 200)
        self.assertEqual(sleeps, [20.0])

    def test_network_failure_retries_then_raises(self):
        transport = SequenceTransport(
            [TransportFailure("dns"), TransportFailure("dns"), TransportFailure("dns")]
        )
        sleeps: list[float] = []
        client = HttpClient(
            transport=transport,
            clock=lambda: NOW,
            sleep=sleeps.append,
            max_retries=2,
            min_host_interval_seconds=0,
        )
        with self.assertRaises(TransportFailure):
            client.get("https://example.test/data")
        self.assertEqual(len(transport.requests), 3)
        self.assertEqual(sleeps, [1.0, 2.0])

    def test_429_exhausted_returns_last_response(self):
        transport = SequenceTransport([response(429), response(429), response(429)])
        client = HttpClient(
            transport=transport,
            clock=lambda: NOW,
            sleep=lambda _: None,
            max_retries=2,
            min_host_interval_seconds=0,
        )
        result = client.get("https://example.test/data")
        self.assertEqual(result.status, 429)
        self.assertEqual(len(transport.requests), 3)

    def test_one_request_per_second_per_host(self):
        clock_value = [NOW]
        sleeps: list[float] = []

        def clock() -> datetime:
            return clock_value[0]

        def transport(request: HttpRequest) -> HttpResponse:
            # Simulate 0.2 s of network time; the second same-host request
            # must still be throttled to a one-second spacing.
            clock_value[0] = clock_value[0] + timedelta(seconds=0.2)
            return response(200)

        client = HttpClient(transport=transport, clock=clock, sleep=sleeps.append)
        client.get("https://example.test/a")
        client.get("https://example.test/b")
        self.assertTrue(any(abs(value - 0.8) < 0.001 for value in sleeps), sleeps)

    def test_different_hosts_are_not_throttled_together(self):
        clock_value = [NOW]
        sleeps: list[float] = []

        def clock() -> datetime:
            return clock_value[0]

        def transport(request: HttpRequest) -> HttpResponse:
            clock_value[0] = clock_value[0] + timedelta(seconds=0.2)
            return response(200)

        client = HttpClient(transport=transport, clock=clock, sleep=sleeps.append)
        client.get("https://one.test/a")
        client.get("https://two.test/b")
        self.assertEqual(sleeps, [])

    def test_header_lookup_is_case_insensitive(self):
        value = HttpResponse(
            url="https://example.test",
            status=200,
            body=b"",
            headers={"Retry-After": "2"},
            fetched_at=NOW,
        )
        self.assertEqual(value.header("retry-after"), "2")
        self.assertEqual(value.header("RETRY-AFTER"), "2")


if __name__ == "__main__":
    unittest.main()
