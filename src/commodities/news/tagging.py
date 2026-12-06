"""Deterministic commodity and theme keyword tagging.

Adapted from the phase-1 ``keywords.py`` / ``tagger.py`` but tightened where
the hand-check found false positives:

* matching is on word boundaries and case-folded;
* ``palm oil`` / ``olive oil`` / other edible oils are not crude;
* bare ``build`` is not an inventory signal (only phrases such as
  ``crude build`` are);
* incidental geography is suppressed: country/region names tag geopolitics
  only when a conflict/disruption cue is present, China's country name only
  from the title, and Saudi only in an oil context;
* configured instrument aliases are added to the seed keyword table.

The tagger has no I/O and is safe to share between threads after construction.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Mapping

COMMODITY_ORDER: tuple[str, ...] = ("gold", "silver", "copper", "crude")
THEME_ORDER: tuple[str, ...] = ("fed", "dollar", "china", "opec", "geopolitics", "inventories")

# A trailing "*" means a prefix stem (e.g. "inventor*" matches inventory and
# inventories).  Everything else is a literal phrase.
COMMODITY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "gold": (
        "gold",
        "bullion",
        "xau",
        "sovereign gold bond",
        "gold etf",
        "gold rate",
        "gold price",
        "precious metal*",
        "gold miner*",
        "gold mining",
        "gold import*",
        "gold export*",
        "gold demand",
    ),
    "silver": (
        "silver",
        "xag",
        "silver price",
        "silver etf",
        "silver institute",
        "silver miner*",
        "silver mining",
        "silver import*",
        "silver export*",
        "silver demand",
    ),
    "copper": (
        "copper",
        "lme copper",
        "comex copper",
        "copper cathode",
        "copper concentrate",
        "copper mine*",
        "copper smelter*",
        "hindalco",
        "vedanta",
        "freeport",
    ),
    "crude": (
        "crude",
        "brent",
        "wti",
        "oil",
        "opec",
        "petroleum",
        "barrel*",
        "diesel",
        "gasoline",
        "petrol",
        "refinery",
        "refineries",
        "aramco",
        "sour crude",
        "oilfield*",
        "oil field*",
    ),
}

THEME_KEYWORDS: dict[str, tuple[str, ...]] = {
    "fed": (
        "fed",
        "federal reserve",
        "fomc",
        "powell",
        "rate cut*",
        "rate hike*",
        "interest rate*",
        "monetary policy",
        "central bank*",
    ),
    "dollar": (
        "dollar*",
        "dxy",
        "greenback",
        "usd",
        "rupee",
        "currency",
        "forex",
        "exchange rate*",
    ),
    "china": (
        "china",
        "chinese",
        "beijing",
        "pboc",
        "yuan",
        "renminbi",
        "stimulus",
        "property crisis",
    ),
    "opec": (
        "opec",
        "opec+",
        "aramco",
        "saudi",
        "oil minister*",
    ),
    "geopolitics": (
        "war",
        "wars",
        "warfare",
        "sanction*",
        "tariff*",
        "conflict*",
        "geopolitical",
        "red sea",
        "houthi*",
        "russia*",
        "ukraine*",
        "israel*",
        "iran*",
        "middle east",
        "election*",
        "coup*",
        "embargo*",
        "blockade*",
        "military",
        "missile*",
        "drone*",
        "invasion*",
        "airstrike*",
        "attack*",
        "tension*",
        "unrest",
        "protest*",
    ),
    "inventories": (
        "inventor*",
        "stockpile*",
        "crude stocks",
        "crude stock",
        "oil stocks",
        "oil stock",
        "gasoline stocks",
        "distillate stocks",
        "eia report*",
        "api report*",
        "warehouse*",
        "lme stocks",
        "comex stocks",
        "copper stocks",
        "copper stock",
        "draw",
        "draws",
        "crude build",
        "crude builds",
        "inventory build",
        "stock build",
        "gasoline build",
        "distillate build",
        "oil build",
        "supply glut",
        "stock data",
        "storage data",
    ),
}

# Keyword-specific false-positive suppressors.  Values are literal phrases.
EXCLUSIONS: dict[str, tuple[str, ...]] = {
    "oil": (
        "palm oil",
        "olive oil",
        "essential oil",
        "hair oil",
        "cooking oil",
        "oilseed",
        "mustard oil",
        "edible oil",
        "oil paint",
    ),
    "draw": (
        "draw up",
        "draw on",
        "draw from",
        "draw attention",
        "draw a conclusion",
    ),
    "draws": (
        "draws up",
        "draws on",
        "draws from",
        "draws attention",
        "draws a conclusion",
    ),
}

_GEOGRAPHY_TERMS = frozenset({"russia", "ukraine", "israel", "iran", "middle east"})
_CHINA_TITLE_TERMS = frozenset({"china", "chinese", "beijing"})
_CONFLICT_CUES = (
    "war",
    "wars",
    "warfare",
    "attack",
    "strike",
    "sanction",
    "conflict",
    "tension",
    "blockade",
    "embargo",
    "missile",
    "drone",
    "military",
    "troop",
    "invasion",
    "coup",
    "protest",
    "unrest",
    "disrupt",
    "shelling",
    "bombing",
    "airstrike",
    "peace talk",
    "geopolitical",
)
_OIL_CONTEXT = ("crude", "oil", "petroleum", "barrel", "gasoline", "diesel", "opec")
_METAL_CONTEXT = (
    "tungsten",
    "alumina",
    "sugar",
    "nickel",
    "zinc",
    "cobalt",
    "lithium",
    "rare earth",
    "uranium",
)


def _term_key(term: str) -> str:
    return term[:-1].casefold() if term.endswith("*") else term.casefold()


def _compile(term: str) -> re.Pattern[str] | None:
    body = term.strip()
    if not body:
        return None
    if body.endswith("*"):
        pattern = re.escape(body[:-1]) + r"\w*"
    else:
        pattern = re.escape(body)
    return re.compile(rf"(?<!\w){pattern}(?!\w)", re.IGNORECASE | re.UNICODE)


@dataclass(frozen=True, slots=True)
class _Keyword:
    label: str
    term: str
    pattern: re.Pattern[str]
    scope: str = "any"  # any | china_title | geo_conflict | opec_context


@dataclass(frozen=True, slots=True)
class TagResult:
    commodities: tuple[str, ...]
    themes: tuple[str, ...]
    matches: tuple[tuple[str, str], ...] = ()

    @property
    def matched(self) -> dict[str, tuple[str, ...]]:
        grouped: dict[str, list[str]] = {}
        for label, term in self.matches:
            grouped.setdefault(label, []).append(term)
        return {label: tuple(terms) for label, terms in grouped.items()}

    # Tuple-like access so callers can write:
    #     commodities, themes = tag(title)
    def __iter__(self):
        yield self.commodities
        yield self.themes

    def __len__(self) -> int:
        return 2

    def __getitem__(self, index: int):
        return (self.commodities, self.themes)[index]

    def to_dict(self) -> dict[str, object]:
        return {
            "commodities": list(self.commodities),
            "themes": list(self.themes),
            "matches": [{"label": label, "keyword": term} for label, term in self.matches],
        }


def _dedupe_terms(terms: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for term in terms:
        cleaned = term.strip()
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
    return tuple(out)


class Tagger:
    """Compiled keyword tagger.  Construct once per collector run."""

    def __init__(self, instruments: Mapping[str, object] | None = None) -> None:
        configured = instruments or {}
        commodity_order: list[str] = list(configured.keys())
        for name in COMMODITY_ORDER:
            if name not in commodity_order:
                commodity_order.append(name)
        self.commodity_order = tuple(commodity_order)

        commodity_terms: dict[str, tuple[str, ...]] = {}
        for label in self.commodity_order:
            terms = list(COMMODITY_KEYWORDS.get(label, ()))
            config = configured.get(label)
            if config is not None:
                terms.append(label)
                display = getattr(config, "display_name", "")
                if display:
                    terms.append(display)
                terms.extend(getattr(config, "aliases", ()) or ())
            if not terms:
                continue
            commodity_terms[label] = _dedupe_terms(terms)
        self._commodity = self._compile_commodities(commodity_terms)
        self._theme = self._compile_themes()
        self._commodity_labels = tuple(label for label in self.commodity_order if label in commodity_terms)

    def _compile_commodities(
        self,
        commodity_terms: Mapping[str, tuple[str, ...]],
    ) -> tuple[_Keyword, ...]:
        compiled: list[_Keyword] = []
        for label, terms in commodity_terms.items():
            for term in terms:
                pattern = _compile(term)
                if pattern is not None:
                    compiled.append(_Keyword(label, term, pattern))
        return tuple(compiled)

    def _compile_themes(self) -> tuple[_Keyword, ...]:
        compiled: list[_Keyword] = []
        for label in THEME_ORDER:
            for term in THEME_KEYWORDS[label]:
                pattern = _compile(term)
                if pattern is None:
                    continue
                key = _term_key(term)
                if label == "china" and key in _CHINA_TITLE_TERMS:
                    scope = "china_title"
                elif label == "geopolitics" and key in _GEOGRAPHY_TERMS:
                    scope = "geo_conflict"
                elif label == "opec" and key == "saudi":
                    scope = "opec_context"
                else:
                    scope = "any"
                compiled.append(_Keyword(label, term, pattern, scope))
        return tuple(compiled)

    def tag(self, title: str, description: str = "") -> TagResult:
        title_text = (title or "").casefold()
        combined = (title_text + "\n" + (description or "").casefold()).strip()
        hits: dict[str, list[str]] = {}
        for keyword in (*self._commodity, *self._theme):
            if not keyword.pattern.search(combined):
                continue
            if _suppressed(keyword, title_text, combined):
                continue
            bucket = hits.setdefault(keyword.label, [])
            if keyword.term not in bucket:
                bucket.append(keyword.term)

        commodities = tuple(label for label in self._commodity_labels if label in hits)
        themes = tuple(label for label in THEME_ORDER if label in hits)
        matches: list[tuple[str, str]] = []
        for label in (*self.commodity_order, *THEME_ORDER):
            for term in hits.get(label, ()):
                matches.append((label, term))
        return TagResult(commodities=commodities, themes=themes, matches=tuple(matches))


def _suppressed(keyword: _Keyword, title_text: str, combined: str) -> bool:
    key = _term_key(keyword.term)
    for phrase in EXCLUSIONS.get(key, ()):
        if phrase in combined:
            return True
    if key in ("refinery", "refineries"):
        if any(cue in combined for cue in _METAL_CONTEXT) and not any(
            cue in combined for cue in _OIL_CONTEXT
        ):
            return True
    if keyword.scope == "china_title" and key not in title_text:
        return True
    if keyword.scope == "geo_conflict":
        if not any(cue in combined for cue in _CONFLICT_CUES):
            return True
    if keyword.scope == "opec_context":
        if not any(cue in combined for cue in _OIL_CONTEXT):
            return True
    return False


_DEFAULT_TAGGER = Tagger()


def tag(title: str, description: str = "", *, instruments: Mapping[str, object] | None = None) -> TagResult:
    """Tag one headline.  Convenience wrapper around :class:`Tagger`."""

    if instruments is None:
        return _DEFAULT_TAGGER.tag(title, description)
    return Tagger(instruments).tag(title, description)


def tag_labels(
    title: str, description: str = "", *, instruments: Mapping[str, object] | None = None
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Plain tuple form: ``(commodities, themes)``."""

    result = tag(title, description, instruments=instruments)
    return result.commodities, result.themes


__all__ = [
    "COMMODITY_KEYWORDS",
    "COMMODITY_ORDER",
    "EXCLUSIONS",
    "THEME_KEYWORDS",
    "THEME_ORDER",
    "TagResult",
    "Tagger",
    "tag",
    "tag_labels",
]
