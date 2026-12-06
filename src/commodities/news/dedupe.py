"""Cross-feed deduplication.

Two identities are global and enforced by SQLite uniqueness as well:

* ``guid`` (exact string);
* ``link_hash`` from :func:`commodities.models.hash_link`.

Cross-feed title dedupe is applied in application code because two outlets
often publish the same headline under different links.  It is deliberately
conservative:

* exact normalised title within a configurable window (default 36 hours), or
* token-set Jaccard similarity >= 0.9 within that window.

The Jaccard fallback is high because it must not collapse genuinely different
headlines that merely share a generic word.  Titles that differ by one token
out of ten still score below the threshold, so they remain separate.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..models import FeedItem, hash_link, normalise_title
from ..timeutil import resolve_now, to_utc_iso

DEFAULT_TITLE_WINDOW_HOURS = 36.0
JACCARD_THRESHOLD = 0.9
_MAX_CANDIDATES = 2000


@dataclass(frozen=True, slots=True)
class DedupeDecision:
    duplicate: bool
    reason: str = ""  # "guid" | "link" | "title" | ""
    existing_id: int | None = None
    detail: str = ""

    @classmethod
    def unique(cls) -> "DedupeDecision":
        return cls(False)

    @classmethod
    def duplicate_of(cls, reason: str, existing_id: int | None = None, detail: str = "") -> "DedupeDecision":
        return cls(True, reason, existing_id, detail)

    def to_dict(self) -> dict[str, object]:
        return {
            "duplicate": self.duplicate,
            "reason": self.reason,
            "existing_id": self.existing_id,
            "detail": self.detail,
        }


def token_set(title: str) -> frozenset[str]:
    normalised = normalise_title(title)
    return frozenset(normalised.split()) if normalised else frozenset()


def jaccard(left: frozenset[str], right: frozenset[str]) -> float:
    if not left and not right:
        return 1.0
    if not left or not right:
        return 0.0
    union = left | right
    if not union:
        return 1.0
    return len(left & right) / len(union)


class Deduper:
    """Checks one item against the database and items already seen this run."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        window_hours: float = DEFAULT_TITLE_WINDOW_HOURS,
        jaccard_threshold: float = JACCARD_THRESHOLD,
    ) -> None:
        if window_hours < 0:
            raise ValueError("window_hours must be >= 0")
        if not 0.0 <= jaccard_threshold <= 1.0:
            raise ValueError("jaccard_threshold must be between 0 and 1")
        self.conn = conn
        self.window_hours = float(window_hours)
        self.jaccard_threshold = float(jaccard_threshold)
        self._run_guids: set[str] = set()
        self._run_links: set[str] = set()
        self._run_titles: list[tuple[str, datetime | None, int | None]] = []

    def check(self, item: FeedItem, *, now: datetime | None = None) -> DedupeDecision:
        guid = (item.guid or "").strip()
        if guid:
            if guid in self._run_guids:
                return DedupeDecision.duplicate_of("guid", detail="already seen in this run")
            row = self.conn.execute("SELECT id FROM items WHERE guid = ? LIMIT 1", (guid,)).fetchone()
            if row is not None:
                return DedupeDecision.duplicate_of("guid", int(row["id"]), "guid exists in database")

        link_hash = item.link_hash
        if link_hash:
            if link_hash in self._run_links:
                return DedupeDecision.duplicate_of("link", detail="link already seen in this run")
            row = self.conn.execute(
                "SELECT id FROM items WHERE link_hash = ? LIMIT 1", (link_hash,)
            ).fetchone()
            if row is not None:
                return DedupeDecision.duplicate_of("link", int(row["id"]), "link hash exists in database")

        title_norm = normalise_title(item.title)
        if not title_norm:
            return DedupeDecision.unique()

        for seen_norm, seen_pub, seen_id in self._run_titles:
            if not _within_window(item.pub_utc, seen_pub, self.window_hours):
                continue
            if seen_norm == title_norm:
                return DedupeDecision.duplicate_of("title", seen_id, "normalised title already seen in this run")
            score = jaccard(frozenset(title_norm.split()), frozenset(seen_norm.split()))
            if score >= self.jaccard_threshold:
                return DedupeDecision.duplicate_of(
                    "title", seen_id, f"near-duplicate title (jaccard={score:.3f}, in this run)"
                )

        anchor = item.pub_utc or item.first_seen_utc or resolve_now(now)
        start, end = _window_bounds(anchor, self.window_hours)
        exact = self._exact_title(title_norm, item.pub_utc, start, end)
        if exact is not None:
            return DedupeDecision.duplicate_of("title", int(exact["id"]), "exact normalised title in window")

        near = self._near_title(title_norm, item.pub_utc, start, end)
        if near is not None:
            row_id, score = near
            return DedupeDecision.duplicate_of(
                "title", row_id, f"near-duplicate title (jaccard={score:.3f})"
            )
        return DedupeDecision.unique()

    def remember(self, item: FeedItem, *, row_id: int | None = None) -> None:
        """Record an accepted item so later items in the same run dedupe against it."""

        guid = (item.guid or "").strip()
        if guid:
            self._run_guids.add(guid)
        link_hash = item.link_hash
        if link_hash:
            self._run_links.add(link_hash)
        title_norm = normalise_title(item.title)
        if title_norm:
            self._run_titles.append((title_norm, item.pub_utc, row_id))

    def conflict_reason(self, item: FeedItem) -> str:
        """Best-effort audit reason for a database conflict after insert."""

        guid = (item.guid or "").strip()
        if guid and self.conn.execute("SELECT 1 FROM items WHERE guid = ? LIMIT 1", (guid,)).fetchone():
            return "guid"
        link_hash = item.link_hash
        if link_hash and self.conn.execute(
            "SELECT 1 FROM items WHERE link_hash = ? LIMIT 1", (link_hash,)
        ).fetchone():
            return "link"
        title_norm = normalise_title(item.title)
        anchor = item.pub_utc or item.first_seen_utc
        if title_norm and anchor is not None:
            start, end = _window_bounds(anchor, self.window_hours)
            if self._exact_title(title_norm, item.pub_utc, start, end) is not None:
                return "title"
        return ""

    # -- queries --------------------------------------------------------

    def _exact_title(
        self, title_norm: str, pub: datetime | None, start: str, end: str
    ) -> sqlite3.Row | None:
        if pub is not None:
            return self.conn.execute(
                """
                SELECT id FROM items
                WHERE title_norm = ? AND pub_utc IS NOT NULL AND pub_utc BETWEEN ? AND ?
                ORDER BY id LIMIT 1
                """,
                (title_norm, start, end),
            ).fetchone()
        return self.conn.execute(
            """
            SELECT id FROM items
            WHERE title_norm = ? AND pub_utc IS NULL AND first_seen_utc BETWEEN ? AND ?
            ORDER BY id LIMIT 1
            """,
            (title_norm, start, end),
        ).fetchone()

    def _near_title(
        self, title_norm: str, pub: datetime | None, start: str, end: str
    ) -> tuple[int, float] | None:
        if pub is not None:
            rows = self.conn.execute(
                """
                SELECT id, title_norm FROM items
                WHERE pub_utc IS NOT NULL AND pub_utc BETWEEN ? AND ?
                ORDER BY id LIMIT ?
                """,
                (start, end, _MAX_CANDIDATES),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT id, title_norm FROM items
                WHERE pub_utc IS NULL AND first_seen_utc BETWEEN ? AND ?
                ORDER BY id LIMIT ?
                """,
                (start, end, _MAX_CANDIDATES),
            ).fetchall()
        tokens = frozenset(title_norm.split())
        best: tuple[int, float] | None = None
        for row in rows:
            score = jaccard(tokens, frozenset(str(row["title_norm"]).split()))
            if score >= self.jaccard_threshold and (best is None or score > best[1]):
                best = (int(row["id"]), score)
        return best


def _window_bounds(anchor: datetime, window_hours: float) -> tuple[str, str]:
    delta = timedelta(hours=window_hours)
    return to_utc_iso(anchor - delta), to_utc_iso(anchor + delta)


def _within_window(left: datetime | None, right: datetime | None, window_hours: float) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return abs((left - right).total_seconds()) <= window_hours * 3600


def link_identity(url: str) -> str:
    """Small convenience wrapper used by callers/tests."""

    return hash_link(url)


__all__ = [
    "DEFAULT_TITLE_WINDOW_HOURS",
    "DedupeDecision",
    "Deduper",
    "JACCARD_THRESHOLD",
    "jaccard",
    "link_identity",
    "token_set",
]
