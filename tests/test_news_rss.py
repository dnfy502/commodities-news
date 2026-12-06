from __future__ import annotations

import unittest
from pathlib import Path

import _support as support

from commodities.news.rss import FeedParseError, parse_date, parse_feed, strip_html

FIXTURES = support.ROOT / "fixtures" / "news"


def read(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


class RssFixtureTests(unittest.TestCase):
    def test_sample_rss_2_0(self) -> None:
        feed = parse_feed(read("sample_feed.xml"))
        self.assertEqual(feed.format, "rss")
        self.assertEqual(feed.title, "Synthetic Commodity Wire (fixture)")
        self.assertEqual(len(feed.items), 10)
        self.assertEqual(feed.diagnostics.skipped_items, 0)
        first = feed.items[0]
        self.assertEqual(first.title, "Gold jumps as Fed officials signal a slower path")
        self.assertEqual(first.guid, "gold-fomc-signal")
        self.assertEqual(first.link, "https://example.com/synthetic/gold-fed-signal")
        self.assertEqual(first.pub_utc.isoformat(), "2026-11-18T02:40:00+00:00")
        self.assertIn("Federal Reserve", first.description)
        self.assertEqual(feed.newest_item_utc.isoformat(), "2026-11-18T03:10:00+00:00")

    def test_atom_namespaces_alternate_link_and_content(self) -> None:
        feed = parse_feed(read("atom_feed.xml"))
        self.assertEqual(feed.format, "atom")
        self.assertEqual(len(feed.items), 4)
        self.assertEqual(feed.diagnostics.skipped_items, 1)
        self.assertEqual(feed.diagnostics.undated_items, 1)
        gold = feed.items[0]
        self.assertEqual(gold.title, "Gold & silver climb as the dollar slips")
        self.assertEqual(gold.guid, "tag:example.com,2026:atom-gold")
        self.assertEqual(gold.link, "https://example.com/atom/gold-silver")
        self.assertEqual(gold.pub_utc.isoformat(), "2026-11-18T03:12:00+00:00")
        self.assertIn("dollar index", gold.description)
        self.assertNotIn("<b>", gold.description)
        self.assertEqual(gold.author, "Synthetic Desk")

        copper = feed.items[1]
        # 02:40+05:30 is 21:10 UTC on the previous day.
        self.assertEqual(copper.pub_utc.isoformat(), "2026-11-17T21:10:00+00:00")

    def test_rdf_dc_date_and_content_encoded(self) -> None:
        feed = parse_feed(read("rdf_feed.xml"))
        self.assertEqual(feed.format, "rdf")
        self.assertEqual(len(feed.items), 2)
        self.assertEqual(feed.diagnostics.skipped_items, 1)
        crude = feed.items[0]
        self.assertEqual(crude.guid, "https://example.com/rdf/crude-opec")
        self.assertEqual(crude.pub_utc.isoformat(), "2026-11-18T02:25:00+00:00")
        self.assertIn("Brent and WTI", crude.description)

    def test_messy_cdata_entities_undated_and_malformed_item(self) -> None:
        feed = parse_feed(read("messy_feed.xml"))
        self.assertEqual(feed.format, "rss")
        self.assertEqual(len(feed.items), 3)
        self.assertEqual(feed.diagnostics.skipped_items, 1)
        self.assertEqual(feed.diagnostics.undated_items, 2)
        self.assertEqual(feed.items[0].title, "Copper & gold: a mixed session")
        self.assertIn('The "dollar" was steady.', feed.items[0].description)
        self.assertIsNone(feed.items[0].pub_utc)
        crude = feed.items[2]
        self.assertIn("crude draw", crude.description)
        self.assertIn("gasoline stocks", crude.description)
        self.assertEqual(crude.pub_utc.isoformat(), "2026-11-18T01:15:00+00:00")


class DateParsingTests(unittest.TestCase):
    def test_rfc_822(self) -> None:
        parsed = parse_date("Wed, 18 Nov 2026 02:40:00 +0000")
        self.assertEqual(parsed.isoformat(), "2026-11-18T02:40:00+00:00")

    def test_iso_z_and_offset(self) -> None:
        self.assertEqual(parse_date("2026-11-18T02:40:00Z").isoformat(), "2026-11-18T02:40:00+00:00")
        self.assertEqual(parse_date("2026-11-18T08:10:00+05:30").isoformat(), "2026-11-18T02:40:00+00:00")

    def test_naive_iso_and_fallbacks(self) -> None:
        self.assertEqual(parse_date("2026-11-18 02:40:00").isoformat(), "2026-11-18T02:40:00+00:00")
        self.assertEqual(parse_date("18 Nov 2026 02:40:00").isoformat(), "2026-11-18T02:40:00+00:00")

    def test_invalid_or_missing_is_none(self) -> None:
        self.assertIsNone(parse_date(None))
        self.assertIsNone(parse_date(""))
        self.assertIsNone(parse_date("not a date"))


class ParsingBehaviourTests(unittest.TestCase):
    def test_missing_dates_stay_none_and_are_counted(self) -> None:
        body = """<rss version="2.0"><channel><title>t</title><item>
        <title>No date here</title><link>https://example.com/a</link>
        <description>body</description></item></channel></rss>"""
        feed = parse_feed(body)
        self.assertEqual(len(feed.items), 1)
        self.assertIsNone(feed.items[0].pub_utc)
        self.assertEqual(feed.diagnostics.undated_items, 1)

    def test_malformed_item_is_skipped_but_feed_survives(self) -> None:
        body = """<rss version="2.0"><channel><title>t</title>
        <item><link>https://example.com/bad</link><description>no title</description></item>
        <item><title>Good</title><link>https://example.com/good</link>
        <pubDate>Wed, 18 Nov 2026 02:40:00 GMT</pubDate></item>
        </channel></rss>"""
        feed = parse_feed(body)
        self.assertEqual(len(feed.items), 1)
        self.assertEqual(feed.items[0].title, "Good")
        self.assertEqual(feed.diagnostics.skipped_items, 1)
        self.assertIn("item 1: missing title", feed.diagnostics.errors[0])

    def test_html_strip_and_entity_unescape(self) -> None:
        text = strip_html(
            "<p>Gold &amp; silver</p><script>alert(1)</script>"
            "<style>.x{}</style><br>up&nbsp;today"
        )
        self.assertEqual(text, "Gold & silver up today")

    def test_full_description_is_not_truncated(self) -> None:
        long_text = "word " * 1200
        body = (
            '<rss version="2.0"><channel><title>t</title><item><title>Long</title>'
            f"<link>https://example.com/long</link><description>{long_text}</description>"
            "</item></channel></rss>"
        )
        feed = parse_feed(body)
        self.assertGreater(len(feed.items[0].description), 4000)
        self.assertTrue(feed.items[0].description.startswith("word word"))

    def test_item_cap_at_200(self) -> None:
        items = "".join(
            f"<item><title>Item {index}</title><link>https://example.com/{index}</link>"
            f"<pubDate>Wed, 18 Nov 2026 02:40:00 GMT</pubDate></item>"
            for index in range(250)
        )
        body = f'<rss version="2.0"><channel><title>t</title>{items}</channel></rss>'
        feed = parse_feed(body)
        self.assertEqual(len(feed.items), 200)
        self.assertTrue(feed.diagnostics.capped)
        self.assertEqual(feed.diagnostics.total_items, 250)

    def test_non_xml_and_unsupported_root_raise(self) -> None:
        with self.assertRaises(FeedParseError):
            parse_feed(b"<rss><channel><item>")
        with self.assertRaises(FeedParseError):
            parse_feed(b"<html><body>not a feed</body></html>")
        with self.assertRaises(FeedParseError):
            parse_feed(b"")

    def test_future_dates_clamp_to_reference_now(self) -> None:
        body = """<rss version="2.0"><channel><title>t</title>
        <item><title>Broken clock</title><link>https://example.com/future</link>
        <pubDate>Wed, 18 Nov 2026 14:00:00 GMT</pubDate></item>
        <item><title>Slightly ahead</title><link>https://example.com/skew</link>
        <pubDate>Wed, 18 Nov 2026 04:30:00 GMT</pubDate></item>
        <item><title>Normal</title><link>https://example.com/normal</link>
        <pubDate>Wed, 18 Nov 2026 03:00:00 GMT</pubDate></item>
        </channel></rss>"""
        reference = parse_date("2026-11-18T04:00:00Z")
        feed = parse_feed(body, reference_now=reference)
        self.assertEqual(feed.diagnostics.future_items, 1)
        self.assertEqual(feed.items[0].pub_utc.isoformat(), "2026-11-18T04:00:00+00:00")
        self.assertEqual(feed.items[1].pub_utc.isoformat(), "2026-11-18T04:30:00+00:00")
        self.assertEqual(feed.items[2].pub_utc.isoformat(), "2026-11-18T03:00:00+00:00")
        # 04:30 is within the one-hour publisher-clock tolerance.
        self.assertEqual(feed.newest_item_utc.isoformat(), "2026-11-18T04:30:00+00:00")

    def test_without_reference_now_dates_are_not_clamped(self) -> None:
        body = """<rss version="2.0"><channel><title>t</title>
        <item><title>Future</title><link>https://example.com/future</link>
        <pubDate>Wed, 18 Nov 2026 14:00:00 GMT</pubDate></item>
        </channel></rss>"""
        feed = parse_feed(body)
        self.assertEqual(feed.diagnostics.future_items, 0)
        self.assertEqual(feed.items[0].pub_utc.isoformat(), "2026-11-18T14:00:00+00:00")

    def test_content_encoded_preferred_over_description(self) -> None:
        body = """<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
        <channel><title>t</title><item><title>Story</title>
        <link>https://example.com/x</link>
        <description>short teaser</description>
        <content:encoded><![CDATA[<p>full body text</p>]]></content:encoded>
        </item></channel></rss>"""
        feed = parse_feed(body)
        self.assertEqual(feed.items[0].description, "full body text")


if __name__ == "__main__":
    unittest.main()
