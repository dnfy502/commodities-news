from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import _support as support

from commodities.config import FeedConfig
from commodities.news.http import HostRateLimiter, HttpResponse
from commodities.providers.news import RssNewsProvider
from commodities.timeutil import parse_utc

SAMPLE = (support.ROOT / "fixtures" / "news" / "sample_feed.xml").read_bytes()


def robots_404(url: str) -> HttpResponse:
    return HttpResponse(url=url, status=404, headers={}, body=b"", final_url=url)


class ProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.feed = FeedConfig(
            name="wire",
            url="https://example.com/feed.xml",
            role="wire",
            enabled=True,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def provider(self, handler) -> RssNewsProvider:
        calls: list[str] = []

        def fetcher(url: str, *, timeout: float = 25.0, headers=None) -> HttpResponse:
            calls.append(url)
            return handler(url, headers or {})

        provider = RssNewsProvider(
            cache_dir=self.tmp / "robots",
            fetcher=fetcher,
            limiter=HostRateLimiter(0.0),
            retry_sleep=lambda _seconds: None,
        )
        provider.calls = calls  # type: ignore[attr-defined]
        return provider

    def test_fetch_feed_returns_contract_and_no_db(self) -> None:
        provider = self.provider(
            lambda url, headers: robots_404(url)
            if url.endswith("/robots.txt")
            else HttpResponse(url, 200, {"content-type": "application/xml"}, SAMPLE, url)
        )
        result = provider.fetch_feed(self.feed, now=parse_utc("2026-11-18T04:00:00Z"))
        self.assertEqual(result.feed_name, "wire")
        self.assertEqual(result.status, "alive")
        self.assertEqual(result.http_status, 200)
        self.assertEqual(len(result.items), 10)
        self.assertTrue(result.robots_allowed)
        self.assertEqual(result.items[0].feed_name, "wire")
        self.assertEqual(result.items[0].title, "Gold jumps as Fed officials signal a slower path")
        self.assertEqual(result.newest_item_utc.isoformat(), "2026-11-18T03:10:00+00:00")
        self.assertEqual(provider.calls, ["https://example.com/robots.txt", "https://example.com/feed.xml"])

    def test_robots_block(self) -> None:
        provider = self.provider(
            lambda url, headers: HttpResponse(
                url, 200, {"content-type": "text/plain"}, b"User-agent: *\nDisallow: /\n", url
            )
            if url.endswith("/robots.txt")
            else HttpResponse(url, 200, {}, SAMPLE, url)
        )
        result = provider.fetch_feed(self.feed)
        self.assertEqual(result.status, "blocked")
        self.assertFalse(result.robots_allowed)
        self.assertEqual(provider.calls, ["https://example.com/robots.txt"])

    def test_dead_and_unreachable_are_distinct(self) -> None:
        provider = self.provider(
            lambda url, headers: robots_404(url)
            if url.endswith("/robots.txt")
            else HttpResponse(url, 404, {}, b"", url)
        )
        self.assertEqual(provider.fetch_feed(self.feed).status, "dead")

        provider = self.provider(
            lambda url, headers: robots_404(url)
            if url.endswith("/robots.txt")
            else HttpResponse(url, None, {}, b"", url, error="URLError: dns")
        )
        self.assertEqual(provider.fetch_feed(self.feed).status, "unreachable")

    def test_non_xml_is_dead(self) -> None:
        provider = self.provider(
            lambda url, headers: robots_404(url)
            if url.endswith("/robots.txt")
            else HttpResponse(url, 200, {"content-type": "text/html"}, b"<html>no</html>", url)
        )
        result = provider.fetch_feed(self.feed)
        self.assertEqual(result.status, "dead")
        self.assertTrue("XML" in result.error or "feed root" in result.error)

    def test_stale_when_newest_item_old(self) -> None:
        provider = self.provider(
            lambda url, headers: robots_404(url)
            if url.endswith("/robots.txt")
            else HttpResponse(url, 200, {"content-type": "application/xml"}, SAMPLE, url)
        )
        result = provider.fetch_feed(self.feed, now="2026-12-01T00:00:00Z")
        self.assertEqual(result.status, "stale")


if __name__ == "__main__":
    unittest.main()
