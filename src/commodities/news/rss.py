"""RSS 2.0, RSS 1.0/RDF and Atom parsing.

The parser is namespace-agnostic on local names, which is what makes
``content:encoded`` and ``dc:date`` work without a hard-coded namespace map.
It extracts one :class:`ParsedItem` per usable item and records diagnostics
instead of failing the whole feed when one item is malformed.

Design rules:

* item titles and descriptions are HTML-stripped, entity-unescaped and
  whitespace-normalised;
* the full description text is kept (no truncation);
* the feed is capped at 200 items, but the feed-level parse still succeeds;
* a missing or unparseable date leaves ``pub_utc=None`` and marks the item
  undated rather than inventing a time;
* when the caller supplies ``reference_now``, dates further ahead than
  :data:`DEFAULT_FUTURE_SKEW_SECONDS` are clamped to that instant so a feed
  with a broken publisher clock cannot inject future-dated items;
* malformed items are skipped individually; only a non-feed / non-XML document
  raises :class:`FeedParseError`.
"""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Iterable

from ..timeutil import ensure_utc, parse_utc

DEFAULT_MAX_ITEMS = 200
#: Publisher clocks drift; anything further ahead than this is a bad date.
DEFAULT_FUTURE_SKEW_SECONDS = 3600.0
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_ISO_LIKE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_FALLBACK_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d",
    "%d %b %Y %H:%M:%S",
    "%d %b %Y",
    "%a, %d %b %Y %H:%M:%S %Z",
    "%a, %d %b %Y %H:%M:%S",
)


class FeedParseError(ValueError):
    """The body is not a usable RSS/RDF/Atom document."""


@dataclass(frozen=True, slots=True)
class ParsedItem:
    guid: str
    link: str
    title: str
    description: str = ""
    pub_utc: datetime | None = None
    author: str = ""

    @property
    def undated(self) -> bool:
        return self.pub_utc is None

    def to_dict(self) -> dict[str, object]:
        return {
            "guid": self.guid,
            "link": self.link,
            "title": self.title,
            "description": self.description,
            "pub_utc": self.pub_utc.isoformat().replace("+00:00", "Z") if self.pub_utc else None,
            "author": self.author,
            "undated": self.undated,
        }


@dataclass(frozen=True, slots=True)
class ParseDiagnostics:
    format: str
    total_items: int
    parsed_items: int
    skipped_items: int
    undated_items: int
    future_items: int = 0
    capped: bool = False
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "format": self.format,
            "total_items": self.total_items,
            "parsed_items": self.parsed_items,
            "skipped_items": self.skipped_items,
            "undated_items": self.undated_items,
            "future_items": self.future_items,
            "capped": self.capped,
            "errors": list(self.errors),
        }


@dataclass(frozen=True, slots=True)
class ParsedFeed:
    format: str
    title: str
    items: tuple[ParsedItem, ...]
    diagnostics: ParseDiagnostics

    @property
    def newest_item_utc(self) -> datetime | None:
        dates = [item.pub_utc for item in self.items if item.pub_utc is not None]
        return max(dates) if dates else None

    @property
    def undated_items(self) -> int:
        return sum(1 for item in self.items if item.pub_utc is None)

    def to_dict(self) -> dict[str, object]:
        return {
            "format": self.format,
            "title": self.title,
            "items": [item.to_dict() for item in self.items],
            "diagnostics": self.diagnostics.to_dict(),
        }


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _namespace(tag: str) -> str:
    return tag[1:].split("}", 1)[0] if tag.startswith("{") else ""


def _element_text(element: ET.Element) -> str:
    return "".join(element.itertext())


def _first_text(item: ET.Element, local_names: Iterable[str]) -> str:
    wanted = tuple(name.lower() for name in local_names)
    for name in wanted:
        for child in item:
            if _local(child.tag) == name:
                text = _element_text(child).strip()
                if text:
                    return text
    return ""


def _strip_markup(value: str) -> str:
    text = html.unescape(value or "")
    # Twice, so double-encoded bodies such as &lt;p&gt;...&lt;/p&gt; are
    # reduced to text rather than leaving literal tags behind.
    for _ in range(2):
        text = _SCRIPT_STYLE_RE.sub(" ", text)
        text = _TAG_RE.sub(" ", text)
        text = html.unescape(text)
    text = text.replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def parse_date(value: str | None) -> datetime | None:
    """Parse RFC 822 and ISO 8601 dates, with a few common fallbacks."""

    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if _ISO_LIKE_RE.match(raw):
        try:
            return parse_utc(raw, field="feed date")
        except ValueError:
            pass
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        parsed = None
    if parsed is not None:
        return ensure_utc(parsed, field="feed date")
    try:
        return parse_utc(raw, field="feed date")
    except ValueError:
        pass
    for fmt in _FALLBACK_DATE_FORMATS:
        try:
            return ensure_utc(datetime.strptime(raw, fmt), field="feed date")
        except ValueError:
            continue
    return None


def _link_of(item: ET.Element) -> str:
    links = [child for child in item if _local(child.tag) == "link"]
    if not links:
        return ""
    # Atom: prefer rel="alternate", then any href, then element text.
    alternate = [
        link
        for link in links
        if (link.get("rel") or "alternate").lower() == "alternate" and link.get("href")
    ]
    if alternate:
        return (alternate[0].get("href") or "").strip()
    for link in links:
        href = (link.get("href") or "").strip()
        if href:
            return href
    for link in links:
        text = _element_text(link).strip()
        if text:
            return text
    return ""


def _guid_of(item: ET.Element) -> str:
    explicit = _first_text(item, ("guid", "id", "identifier"))
    if explicit:
        return explicit
    for key, value in item.attrib.items():
        if _local(key) == "about" and value.strip():
            return value.strip()
    return ""


def _description_of(item: ET.Element, feed_format: str) -> str:
    encoded = _first_text(item, ("encoded",))
    if encoded:
        return _strip_markup(encoded)
    if feed_format == "atom":
        raw = _first_text(item, ("content", "summary", "description"))
    else:
        raw = _first_text(item, ("description", "summary", "content"))
    return _strip_markup(raw)


def _date_of(item: ET.Element, feed_format: str) -> datetime | None:
    if feed_format == "atom":
        names = ("published", "issued", "created", "updated", "date", "pubdate")
    else:
        names = ("pubdate", "date", "published", "issued", "created", "updated")
    for name in names:
        for child in item:
            if _local(child.tag) != name:
                continue
            raw = _element_text(child).strip()
            if not raw:
                continue
            parsed = parse_date(raw)
            if parsed is not None:
                return parsed
    return None


def _author_of(item: ET.Element) -> str:
    for child in item:
        if _local(child.tag) not in ("author", "creator"):
            continue
        for sub in child:
            if _local(sub.tag) == "name":
                name = _element_text(sub).strip()
                if name:
                    return name
        text = _element_text(child).strip()
        if text:
            return text
    return ""


def _parse_item(item: ET.Element, feed_format: str) -> ParsedItem:
    title = _strip_markup(_first_text(item, ("title",)))
    if not title:
        raise ValueError("missing title")
    return ParsedItem(
        guid=_guid_of(item),
        link=_link_of(item),
        title=title,
        description=_description_of(item, feed_format),
        pub_utc=_date_of(item, feed_format),
        author=_author_of(item),
    )


def _feed_format(root: ET.Element) -> str:
    name = _local(root.tag)
    if name == "rss":
        return "rss"
    if name == "rdf":
        return "rdf"
    if name == "feed":
        return "atom"
    raise FeedParseError(f"unsupported feed root element {name!r}; expected rss, RDF or feed")


def _feed_title(root: ET.Element, feed_format: str) -> str:
    if feed_format in ("rss", "rdf"):
        for child in root:
            if _local(child.tag) == "channel":
                for element in child:
                    if _local(element.tag) == "title":
                        return _strip_markup(_element_text(element))
    return _strip_markup(_first_text(root, ("title",)))


def parse_feed(
    data: bytes | str,
    *,
    max_items: int = DEFAULT_MAX_ITEMS,
    reference_now: datetime | None = None,
    future_skew_seconds: float = DEFAULT_FUTURE_SKEW_SECONDS,
) -> ParsedFeed:
    """Parse one RSS/RDF/Atom body.

    Raises :class:`FeedParseError` for an empty body, invalid XML or a document
    whose root is not RSS, RDF or Atom.  Malformed individual items are skipped
    and reported in diagnostics.

    When ``reference_now`` is supplied, an item dated more than
    ``future_skew_seconds`` ahead of it is clamped to ``reference_now`` and
    counted in ``diagnostics.future_items``.  A publisher with a broken clock
    must not be able to seed a future-dated headline.
    """

    if max_items < 0:
        raise ValueError("max_items must be >= 0")
    if future_skew_seconds < 0:
        raise ValueError("future_skew_seconds must be >= 0")
    if isinstance(data, str):
        raw = data.encode("utf-8", "replace")
    else:
        raw = bytes(data)
    if not raw.strip():
        raise FeedParseError("empty feed body")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise FeedParseError(f"XML parse error: {exc}") from exc

    feed_format = _feed_format(root)
    feed_title = _feed_title(root, feed_format)
    candidates = [element for element in root.iter() if _local(element.tag) in ("item", "entry")]
    total = len(candidates)
    capped = total > max_items
    errors: list[str] = []
    items: list[ParsedItem] = []
    skipped = 0
    for index, element in enumerate(candidates[:max_items], start=1):
        try:
            items.append(_parse_item(element, feed_format))
        except ValueError as exc:
            skipped += 1
            if len(errors) < 25:
                errors.append(f"item {index}: {exc}")

    future_items = 0
    if reference_now is not None:
        reference = ensure_utc(reference_now, field="feed reference now")
        latest_allowed = reference + timedelta(seconds=future_skew_seconds)
        clamped: list[ParsedItem] = []
        for item in items:
            if item.pub_utc is not None and item.pub_utc > latest_allowed:
                future_items += 1
                clamped.append(replace(item, pub_utc=reference))
            else:
                clamped.append(item)
        items = clamped

    diagnostics = ParseDiagnostics(
        format=feed_format,
        total_items=total,
        parsed_items=len(items),
        skipped_items=skipped,
        undated_items=sum(1 for item in items if item.pub_utc is None),
        future_items=future_items,
        capped=capped,
        errors=tuple(errors),
    )
    return ParsedFeed(format=feed_format, title=feed_title, items=tuple(items), diagnostics=diagnostics)


strip_html = _strip_markup

__all__ = [
    "DEFAULT_FUTURE_SKEW_SECONDS",
    "DEFAULT_MAX_ITEMS",
    "FeedParseError",
    "ParseDiagnostics",
    "ParsedFeed",
    "ParsedItem",
    "parse_date",
    "parse_feed",
    "strip_html",
]
