from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import _support as support

from commodities.config import load_config
from commodities.db import init_db, sync_feeds
from commodities.news.collector import run_news_collector
from commodities.news.http import HostRateLimiter, HttpResponse
from commodities.timeutil import parse_utc

NOW = parse_utc("2026-11-18T04:00:00Z")
SAMPLE = (support.ROOT / "fixtures" / "news" / "sample_feed.xml").read_bytes()
MESSY = (support.ROOT / "fixtures" / "news" / "messy_feed.xml").read_bytes()
ATOM = (support.ROOT / "fixtures" / "news" / "atom_feed.xml").read_bytes()


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.value

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.value += seconds


class FakeFetcher:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, *, timeout: float = 25.0, headers=None) -> HttpResponse:
        self.calls.append((url, dict(headers or {})))
        return self.handler(url, dict(headers or {}))


def robots_404(url: str) -> HttpResponse:
    return HttpResponse(url=url, status=404, headers={}, body=b"", final_url=url)


def body_response(url: str, body: bytes, status: int = 200, headers=None) -> HttpResponse:
    return HttpResponse(
        url=url,
        status=status,
        headers=headers or {"content-type": "application/xml"},
        body=body,
        final_url=url,
    )


class CollectorTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = init_db(self.tmp / "test.db")
        self.cache = self.tmp / "cache"

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def config(self, feeds: list[dict[str, object]]):
        data = support.base_config()
        data["feeds"] = feeds
        path = support.write_config(self.tmp, data)
        return load_config(path, load_env=False)

    def feed(self, name: str, path: str = "/feed.xml", *, role: str = "wire") -> dict[str, object]:
        return {
            "name": name,
            "url": f"https://{name}.example{path}",
            "role": role,
            "enabled": True,
            "reason": "",
        }

    def run_collector(self, config, fetcher, *, dry_run: bool = False, limiter=None, retry_sleep=None):
        return run_news_collector(
            config,
            self.conn,
            now=NOW,
            dry_run=dry_run,
            fetcher=fetcher,
            cache_dir=self.cache,
            # Tests that are not about politeness disable the real 1s gate.
            limiter=limiter if limiter is not None else HostRateLimiter(0.0),
            retry_sleep=retry_sleep or (lambda _seconds: None),
        )


class CollectorPipelineTests(CollectorTestCase):
    def test_finished_utc_uses_the_injected_clock(self) -> None:
        config = self.config([self.feed("wire_one")])

        def handler(url: str, headers):
            if url.endswith("/robots.txt"):
                return robots_404(url)
            return body_response(url, SAMPLE)

        result = self.run_collector(config, FakeFetcher(handler))
        self.assertEqual(result.started_utc, NOW)
        self.assertEqual(result.finished_utc, NOW)

    def test_future_dated_items_are_clamped_to_poll_time(self) -> None:
        config = self.config([self.feed("skewed")])
        body = """<rss version="2.0"><channel><title>Broken clock</title>
        <item><title>Gold story from the future</title>
        <link>https://example.com/future</link><guid>future</guid>
        <pubDate>Wed, 18 Nov 2026 14:00:00 GMT</pubDate></item>
        </channel></rss>"""

        def handler(url: str, headers):
            if url.endswith("/robots.txt"):
                return robots_404(url)
            return body_response(url, body.encode("utf-8"))

        result = self.run_collector(config, FakeFetcher(handler))
        summary = result.feeds[0]
        self.assertEqual(summary.status, "alive")
        self.assertEqual(summary.newest_item_utc, NOW)
        self.assertTrue(
            any("clamped 1 future-dated" in note for note in summary.notes), summary.notes
        )
        row = self.conn.execute("SELECT pub_utc FROM items").fetchone()
        self.assertEqual(row["pub_utc"], "2026-11-18T04:00:00Z")
        feed_row = self.conn.execute("SELECT newest_item_utc FROM feeds").fetchone()
        self.assertEqual(feed_row["newest_item_utc"], "2026-11-18T04:00:00Z")

    def test_stores_once_tags_and_updates_health(self) -> None:
        config = self.config([self.feed("wire_a"), self.feed("wire_b")])

        def handler(url: str, headers):
            if url.endswith("/robots.txt"):
                return robots_404(url)
            if url.startswith("https://wire_a.example"):
                return body_response(url, SAMPLE)
            return body_response(url, MESSY)

        fetcher = FakeFetcher(handler)
        first = self.run_collector(config, fetcher)
        self.assertEqual(first.feeds_polled, 2)
        self.assertEqual(first.items_parsed, 13)
        self.assertEqual(first.items_new, 13)
        self.assertEqual(first.items_duplicate, 0)
        self.assertEqual(first.health["alive"], 2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 13)
        self.assertEqual(first.items_backlog, 5)

        row = self.conn.execute(
            "SELECT commodities, themes FROM items WHERE title LIKE 'Gold jumps%'"
        ).fetchone()
        self.assertIn("gold", json.loads(row["commodities"]))
        self.assertIn("fed", json.loads(row["themes"]))

        health = {row["name"]: row for row in self.conn.execute("SELECT * FROM feeds")}
        self.assertEqual(health["wire_a"]["last_status"], "alive")
        self.assertEqual(health["wire_a"]["last_http_status"], 200)
        self.assertEqual(health["wire_a"]["last_checked_utc"], "2026-11-18T04:00:00Z")
        self.assertEqual(health["wire_a"]["newest_item_utc"], "2026-11-18T03:10:00Z")

        second = self.run_collector(config, fetcher)
        self.assertEqual(second.items_new, 0)
        self.assertEqual(second.items_duplicate, 13)
        self.assertEqual(second.duplicates_by_reason["guid"], 13)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 13)

    def test_one_failing_feed_does_not_stop_others(self) -> None:
        config = self.config([self.feed("good"), self.feed("bad"), self.feed("gone")])
        calls = {"bad": 0}

        def handler(url: str, headers):
            if url.endswith("/robots.txt"):
                return robots_404(url)
            if url.startswith("https://good.example"):
                return body_response(url, SAMPLE)
            if url.startswith("https://bad.example"):
                calls["bad"] += 1
                return HttpResponse(url=url, status=None, headers={}, body=b"", final_url=url, error="URLError: dns")
            return HttpResponse(url=url, status=404, headers={}, body=b"", final_url=url)

        result = self.run_collector(config, FakeFetcher(handler))
        statuses = {feed.feed_name: feed.status for feed in result.feeds}
        self.assertEqual(statuses["good"], "alive")
        self.assertEqual(statuses["bad"], "unreachable")
        self.assertEqual(statuses["gone"], "dead")
        self.assertEqual(result.health["alive"], 1)
        self.assertEqual(result.health["unreachable"], 1)
        self.assertEqual(result.health["dead"], 1)
        self.assertEqual(calls["bad"], 3)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 10)
        self.assertEqual(len(result.errors), 2)

    def test_first_poll_backlog_then_later_poll_is_normal(self) -> None:
        config = self.config([self.feed("wire_a")])
        current = {"body": b""}
        old_item = """<item><title>Old gold story</title><link>https://example.com/old</link>
        <guid>old</guid><pubDate>Tue, 17 Nov 2026 20:00:00 GMT</pubDate></item>"""
        fresh_item = """<item><title>Fresh gold story</title><link>https://example.com/fresh</link>
        <guid>fresh</guid><pubDate>Wed, 18 Nov 2026 03:30:00 GMT</pubDate></item>"""

        def feed_body(*items: str) -> bytes:
            return (
                '<rss version="2.0"><channel><title>t</title>'
                + "".join(items)
                + "</channel></rss>"
            ).encode()

        current["body"] = feed_body(old_item)

        def handler(url: str, headers):
            if url.endswith("/robots.txt"):
                return robots_404(url)
            return body_response(url, current["body"])

        first = self.run_collector(config, FakeFetcher(handler))
        self.assertEqual(first.items_new, 1)
        self.assertEqual(first.items_backlog, 1)
        row = self.conn.execute("SELECT is_backlog FROM items WHERE guid = 'old'").fetchone()
        self.assertEqual(row["is_backlog"], 1)

        current["body"] = feed_body(old_item, fresh_item)
        second = self.run_collector(config, FakeFetcher(handler))
        self.assertEqual(second.items_new, 1)
        self.assertEqual(second.items_backlog, 0)
        fresh_row = self.conn.execute("SELECT is_backlog FROM items WHERE guid = 'fresh'").fetchone()
        old_row = self.conn.execute("SELECT is_backlog FROM items WHERE guid = 'old'").fetchone()
        self.assertEqual(fresh_row["is_backlog"], 0)
        self.assertEqual(old_row["is_backlog"], 1)

    def test_dry_run_writes_nothing(self) -> None:
        config = self.config([self.feed("wire_a")])
        sync_feeds(self.conn, config.feeds, now=NOW)

        def handler(url: str, headers):
            if url.endswith("/robots.txt"):
                return robots_404(url)
            return body_response(url, SAMPLE)

        result = self.run_collector(config, FakeFetcher(handler), dry_run=True)
        self.assertTrue(result.dry_run)
        self.assertEqual(result.items_new, 10)
        self.assertEqual(result.items_backlog, 3)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 0)
        row = self.conn.execute("SELECT last_status FROM feeds").fetchone()
        self.assertIsNone(row["last_status"])
        self.assertFalse((self.cache / "news").exists())

    def test_conditional_get_304_reuses_health(self) -> None:
        config = self.config([self.feed("wire_a")])
        state = {"requests": 0}

        def handler(url: str, headers):
            if url.endswith("/robots.txt"):
                return robots_404(url)
            state["requests"] += 1
            if headers.get("If-None-Match") == '"v1"':
                return HttpResponse(url=url, status=304, headers={"etag": '"v1"'}, body=b"", final_url=url)
            return body_response(url, SAMPLE, headers={"content-type": "application/xml", "etag": '"v1"'})

        first = self.run_collector(config, FakeFetcher(handler))
        self.assertEqual(first.items_new, 10)
        second = self.run_collector(config, FakeFetcher(handler))
        self.assertEqual(second.items_new, 0)
        self.assertTrue(second.feeds[0].not_modified)
        self.assertEqual(second.feeds[0].http_status, 304)
        self.assertEqual(second.feeds[0].status, "alive")
        row = self.conn.execute("SELECT last_http_status, last_status FROM feeds").fetchone()
        self.assertEqual(row["last_http_status"], 304)
        self.assertEqual(row["last_status"], "alive")
        self.assertTrue(any((self.cache / "news").iterdir()))

    def test_cross_feed_title_dedupe(self) -> None:
        config = self.config([self.feed("feed_a"), self.feed("feed_b")])
        body = """<rss version="2.0"><channel><title>t</title><item>
        <title>Gold jumps as Fed signals a slower path</title>
        <link>https://example.com/{name}</link><guid>{name}</guid>
        <pubDate>Wed, 18 Nov 2026 03:00:00 GMT</pubDate>
        </item></channel></rss>"""

        def handler(url: str, headers):
            if url.endswith("/robots.txt"):
                return robots_404(url)
            name = "a" if "feed_a" in url else "b"
            return body_response(url, body.format(name=name).encode())

        result = self.run_collector(config, FakeFetcher(handler))
        self.assertEqual(result.items_new, 1)
        self.assertEqual(result.items_duplicate, 1)
        self.assertEqual(result.duplicates_by_reason["title"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 1)

    def test_robots_disallow_blocks_without_fetching_feed(self) -> None:
        config = self.config([self.feed("wire_a", "/private/feed.xml")])
        fetcher = FakeFetcher(
            lambda url, headers: (
                HttpResponse(
                    url=url,
                    status=200,
                    headers={"content-type": "text/plain"},
                    body=b"User-agent: *\nDisallow: /private\n",
                    final_url=url,
                )
                if url.endswith("/robots.txt")
                else body_response(url, SAMPLE)
            )
        )
        result = self.run_collector(config, fetcher)
        self.assertEqual(result.feeds[0].status, "blocked")
        self.assertFalse(result.feeds[0].robots_allowed)
        self.assertEqual(result.items_new, 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 0)
        self.assertFalse(any(not call[0].endswith("/robots.txt") for call in fetcher.calls))
        row = self.conn.execute("SELECT last_status FROM feeds").fetchone()
        self.assertEqual(row["last_status"], "blocked")

    def test_collector_applies_host_rate_limit(self) -> None:
        config = self.config([self.feed("wire_a")])
        clock = FakeClock()
        limiter = HostRateLimiter(1.0, clock=clock.time, sleep=clock.sleep)

        def handler(url: str, headers):
            if url.endswith("/robots.txt"):
                return robots_404(url)
            return body_response(url, SAMPLE)

        self.run_collector(config, FakeFetcher(handler), limiter=limiter)
        # robots.txt then feed on the same host: at least one 1s wait.
        self.assertGreaterEqual(sum(clock.sleeps), 1.0)


class RateLimiterTests(unittest.TestCase):
    def test_spacing_per_host_with_fake_clock(self) -> None:
        clock = FakeClock()
        limiter = HostRateLimiter(1.0, clock=clock.time, sleep=clock.sleep)
        self.assertEqual(limiter.wait("a.example"), 0.0)
        self.assertAlmostEqual(limiter.wait("a.example"), 1.0)
        self.assertAlmostEqual(limiter.wait("a.example"), 1.0)
        self.assertEqual(limiter.wait("b.example"), 0.0)
        self.assertEqual(clock.sleeps, [1.0, 1.0])


if __name__ == "__main__":
    unittest.main()
