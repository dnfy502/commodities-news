"""News collection package (phase 3).

Public entry points are imported lazily so that importing a leaf module (for
example ``commodities.news.rss``) never pulls in the database collector or the
provider contract.
"""

from __future__ import annotations

__all__ = [
    "FeedPollSummary",
    "NewsCollectorResult",
    "RobotsCache",
    "RobotsDecision",
    "RssNewsProvider",
    "TagResult",
    "Tagger",
    "classify_verdict",
    "feeds_stale_since",
    "parse_feed",
    "run_news_collector",
]


def __getattr__(name: str):  # pragma: no cover - trivial lazy import shim
    if name in ("FeedPollSummary", "NewsCollectorResult", "run_news_collector"):
        from . import collector

        return getattr(collector, name)
    if name in ("RobotsCache", "RobotsDecision"):
        from . import robots

        return getattr(robots, name)
    if name in ("TagResult", "Tagger"):
        from . import tagging

        return getattr(tagging, name)
    if name in ("classify_verdict", "feeds_stale_since"):
        from . import health

        return getattr(health, name)
    if name == "parse_feed":
        from .rss import parse_feed

        return parse_feed
    if name == "RssNewsProvider":
        from ..providers.news import RssNewsProvider

        return RssNewsProvider
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
