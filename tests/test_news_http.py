from __future__ import annotations

import unittest
from datetime import datetime, timezone

import _support  # noqa: F401

from commodities.news.http import HttpResponse, fetch_with_retries, parse_retry_after


class SequenceFetcher:
    def __init__(self, responses: list[HttpResponse]) -> None:
        self.responses = list(responses)
        self.calls = 0

    def __call__(self, url: str, *, timeout: float = 25.0, headers=None) -> HttpResponse:
        self.calls += 1
        return self.responses.pop(0)


def response(status: int | None, *, retry_after: str | None = None, error: str = "") -> HttpResponse:
    headers = {"retry-after": retry_after} if retry_after is not None else {}
    return HttpResponse(url="https://example.com/feed", status=status, headers=headers, error=error)


class RetryTests(unittest.TestCase):
    def test_retries_5xx_with_backoff(self) -> None:
        sleeps: list[float] = []
        fetcher = SequenceFetcher([response(503), response(200)])
        result, notes = fetch_with_retries(
            fetcher,
            "https://example.com/feed",
            attempts=3,
            backoff_seconds=1.0,
            sleep=sleeps.append,
        )
        self.assertEqual(result.status, 200)
        self.assertEqual(fetcher.calls, 2)
        self.assertEqual(sleeps, [1.0])
        self.assertIn("retry 1/2", notes[0])

    def test_honours_retry_after_on_503(self) -> None:
        sleeps: list[float] = []
        fetcher = SequenceFetcher([response(503, retry_after="2"), response(200)])
        result, _notes = fetch_with_retries(
            fetcher,
            "https://example.com/feed",
            attempts=3,
            sleep=sleeps.append,
        )
        self.assertEqual(result.status, 200)
        self.assertEqual(sleeps, [2.0])

    def test_retry_after_beyond_cap_stops_retrying(self) -> None:
        sleeps: list[float] = []
        fetcher = SequenceFetcher([response(503, retry_after="3600"), response(200)])
        result, notes = fetch_with_retries(
            fetcher,
            "https://example.com/feed",
            attempts=3,
            sleep=sleeps.append,
        )
        self.assertEqual(result.status, 503)
        self.assertEqual(fetcher.calls, 1)
        self.assertEqual(sleeps, [])
        self.assertIn("exceeds", notes[0])

    def test_network_error_is_retried(self) -> None:
        sleeps: list[float] = []
        fetcher = SequenceFetcher([response(None, error="URLError: dns"), response(200)])
        result, _notes = fetch_with_retries(
            fetcher,
            "https://example.com/feed",
            attempts=3,
            sleep=sleeps.append,
        )
        self.assertEqual(result.status, 200)
        self.assertEqual(sleeps, [1.0])

    def test_4xx_is_not_retried(self) -> None:
        fetcher = SequenceFetcher([response(404), response(200)])
        result, _notes = fetch_with_retries(fetcher, "https://example.com/feed", sleep=lambda _s: None)
        self.assertEqual(result.status, 404)
        self.assertEqual(fetcher.calls, 1)

    def test_retry_after_http_date(self) -> None:
        now = datetime(2026, 11, 18, 4, 0, 0, tzinfo=timezone.utc)
        seconds = parse_retry_after("Wed, 18 Nov 2026 04:00:30 GMT", now=now)
        self.assertEqual(seconds, 30.0)
        self.assertIsNone(parse_retry_after("not-a-date", now=now))


if __name__ == "__main__":
    unittest.main()
