#!/usr/bin/env python3
"""Keyword tagger + shared helpers for the commodities-news evaluation.

Pure functions, no I/O, so the same logic is used by the report, the
spot-check sampler and (later) the live alert path.
"""
from __future__ import annotations

import re

import keywords

Wordish = re.compile(r"\w")


def _compile(term: str) -> re.Pattern:
    """Word-boundary match that still works for terms ending in '+' or '.'."""
    return re.compile(rf"(?<!\w){term}(?!\w)", re.I)


_COMMODITY = {k: [(_compile(t), t) for t in v]
              for k, v in keywords.COMMODITY_KEYWORDS.items()}
_MACRO = {k: [(_compile(t), t) for t in v] for k, v in keywords.MACRO_KEYWORDS.items()}
_EXCL = [(re.compile(trig, re.I), [re.compile(s, re.I) for s in sups])
         for trig, sups in keywords.EXCLUSIONS]


def tag(text: str) -> dict[str, list[str]]:
    """Return {label: [matched keyword, ...]} for one piece of text."""
    if not text:
        return {}
    text = text.lower()
    out: dict[str, list[str]] = {}
    for group in (_COMMODITY, _MACRO):
        for label, pats in group.items():
            for pat, raw in pats:
                if not pat.search(text):
                    continue
                if _suppressed(pat, raw, text):
                    continue
                out.setdefault(label, []).append(raw)
    return out


def _suppressed(pat: re.Pattern, raw: str, text: str) -> bool:
    """True if an exclusion rule says this keyword is a false positive here."""
    for trig, sups in _EXCL:
        if trig.pattern.strip("\\b") not in raw:
            continue
        if any(s.search(text) for s in sups):
            return True
    return False


def commodity_labels(tags: dict[str, list[str]]) -> list[str]:
    return [k for k in keywords.COMMODITY_KEYWORDS if k in tags]


def macro_labels(tags: dict[str, list[str]]) -> list[str]:
    return [k for k in keywords.MACRO_KEYWORDS if k in tags]


def is_relevant(tags: dict[str, list[str]]) -> bool:
    return bool(tags)


def tag_items(con) -> int:
    """(Re)tag every smoke item in the database. Returns rows written."""
    con.executescript("""
        CREATE TABLE IF NOT EXISTS item_tags (
            item_id   INTEGER NOT NULL,
            label     TEXT NOT NULL,
            keywords  TEXT,
            PRIMARY KEY (item_id, label)
        );
    """)
    rows = con.execute(
        "SELECT id, title, substr(coalesce(desc_text,''),1,1200) AS d "
        "FROM smoke_items").fetchall()
    with con:
        con.execute("DELETE FROM item_tags")
        n = 0
        for r in rows:
            tags = tag(f"{r['title'] or ''} {r['d'] or ''}")
            for label, kws in tags.items():
                con.execute(
                    "INSERT OR REPLACE INTO item_tags(item_id,label,keywords) VALUES(?,?,?)",
                    (r["id"], label, ",".join(sorted(set(kws)))))
                n += 1
    return n
