from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import _support  # noqa: F401

from commodities.news.http import HttpResponse
from commodities.news.robots import RobotsCache, parse_robots


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class FakeFetcher:
    def __init__(self, responses: dict[str, HttpResponse]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, float, dict[str, str]]] = []

    def __call__(self, url: str, *, timeout: float = 10.0, headers=None) -> HttpResponse:
        self.calls.append((url, timeout, dict(headers or {})))
        response = self.responses.get(url)
        if response is None:
            return HttpResponse(url=url, status=404, headers={}, body=b"", final_url=url)
        return response


def robots_response(url: str, body: str, status: int = 200) -> HttpResponse:
    return HttpResponse(url=url, status=status, headers={"content-type": "text/plain"}, body=body.encode(), final_url=url)


class RobotsRuleTests(unittest.TestCase):
    def test_allow_and_disallow(self) -> None:
        rules = parse_robots("User-agent: *\nDisallow: /private\nAllow: /public\n")
        self.assertTrue(rules.decide("/public/feed.xml")[0])
        self.assertFalse(rules.decide("/private/feed.xml")[0])

    def test_wildcard_and_dollar_anchor(self) -> None:
        rules = parse_robots("User-agent: *\nDisallow: /*/secret\nDisallow: /exact$\n")
        self.assertFalse(rules.decide("/news/secret/feed")[0])
        self.assertTrue(rules.decide("/news/public/feed")[0])
        self.assertFalse(rules.decide("/exact")[0])
        self.assertTrue(rules.decide("/exact/more")[0])

    def test_longest_match_wins(self) -> None:
        rules = parse_robots(
            "User-agent: *\nDisallow: /folder\nAllow: /folder/page\n"
        )
        self.assertFalse(rules.decide("/folder/other")[0])
        self.assertTrue(rules.decide("/folder/page/feed")[0])

    def test_allow_beats_disallow_on_equal_length(self) -> None:
        rules = parse_robots("User-agent: *\nAllow: /same\nDisallow: /same\n")
        self.assertTrue(rules.decide("/same/feed")[0])

    def test_specific_user_agent_group_beats_star(self) -> None:
        text = (
            "User-agent: *\nDisallow: /\n\n"
            "User-agent: Mozilla\nAllow: /\n"
        )
        rules = parse_robots(text, user_agent="Mozilla/5.0 Chrome/120")
        self.assertTrue(rules.decide("/feed.xml")[0])

    def test_empty_disallow_allows_everything(self) -> None:
        rules = parse_robots("User-agent: *\nDisallow:\n")
        self.assertTrue(rules.decide("/anything")[0])


class RobotsCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cache(self, fetcher: FakeFetcher, *, persist: bool = True) -> RobotsCache:
        return RobotsCache(
            self.tmp / "robots",
            fetcher=fetcher,
            clock=self.clock,
            persist=persist,
        )

    def test_4xx_robots_means_allow(self) -> None:
        url = "https://example.com/feed.xml"
        fetcher = FakeFetcher({"https://example.com/robots.txt": HttpResponse(url, 404, {}, b"", url)})
        cache = self._cache(fetcher)
        allowed, reason, robots_url = cache.check_allowed(url)
        self.assertTrue(allowed)
        self.assertEqual(robots_url, "https://example.com/robots.txt")
        self.assertIn("404", reason)
        self.assertEqual(len(fetcher.calls), 1)
        self.assertEqual(fetcher.calls[0][0], "https://example.com/robots.txt")
        self.assertEqual(fetcher.calls[0][1], 10.0)

    def test_5xx_robots_means_temporary_disallow_and_is_not_cached(self) -> None:
        url = "https://example.com/feed.xml"
        robots_url = "https://example.com/robots.txt"
        fetcher = FakeFetcher({robots_url: HttpResponse(robots_url, 503, {}, b"", robots_url)})
        cache = self._cache(fetcher)
        decision = cache.check(url)
        self.assertFalse(decision.allowed)
        self.assertIn("temporary disallow", decision.reason)
        cache.check(url)
        self.assertEqual(len(fetcher.calls), 2)

    def test_network_failure_means_temporary_disallow(self) -> None:
        url = "https://example.com/feed.xml"
        robots_url = "https://example.com/robots.txt"
        fetcher = FakeFetcher(
            {robots_url: HttpResponse(robots_url, None, {}, b"", robots_url, error="URLError: dns")}
        )
        decision = self._cache(fetcher).check(url)
        self.assertFalse(decision.allowed)
        self.assertIn("unreachable", decision.reason)

    def test_robots_redirect_is_followed(self) -> None:
        url = "https://example.com/feed.xml"
        start = "https://example.com/robots.txt"
        moved = "https://example.com/moved/robots.txt"
        fetcher = FakeFetcher(
            {
                start: HttpResponse(start, 301, {"location": moved}, b"", start),
                moved: robots_response(moved, "User-agent: *\nDisallow: /private\n"),
            }
        )
        cache = self._cache(fetcher)
        self.assertFalse(cache.check("https://example.com/private/feed.xml").allowed)
        self.assertTrue(cache.check("https://example.com/public/feed.xml").allowed)
        self.assertEqual([call[0] for call in fetcher.calls], [start, moved])

    def test_cache_hit_avoids_second_fetch_and_expires_after_ttl(self) -> None:
        url = "https://example.com/feed.xml"
        robots_url = "https://example.com/robots.txt"
        fetcher = FakeFetcher({robots_url: robots_response(robots_url, "User-agent: *\nDisallow: /private\n")})
        cache = self._cache(fetcher)
        self.assertFalse(cache.check("https://example.com/private/x").allowed)
        self.assertFalse(cache.check("https://example.com/private/y").allowed)
        self.assertEqual(len(fetcher.calls), 1)
        self.clock.advance(24 * 60 * 60 + 1)
        cache.check("https://example.com/private/z")
        self.assertEqual(len(fetcher.calls), 2)

    def test_cache_is_persisted_per_host(self) -> None:
        url = "https://example.com/feed.xml"
        robots_url = "https://example.com/robots.txt"
        fetcher = FakeFetcher({robots_url: robots_response(robots_url, "User-agent: *\nDisallow: /private\n")})
        self.assertFalse(self._cache(fetcher).check("https://example.com/private/x").allowed)

        failing = FakeFetcher({})
        second = RobotsCache(
            self.tmp / "robots",
            fetcher=failing,
            clock=self.clock,
            persist=True,
        )
        decision = second.check("https://example.com/private/y")
        self.assertFalse(decision.allowed)
        self.assertTrue(decision.cached)
        self.assertEqual(failing.calls, [])

    def test_different_hosts_have_separate_cache_entries(self) -> None:
        fetcher = FakeFetcher(
            {
                "https://a.example/robots.txt": robots_response(
                    "https://a.example/robots.txt", "User-agent: *\nDisallow: /private\n"
                ),
                "https://b.example/robots.txt": robots_response(
                    "https://b.example/robots.txt", "User-agent: *\nAllow: /\n"
                ),
            }
        )
        cache = self._cache(fetcher)
        self.assertFalse(cache.check("https://a.example/private").allowed)
        self.assertTrue(cache.check("https://b.example/private").allowed)
        self.assertEqual(len(fetcher.calls), 2)

    def test_robots_never_fetches_article_pages(self) -> None:
        url = "https://example.com/story/one"
        robots_url = "https://example.com/robots.txt"
        fetcher = FakeFetcher({robots_url: robots_response(robots_url, "User-agent: *\nAllow: /\n")})
        self._cache(fetcher).check(url)
        self.assertEqual([call[0] for call in fetcher.calls], [robots_url])


if __name__ == "__main__":
    unittest.main()
