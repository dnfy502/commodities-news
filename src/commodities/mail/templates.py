"""Input contracts and plain-text formatting for the three email templates.

Design rules (from docs/SPEC.md, "Email format"):

* Plain text only.  No HTML, no Markdown tables, no wrapped columns.
* Phone-readable: content lines stay at or below :data:`MAX_WIDTH` characters
  where practical.  The fixed compliance footer is one deliberate exception: it
  is a single sentence that most clients reflow, and keeping it unbroken makes
  it auditable.
* Numbers in the MOVE block and in the subject are computed from the
  :class:`~commodities.models.Trigger` and the move table.  Model-authored
  bullet text never contributes a heading, a number or a timestamp.
* Every source line shows IST with the short UTC clock in parentheses
  (``21:22 IST (15:52 UTC)``), never a full ISO timestamp.
* Header-only sources are labelled ``headline only``.

The input dataclasses live here rather than in :mod:`commodities.models`
because they describe one renderer's contract, not shared pipeline state.
"""

from __future__ import annotations

import math
import re
import textwrap
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Iterable, Literal, Sequence

from ..models import Trigger
from ..pollers.fred import FRED_NOTICE
from ..timeutil import ensure_utc, format_ist, to_ist

MAX_WIDTH = 78
"""Target maximum line width for phone-readable plain text."""

FLAT_THRESHOLD = 0.05
"""Moves smaller than this (in percent) are rendered as ``flat``."""

FOOTER = (
    "Automated summary of public sources; not advice. "
    "Free sources are minutes to hours behind the market."
)
"""Fixed compliance footer.  Never model output, never configurable."""

TIMES_NOTE = "Times are IST; UTC in brackets."
"""One-line legend shown beside the fixed footer in both email bodies."""

ALERT_SECTION_MOVE = "MOVE"
ALERT_SECTION_DRIVER = "LIKELY DRIVER"
ALERT_SECTION_BACKGROUND = "BACKGROUND DATA"
ALERT_SECTION_UNKNOWN = "NOT KNOWN"
ALERT_SECTION_HEADLINES = "HEADLINES SEEN"

NO_DRIVER_LINE = "No supported driver was found in the window."
VERIFIED_WITHHELD_LINE = (
    "Verified analysis withheld: bullets contained model-authored numbers."
)
NO_BACKGROUND_LINE = "No new supply or positioning data."
NO_UNKNOWN_LINE = "Nothing further identified from the available sources."
NO_HEADLINES_LINE = "No headlines in the window."


class TemplateError(ValueError):
    """A template input violates its contract."""


# ---------------------------------------------------------------------------
# Small validation / sanitising helpers
# ---------------------------------------------------------------------------

# Line breaks and bidi controls cannot appear inside a header or a rendered
# line: they are the only characters that can forge structure in plain text.
_TRANSLATE = {
    ord(ch): " "
    for ch in "\t\r\n\v\f\x85\u2028\u2029\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
}
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")
_ADDRESS_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
_SHORT_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,15}$")
_CITE_TAIL_RE = re.compile(
    r"(?:\s*\[[HDEM]\d+(?:\s*[,;]\s*[HDEM]\d+)*\])+\s*$", re.IGNORECASE
)
_CITE_MARKER_RE = re.compile(
    r"\[[HDEM]\d+(?:\s*[,;]\s*[HDEM]\d+)*\]", re.IGNORECASE
)
_NUMBER_RE = re.compile(r"\d")
_NUMERIC_SYMBOL_RE = re.compile(r"[%$€£₹¥₩₽₺₴₦₱฿\uff05\uff04\uffe5\uffe1]")
_SUPERSCRIPT_RE = re.compile(r"[\u00b2\u00b3\u00b9\u2070-\u2079]")
_VULGAR_FRACTION_RE = re.compile(r"[\u00bc-\u00be\u2150-\u215f\u2189]")
#: Unicode Roman numerals (U+2160..U+2188) are always numeric; they have no
#: benign use in a qualitative driver bullet (``Ⅸ``, ``ⅷ``).
_UNICODE_ROMAN_RE = re.compile(r"[\u2160-\u2188]")
#: Circled digits: ①..⑳, ⓪ and the negative circled ❶..❿ / ➀..➓ shapes.
_CIRCLED_DIGIT_RE = re.compile(r"[\u2460-\u2473\u24ea\u2776-\u2793]")
#: CJK numerals (and common financial forms) are only a problem in a numeric
#: context, so a Chinese word containing one is not rejected by itself.
_CJK_NUMERALS = frozenset("〇零一二三四五六七八九十百千万亿两壹贰叁肆伍陆柒捌玖拾佰仟萬億兩")

#: Number words are only a problem in a numeric context ("nine percent",
#: "one and a half percent"); "one of the drivers" and "a quarter of the
#: market" stay qualitative.  The unit must follow within a few words.
_NUMBER_WORD_RE = re.compile(
    r"\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|"
    r"thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|"
    r"billion|trillion|half|quarter|third)\b",
    re.IGNORECASE,
)
_NUMERIC_UNIT_RE = re.compile(
    r"\b(?:percent(?:age)?|pct|points?|bps?|"
    r"rupees?|dollars?|cents?|oz|ounces?|tonnes?|tons?|barrels?|"
    r"yen|won|rubles?|roubles?|liras?|hryvnias?|naira|pesos?|baht)\b",
    re.IGNORECASE,
)
_PER_CENT_RE = re.compile(r"\bper\s+cent\b", re.IGNORECASE)
_CLOCK_PHRASE_RE = re.compile(
    r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"noon|midnight)\s+in\s+the\s+(?:morning|afternoon|evening|night)\b"
    r"|\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
    r"\s+o'?clock\b"
    r"|\b(?:half|quarter)\s+past\s+(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b",
    re.IGNORECASE,
)
_AT_CLOCK_RE = re.compile(
    r"\bat\s+(?:about\s+|around\s+|roughly\s+|exactly\s+)?"
    r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|noon|midnight)\b"
    r"(?=\s*(?:[.,;:!?)]|$|in\s+the\s+(?:morning|afternoon|evening|night)\b|"
    r"o'?clock\b|a\.?m\.?|p\.?m\.?|IST\b|UTC\b|ET\b|EST\b|EDT\b))",
    re.IGNORECASE,
)
_ROMAN_RE = re.compile(r"\b[IVXLCDM]{1,8}\b", re.IGNORECASE)
_WORD_RE = re.compile(r"[A-Za-z]+")
_TIME_CONTEXT_RE = re.compile(
    r"\b(?:o'?clock|a\.?m\.?|p\.?m\.?|hours?|hrs?|minutes?|mins?|seconds?|secs?|"
    r"noon|midnight|ist|utc|et|est|edt|cet|gmt)\b",
    re.IGNORECASE,
)
_CLOCK_PREP_RE = re.compile(
    r"\b(?:at|by|around|about|roughly|before|after|until|till)\b", re.IGNORECASE
)
_ROMAN_CONTEXT_EXTRA_RE = re.compile(r"\b(?:prices?|times?|clock)\b", re.IGNORECASE)

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def clean_text(value: str, *, field: str, required: bool = True) -> str:
    """Collapse a user/model string to exactly one safe line.

    Newlines, tabs and Unicode line separators become spaces, so a malicious
    bullet cannot forge a new section or header.  Control characters are
    removed.  ``required=False`` permits an empty result.
    """

    if not isinstance(value, str):
        raise TemplateError(f"{field} must be a string")
    text = value.translate(_TRANSLATE)
    text = _CONTROL_RE.sub(" ", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if required and not text:
        raise TemplateError(f"{field} must not be empty")
    return text


def strip_citation_markers(
    value: str, *, field: str = "text", required: bool = True
) -> str:
    """Return one clean line with any inline ``[H1, E1]`` markers removed.

    The markers are verifier scaffolding, never prose.  Sources are rendered
    from the structured :class:`SourceRef` objects instead.  This helper is
    shared by the plain-text and HTML renderers so a stray marker cannot leak
    into a claim sentence.
    """

    text = clean_text(value, field=field, required=required)
    if not text:
        return ""
    text = _CITE_MARKER_RE.sub(" ", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    if required and not text:
        raise TemplateError(f"{field} is empty after removing citation markers")
    return text


def _number_word_in_numeric_context(normalized: str) -> bool:
    """True when a spelled-out number is followed by a numeric unit/clock word."""

    for match in _NUMBER_WORD_RE.finditer(normalized):
        following = _WORD_RE.findall(normalized[match.end() :])[:4]
        for word in following:
            if word.casefold() in {"percent", "pct"} or _NUMERIC_UNIT_RE.fullmatch(word):
                return True
    return False


def _strip_token(token: str) -> str:
    return token.strip(".,;:!?()[]\"'")


def _numeric_context_word(word: str) -> bool:
    core = _strip_token(word)
    if not core:
        return False
    return bool(
        _NUMERIC_UNIT_RE.fullmatch(core)
        or _NUMERIC_SYMBOL_RE.search(core)
        or _TIME_CONTEXT_RE.fullmatch(core)
        or _ROMAN_CONTEXT_EXTRA_RE.fullmatch(core)
    )


def _roman_in_numeric_context(normalized: str) -> bool:
    """True when a standalone Roman numeral is adjacent to a numeric unit.

    The check is deliberately narrow: ``I`` is an English pronoun, so only an
    immediately adjacent unit (``IX percent``, ``ix percent``), a clock-time
    word, or a clock preposition (``at ix``) counts, not a distant one.
    """

    tokens = normalized.split()
    for index, token in enumerate(tokens):
        stripped = _strip_token(token)
        if not stripped or not _ROMAN_RE.fullmatch(stripped):
            continue
        neighbours = tokens[max(0, index - 1) : index] + tokens[index + 1 : index + 2]
        for word in neighbours:
            if _numeric_context_word(word):
                return True
        if index > 0 and _CLOCK_PREP_RE.fullmatch(_strip_token(tokens[index - 1])):
            return True
    return False


def _cjk_in_numeric_context(normalized: str) -> bool:
    """True when a CJK numeral sits next to a numeric unit, symbol or clock.

    ``九 percent`` is numeric; a CJK numeral inside an ordinary word is left
    alone because this guard only concerns model-authored quantities.
    """

    tokens = normalized.split()
    for index, token in enumerate(tokens):
        stripped = _strip_token(token)
        if not any(char in _CJK_NUMERALS for char in stripped):
            continue
        neighbours = tokens[max(0, index - 1) : index] + tokens[index + 1 : index + 2]
        for word in neighbours:
            if _numeric_context_word(word):
                return True
        if index > 0 and _CLOCK_PREP_RE.fullmatch(_strip_token(tokens[index - 1])):
            return True
    return False


def _other_unicode_number(claim: str) -> bool:
    """Any remaining Unicode decimal/number/superscript/fraction character.

    ASCII digits are handled by ``_NUMBER_RE`` first.  CJK numerals have their
    own context check above; every other ``Nd``/``Nl``/``No`` character (for
    example fullwidth or Arabic-Indic digits, subscripts and number forms) is
    unambiguously a number in a qualitative bullet.
    """

    for char in claim:
        if char.isascii() or char in _CJK_NUMERALS:
            continue
        if char.isnumeric() or char.isdigit():
            return True
        if unicodedata.category(char) in {"Nd", "Nl", "No"}:
            return True
    return False


def qualitative_bullet_problem(text: str) -> str:
    """Return why a verifier bullet is not qualitative, or ``""`` if it is.

    Numbers, percentages, prices and clock times belong to the code-computed
    MOVE block.  A model-authored bullet carrying one could contradict it, so
    the renderer refuses the whole bullet.  Citation ids are stripped before
    this check (``[H1]`` contains a digit by design).  The guard covers digits,
    spelled-out numbers in a numeric context, ASCII and Unicode Roman
    numerals, circled digits, CJK numerals in a numeric context, superscripts,
    vulgar fractions and the common currency symbols, not just ASCII digits.
    """

    claim = strip_citation_markers(text, field="bullet", required=False)
    if _NUMBER_RE.search(claim):
        return "contains a digit or timestamp"
    if _SUPERSCRIPT_RE.search(claim):
        return "contains a superscript number"
    if _VULGAR_FRACTION_RE.search(claim):
        return "contains a fraction character"
    if _UNICODE_ROMAN_RE.search(claim):
        return "contains a Unicode Roman numeral"
    if _CIRCLED_DIGIT_RE.search(claim):
        return "contains a circled digit"
    if _NUMERIC_SYMBOL_RE.search(claim):
        return "contains a percentage or currency symbol"
    normalized = _PER_CENT_RE.sub("percent", claim)
    if _CLOCK_PHRASE_RE.search(normalized) or _AT_CLOCK_RE.search(normalized):
        return "contains a clock time"
    if _number_word_in_numeric_context(normalized):
        return "contains a number word in a numeric context"
    if _roman_in_numeric_context(normalized):
        return "contains a Roman numeral next to a numeric unit"
    if _cjk_in_numeric_context(normalized):
        return "contains a CJK numeral in a numeric context"
    if _other_unicode_number(claim):
        return "contains a non-ASCII numeric character"
    return ""


def _finite_number(value: float | int, *, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TemplateError(f"{field} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise TemplateError(f"{field} must be finite")
    return number


def _utc(value: datetime, *, field: str) -> datetime:
    try:
        return ensure_utc(value, field=field)
    except (TypeError, ValueError) as exc:
        raise TemplateError(str(exc)) from exc


def _tuple_of(value: Iterable, *, field: str) -> tuple:
    if isinstance(value, (str, bytes)):
        raise TemplateError(f"{field} must be a sequence, not a string")
    try:
        return tuple(value)
    except TypeError as exc:
        raise TemplateError(f"{field} must be a sequence") from exc


def _clean_sequence(value: Iterable[str], *, field: str) -> tuple[str, ...]:
    items = _tuple_of(value, field=field)
    cleaned: list[str] = []
    for index, item in enumerate(items):
        cleaned.append(clean_text(item, field=f"{field}[{index}]"))
    return tuple(cleaned)


def _addresses(value: Iterable[str], *, field: str) -> tuple[str, ...]:
    addresses = _tuple_of(value, field=field)
    if not addresses:
        raise TemplateError(f"{field} must contain at least one address")
    cleaned: list[str] = []
    for index, address in enumerate(addresses):
        text = clean_text(address, field=f"{field}[{index}]")
        if not _ADDRESS_RE.match(text):
            raise TemplateError(f"{field}[{index}] is not a valid email address: {text!r}")
        cleaned.append(text)
    return tuple(cleaned)


def _sender(value: str, *, field: str = "sender") -> str:
    text = clean_text(value, field=field)
    if not _ADDRESS_RE.match(text):
        raise TemplateError(f"{field} is not a valid email address: {text!r}")
    return text


def _optional_int(value: object, *, field: str, minimum: int = 0) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TemplateError(f"{field} must be an integer or null")
    if value < minimum:
        raise TemplateError(f"{field} must be >= {minimum}")
    return value


# ---------------------------------------------------------------------------
# Display formatting (shared with tests and with the subject builders)
# ---------------------------------------------------------------------------


def format_pct(value: float, *, flat_threshold: float = FLAT_THRESHOLD) -> str:
    """Render a percentage with one decimal; near-zero becomes ``flat``."""

    number = _finite_number(value, field="move_pct")
    if abs(number) < flat_threshold:
        return "flat"
    return f"{number:+.1f}%"


def format_window(minutes: int) -> str:
    """Short window label: ``30 min``, ``2h15m``."""

    if isinstance(minutes, bool) or not isinstance(minutes, int):
        raise TemplateError("window must be an integer number of minutes")
    if minutes < 1:
        raise TemplateError("window must be at least one minute")
    if minutes < 60:
        return f"{minutes} min"
    hours, remainder = divmod(minutes, 60)
    if remainder == 0:
        return f"{hours}h"
    return f"{hours}h{remainder:02d}m"


def trigger_window_minutes(trigger: Trigger) -> int:
    """Whole-minute window length of a trigger, at least one minute."""

    seconds = (trigger.window_end_utc - trigger.window_start_utc).total_seconds()
    return max(1, int(round(seconds / 60.0)))


def format_compact_time(value: datetime, *, move_date: date | None = None) -> str:
    """Short IST clock with the UTC clock in parentheses.

    ``21:22 IST (15:52 UTC)``.  The UTC date is prefixed (``17 Nov 15:52
    UTC``) only when the instant falls on a different UTC calendar day from
    ``move_date``; without a reference date the date is always shown so a
    clock time can never be misread.  Full ISO timestamps are for storage, not
    for readers.
    """

    utc = ensure_utc(value)
    local = to_ist(value)
    clock = utc.strftime("%H:%M")
    if move_date is None or utc.date() != move_date:
        clock = f"{utc.day} {_MONTHS[utc.month - 1]} {clock}"
    return f"{local.strftime('%H:%M')} IST ({clock} UTC)"


def format_dated_time(value: datetime) -> str:
    """Dated IST/UTC form for background and as-of metadata.

    ``16 Nov, 18:30 IST (13:00 UTC)``.  The UTC date is added when it differs
    from the IST date, so a late-evening IST timestamp is unambiguous.
    """

    utc = ensure_utc(value)
    local = to_ist(value)
    clock = utc.strftime("%H:%M")
    if utc.date() != local.date():
        clock = f"{utc.day} {_MONTHS[utc.month - 1]} {clock}"
    return (
        f"{local.day} {_MONTHS[local.month - 1]}, {local.strftime('%H:%M')} IST "
        f"({clock} UTC)"
    )


def _shorten(value: str, *, limit: int) -> str:
    """Truncate on a word boundary; never returns a trailing space."""

    text = value.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    cut = cut.rstrip(" ,;:-")
    return (cut or text[:limit].rstrip()) + "..."


_QUOTE_CHARS = "\"'`\u2018\u2019\u201c\u201d"
_DRIVER_LABEL_LIMIT = 40
_SUBJECT_LIMIT = 78
_SOURCE_PREFIX_RE = re.compile(
    r"^(?:according\s+to\s+[^,;:]{1,80}\s*[,:]\s*)"
    r"|^(?:[A-Za-z0-9][\w.&'\u2019\- ]{0,60}?\s+"
    r"(?:reported|reports|said|says|wrote|writes|noted|notes|stated|states|"
    r"announced|announces)\b\s*[,:]?\s*)",
    re.IGNORECASE,
)
_LEADING_FILLER_RE = re.compile(
    r"^(?:(?:reportedly|apparently|meanwhile|also|additionally|further|"
    r"today|now|just|and|but|so|the|a|an)\b[\s,:;]*)+",
    re.IGNORECASE,
)
_CAUSAL_RE = re.compile(
    r"\s+(?:as|after|amid|following|because\s+of|due\s+to)\s+", re.IGNORECASE
)
# Subject labels cut at the first clause boundary so a model's comma splice
# cannot fold a second clause into the 78-character header.
_CLAUSE_SPLIT_RE = re.compile(r"\s*[,;:]\s*")
# A commaless subordinate clause is dropped from its marker onward.  ``as``,
# ``after`` and ``amid`` are normally already handled by ``_CAUSAL_RE``; they
# stay here for the cases where that helper declines to treat the lead as a
# move (e.g. "dollar index strengthened as gold rose").
_TRAILING_CLAUSE_RE = re.compile(
    r"\s+(?:matching|while|as|after|which|that|because|amid)\b.*$",
    re.IGNORECASE,
)
# A label is a noun/verb phrase, not a sentence.  Cut at the first coordinator
# so "Fed held rates steady and signaled fewer cuts" becomes "Fed held rates
# steady", never a subject that ends on "and".
_COORDINATOR_SPLIT_RE = re.compile(r"\s+(?:and|but|whereas)\s+", re.IGNORECASE)
_MOVE_VERB_RE = re.compile(
    r"\b(?:rises?|rose|falls?|fell|slips?|slipped|gains?|gained|loses?|lost|"
    r"climbs?|climbed|drops?|dropped|jumps?|jumped|slides?|slid|rallies|rallied|"
    r"retreats?|retreated|steadies|steadied|trades?|traded|holds?|held|edges?|"
    r"edged|surges?|surged|sinks?|sank|rebounds?|rebounded)\b",
    re.IGNORECASE,
)
_DIGIT_RE = re.compile(r"\d")
_TRAILING_UNIT_RE = re.compile(
    r"(?:\s+(?:min|mins|minute|minutes|hour|hours|hr|hrs|pct|percent|%))+$",
    re.IGNORECASE,
)
_TRAILING_JOIN_RE = re.compile(
    r"(?:\s+(?:in|on|at|to|for|of|by|from|with|and|or|the|a|an))+$", re.IGNORECASE
)
_TRAILING_PUNCT = " .,;:!?\u2014-"


def _strip_quotes(value: str) -> str:
    return value.strip().strip(_QUOTE_CHARS).strip()


def _reason_clause(text: str) -> str:
    """Take the reason after ``as``/``after`` when the lead is a pure move."""

    match = _CAUSAL_RE.search(text)
    if match is None:
        return ""
    lead = text[: match.start()].strip()
    suffix = text[match.end() :].strip()
    if not lead or not suffix or len(lead.split()) > 8:
        return ""
    # Only treat the clause as a reason when the lead is about a move.  This
    # keeps a plain claim such as "Gold reaction described after the window"
    # from turning into the meaningless label "the window".
    if _MOVE_VERB_RE.search(lead) is None:
        return ""
    return suffix


def _word_cap(value: str, *, limit: int = _DRIVER_LABEL_LIMIT, max_words: int = 6) -> str:
    """Keep at most six words and never more than ``limit`` characters."""

    words = value.split()
    kept: list[str] = []
    for word in words[:max_words]:
        candidate = " ".join((*kept, word))
        if len(candidate) <= limit:
            kept.append(word)
            continue
        if not kept:
            kept.append(word[:limit].rstrip(_TRAILING_PUNCT))
        break
    return " ".join(kept).strip(_TRAILING_PUNCT)


def short_driver_label(claim: str) -> str:
    """Derive a deterministic, subject-safe label from a driver claim.

    The claim is model output, so this only ever removes text: surrounding
    quotes, a source prefix (``X reported``), leading filler and trailing
    punctuation.  It never adds a fact, a number or a title case that was not
    already there.  Returns ``""`` when nothing safe remains.
    """

    text = clean_text(claim, field="driver_label", required=False)
    text = _strip_quotes(text)
    for _ in range(2):
        stripped = _SOURCE_PREFIX_RE.sub("", text, count=1)
        stripped = _LEADING_FILLER_RE.sub("", _strip_quotes(stripped)).strip()
        if stripped.casefold().startswith("driver:"):
            stripped = stripped[len("driver:") :].strip()
        text = stripped.strip()
    text = text.rstrip(_TRAILING_PUNCT).strip()

    reason = _reason_clause(text)
    if reason:
        text = _LEADING_FILLER_RE.sub("", _strip_quotes(reason)).strip()

    # Keep only the first clause and drop a trailing subordinate clause.  This
    # is what turns the live claim "dollar index strengthened, matching the
    # direction of the move" into "dollar index strengthened" instead of a
    # six-word header ending in "matching the".
    text = _CLAUSE_SPLIT_RE.split(text, maxsplit=1)[0]
    text = _TRAILING_CLAUSE_RE.split(text, maxsplit=1)[0]
    text = _COORDINATOR_SPLIT_RE.split(text, maxsplit=1)[0]
    text = re.sub(r"\bFederal Reserve\b", "Fed", text, flags=re.IGNORECASE)
    text = text.strip()

    # The MOVE numbers and the subject's own move text are built in code.  A
    # model-authored number in the label could contradict them, so drop every
    # token that carries a digit.
    text = " ".join(word for word in text.split() if _DIGIT_RE.search(word) is None)

    text = _TRAILING_UNIT_RE.sub("", text)
    text = _TRAILING_JOIN_RE.sub("", text)
    text = text.strip(_TRAILING_PUNCT).strip()
    # A header never carries quotation marks; apostrophes inside a word are
    # left alone so "Fed's" stays readable.
    text = text.replace('"', "").replace("\u201c", "").replace("\u201d", "").strip()
    if not text:
        return ""
    return _word_cap(text)


def _fit_label(label: str, budget: int) -> str:
    """Hard-truncate a label so the finished subject stays within 78 chars."""

    if budget <= 0:
        return ""
    if len(label) <= budget:
        return label
    if budget <= 3:
        return label[:budget]
    cut = label[: budget - 3]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    cut = cut.strip(_TRAILING_PUNCT)
    return (cut or label[: budget - 3].rstrip()) + "..."


def sanitise_driver_label(value: str, *, limit: int = 48) -> str:
    """Backwards-compatible wrapper around :func:`short_driver_label`."""

    text = short_driver_label(value)
    if not text:
        return "unclear"
    return _fit_label(text, limit)


def build_alert_subject(
    instrument: str,
    move_pct: float,
    window_minutes: int,
    driver_label: str = "",
    *,
    no_clear_driver: bool | None = None,
    driver_withheld: bool = False,
) -> str:
    """``[Commodities] Gold -1.4% in 30 min | driver: Fed statement``.

    The no-clear variant has no top driver, so the subject says ``unclear``.
    Falling back to the instrument name there would falsely imply that Gold
    (or the metal itself) was the identified driver.

    ``driver_withheld`` is the third state: a verified analysis exists, but
    every bullet carried model-authored numbers and was withheld.  Saying
    ``unclear`` or ``no driver`` would misreport a verified result.

    ``no_clear_driver=None`` is the low-level caller's auto mode: an empty
    label means no driver was identified, so it says ``unclear``.  The normal
    render path passes an explicit ``False`` and may use the instrument name as
    a safe label when a driver exists but its short label is empty.
    """

    name = _shorten(clean_text(instrument, field="instrument"), limit=24)
    move = format_pct(move_pct)
    window = format_window(window_minutes)
    if driver_withheld:
        label = "withheld"
    elif no_clear_driver is True:
        label = "unclear"
    elif no_clear_driver is False:
        label = short_driver_label(driver_label) or name
    else:
        label = short_driver_label(driver_label) or "unclear"
    prefix = f"[Commodities] {name} {move} in {window} | driver: "
    label = _fit_label(label, _SUBJECT_LIMIT - len(prefix))
    # The whole string is built here; the label is already single-line.  This
    # final guard is cheap insurance against future edits.
    return clean_text(prefix + label, field="subject")


def build_brief_subject(kind: str, now_utc: datetime) -> str:
    """``[Brief] Morning 17 Nov`` with the date taken from IST, not the host."""

    kind_text = clean_text(kind, field="brief kind").casefold()
    if kind_text not in ("morning", "evening"):
        raise TemplateError("brief kind must be morning or evening")
    local = to_ist(_utc(now_utc, field="now_utc"))
    return f"[Brief] {kind_text.title()} {local.day} {_MONTHS[local.month - 1]}"


# ---------------------------------------------------------------------------
# Source references and bullets
# ---------------------------------------------------------------------------


SourceKind = Literal["item", "event", "data"]


@dataclass(frozen=True, slots=True)
class SourceRef:
    """One citation rendered at the end of a driver bullet.

    ``item`` sources need both the publish time and the first-seen time, so
    readers can judge lateness.  ``event`` and ``data`` sources carry an
    as-of/release instant in ``time_utc``.
    """

    id: str
    label: str
    published_utc: datetime | None = None
    seen_utc: datetime | None = None
    time_utc: datetime | None = None
    headline_only: bool = False
    kind: SourceKind = "item"

    def __post_init__(self) -> None:
        ident = clean_text(self.id, field="SourceRef.id")
        if not _SHORT_ID_RE.match(ident):
            raise TemplateError(f"SourceRef.id {ident!r} is not a short citation id (e.g. H1, D3, E2)")
        object.__setattr__(self, "id", ident)
        object.__setattr__(self, "label", clean_text(self.label, field="SourceRef.label"))
        if self.kind not in ("item", "event", "data"):
            raise TemplateError("SourceRef.kind must be item, event or data")
        if not isinstance(self.headline_only, bool):
            raise TemplateError("SourceRef.headline_only must be a boolean")

        published = self.published_utc
        seen = self.seen_utc
        moment = self.time_utc
        if published is not None:
            published = _utc(published, field="SourceRef.published_utc")
            object.__setattr__(self, "published_utc", published)
        if seen is not None:
            seen = _utc(seen, field="SourceRef.seen_utc")
            object.__setattr__(self, "seen_utc", seen)
        if moment is not None:
            moment = _utc(moment, field="SourceRef.time_utc")
            object.__setattr__(self, "time_utc", moment)

        if self.kind == "item":
            if published is None or seen is None:
                raise TemplateError("a headline source needs published_utc and seen_utc")
        else:
            if moment is None:
                raise TemplateError(f"a {self.kind} source needs time_utc")


def format_source_ref(ref: SourceRef, *, move_date: date | None = None) -> str:
    """Render ``[H1: Source, 21:22 IST (15:52 UTC), seen 21:31 IST (...)]``."""

    if ref.kind == "event":
        stamp = format_compact_time(ref.time_utc, move_date=move_date)  # type: ignore[arg-type]
        return f"[{ref.id}: {ref.label}, {stamp}]"
    if ref.kind == "data":
        stamp = format_dated_time(ref.time_utc)  # type: ignore[arg-type]
        return f"[{ref.id}: {ref.label}, as of {stamp}]"

    parts = [f"{ref.id}: {ref.label}"]
    parts.append(format_compact_time(ref.published_utc, move_date=move_date))  # type: ignore[arg-type]
    parts.append(
        f"seen {format_compact_time(ref.seen_utc, move_date=move_date)}"  # type: ignore[arg-type]
    )
    if ref.headline_only:
        parts.append("headline only")
    return "[" + ", ".join(parts) + "]"


def format_source_ref_line(ref: SourceRef, *, move_date: date | None = None) -> str:
    """Render one source line without the outer brackets.

    Kept for callers that want the older comma form; the templates use the
    more compact :func:`format_source_ref_compact` in the Sources block.
    """

    if ref.kind == "event":
        stamp = format_compact_time(ref.time_utc, move_date=move_date)  # type: ignore[arg-type]
        return f"{ref.id}: {ref.label}, {stamp}"
    if ref.kind == "data":
        stamp = format_dated_time(ref.time_utc)  # type: ignore[arg-type]
        return f"{ref.id}: {ref.label}, as of {stamp}"

    parts = [f"{ref.id}: {ref.label}"]
    parts.append(format_compact_time(ref.published_utc, move_date=move_date))  # type: ignore[arg-type]
    parts.append(
        f"seen {format_compact_time(ref.seen_utc, move_date=move_date)}"  # type: ignore[arg-type]
    )
    if ref.headline_only:
        parts.append("headline only")
    return ", ".join(parts)


def format_source_ref_compact(ref: SourceRef, *, move_date: date | None = None) -> str:
    """One compact source line for the collapsed Sources block.

    ``H1 Reuters · 21:22 IST (15:52 UTC) · seen 21:31 IST (16:01 UTC)``.  The
    same line is used by the HTML and plain-text renderers so a reader who
    sees only one part sees identical source metadata.
    """

    if ref.kind == "event":
        stamp = format_compact_time(ref.time_utc, move_date=move_date)  # type: ignore[arg-type]
        return f"{ref.id} {ref.label} · {stamp}"
    if ref.kind == "data":
        stamp = format_dated_time(ref.time_utc)  # type: ignore[arg-type]
        return f"{ref.id} {ref.label} · as of {stamp}"

    parts = [
        f"{ref.id} {ref.label}",
        format_compact_time(ref.published_utc, move_date=move_date),  # type: ignore[arg-type]
        f"seen {format_compact_time(ref.seen_utc, move_date=move_date)}",  # type: ignore[arg-type]
    ]
    if ref.headline_only:
        parts.append("headline only")
    return " · ".join(parts)


def unique_citations(bullets: Iterable[DriverBullet]) -> tuple[SourceRef, ...]:
    """Every cited source once, in first-cited order.

    A claim can share a source with another claim; repeating the same line in
    the Sources block would be noise, so the citation id is the dedupe key.
    """

    seen: set[str] = set()
    refs: list[SourceRef] = []
    for bullet in bullets:
        for ref in bullet.citations:
            if ref.id in seen:
                continue
            seen.add(ref.id)
            refs.append(ref)
    return tuple(refs)


@dataclass(frozen=True, slots=True)
class DriverBullet:
    """Verified bullet text plus the citations the renderer appends.

    The text is model output; the source suffix is always rebuilt in code.
    Any ``[H1, E1]`` marker left by the verifier is stripped from the claim so
    the reader sees one complete source line, not two.
    """

    text: str
    citations: tuple[SourceRef, ...]
    timing: Literal["before", "after", "unclear"] | None = None

    def __post_init__(self) -> None:
        claim = strip_citation_markers(self.text, field="DriverBullet.text")
        problem = qualitative_bullet_problem(claim)
        if problem:
            raise TemplateError(
                f"DriverBullet.text must be qualitative; it {problem}. "
                "Move numbers and timestamps are computed in code, never model text."
            )
        object.__setattr__(self, "text", claim)
        refs = _tuple_of(self.citations, field="DriverBullet.citations")
        if not refs:
            raise TemplateError("DriverBullet.citations must contain at least one source")
        for ref in refs:
            if not isinstance(ref, SourceRef):
                raise TemplateError("DriverBullet.citations must contain SourceRef values")
        object.__setattr__(self, "citations", refs)
        timing = self.timing
        if timing is not None and timing not in ("before", "after", "unclear"):
            raise TemplateError("DriverBullet.timing must be before, after, unclear or None")
        object.__setattr__(self, "timing", timing)

    @property
    def claim(self) -> str:
        """Alias used by callers that mirror the analyst schema."""

        return self.text

    def render(self) -> str:
        return f"{self.text} " + " ".join(format_source_ref(ref) for ref in self.citations)


# ---------------------------------------------------------------------------
# Move, data and event rows
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MoveRow:
    """One instrument's move for the alert line or the brief table."""

    instrument: str
    display_name: str
    move_pct: float
    window_minutes: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "instrument", clean_text(self.instrument, field="MoveRow.instrument"))
        object.__setattr__(self, "display_name", clean_text(self.display_name, field="MoveRow.display_name"))
        object.__setattr__(self, "move_pct", _finite_number(self.move_pct, field="MoveRow.move_pct"))
        window = _optional_int(self.window_minutes, field="MoveRow.window_minutes", minimum=1)
        object.__setattr__(self, "window_minutes", window)


def _format_value(value: float | str, *, field: str = "value") -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise TemplateError(f"{field} must be a number or a string")
    if isinstance(value, str):
        return clean_text(value, field=field)
    number = _finite_number(value, field=field)
    if number.is_integer():
        return f"{int(number):,}"
    return format(number, ".10g")


def _format_change(value: float | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        text = clean_text(value, field="change")
        if not text or text.startswith(("+", "-")):
            return text
        return f"+{text}"
    number = _finite_number(value, field="change")
    if number.is_integer():
        return f"{int(number):+d}"
    return f"{number:+g}"


@dataclass(frozen=True, slots=True)
class DataPoint:
    """One structured series line for BACKGROUND DATA or the brief."""

    series: str
    value: float | str
    as_of_utc: datetime
    unit: str = ""
    source: str = ""
    change: float | str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "series", clean_text(self.series, field="DataPoint.series"))
        if isinstance(self.value, bool) or not isinstance(self.value, (int, float, str)):
            raise TemplateError("DataPoint.value must be a number or a string")
        if isinstance(self.value, (int, float)):
            object.__setattr__(self, "value", _finite_number(self.value, field="DataPoint.value"))
        elif isinstance(self.value, str):
            object.__setattr__(self, "value", clean_text(self.value, field="DataPoint.value"))
        object.__setattr__(self, "as_of_utc", _utc(self.as_of_utc, field="DataPoint.as_of_utc"))
        object.__setattr__(self, "unit", clean_text(self.unit, field="DataPoint.unit", required=False))
        object.__setattr__(self, "source", clean_text(self.source, field="DataPoint.source", required=False))
        if self.change is not None and (
            isinstance(self.change, bool) or not isinstance(self.change, (int, float, str))
        ):
            raise TemplateError("DataPoint.change must be a number, a string or null")
        if isinstance(self.change, str):
            object.__setattr__(self, "change", clean_text(self.change, field="DataPoint.change", required=False))

    def render(self) -> str:
        value = _format_value(self.value, field="DataPoint.value")
        if self.unit:
            value = f"{value} {self.unit}"
        line = f"{self.series}: {value}"
        change = _format_change(self.change)
        if change:
            line += f", change {change}"
        line += f", as of {format_dated_time(self.as_of_utc)}"
        if self.source:
            line += f", {self.source}"
        return line + "."


@dataclass(frozen=True, slots=True)
class EventRow:
    """One scheduled event for the brief's next-24-hours section."""

    name: str
    time_utc: datetime
    id: str = ""
    note: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", clean_text(self.name, field="EventRow.name"))
        object.__setattr__(self, "time_utc", _utc(self.time_utc, field="EventRow.time_utc"))
        ident = clean_text(self.id, field="EventRow.id", required=False)
        if ident and not _SHORT_ID_RE.match(ident):
            raise TemplateError(f"EventRow.id {ident!r} is not a short citation id")
        object.__setattr__(self, "id", ident)
        object.__setattr__(self, "note", clean_text(self.note, field="EventRow.note", required=False))

    def render(self) -> str:
        line = f"{self.name}: {format_dated_time(self.time_utc)}"
        if self.note:
            line += f" ({self.note})"
        return line


# ---------------------------------------------------------------------------
# Template inputs
# ---------------------------------------------------------------------------


def _validate_recipients(value: Iterable[str]) -> tuple[str, ...]:
    return _addresses(value, field="recipients")


@dataclass(frozen=True, slots=True)
class AlertInput:
    """Everything needed to render one move alert.

    ``trigger`` owns the move number, window and end time.  ``moves`` is the
    other-instrument table (a row for the trigger instrument is ignored).
    ``bullets`` is the only model-authored field.
    """

    trigger: Trigger
    recipients: tuple[str, ...]
    sender: str
    moves: tuple[MoveRow, ...] = ()
    bullets: tuple[DriverBullet, ...] = ()
    background: tuple[DataPoint, ...] = ()
    unknowns: tuple[str, ...] = ()
    headlines: tuple[str, ...] = ()
    no_clear_driver: bool = False
    driver_withheld: bool = False
    driver_label: str = ""
    analysis_id: int | None = None
    currency_note: str = ""
    fred_notice: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.trigger, Trigger):
            raise TemplateError("AlertInput.trigger must be a Trigger")
        if not isinstance(self.trigger.instrument, str) or not self.trigger.instrument.strip():
            raise TemplateError("AlertInput.trigger.instrument must be a non-empty string")
        object.__setattr__(self, "recipients", _validate_recipients(self.recipients))
        object.__setattr__(self, "sender", _sender(self.sender))
        moves = _tuple_of(self.moves, field="AlertInput.moves")
        for row in moves:
            if not isinstance(row, MoveRow):
                raise TemplateError("AlertInput.moves must contain MoveRow values")
        object.__setattr__(self, "moves", moves)

        bullets = _tuple_of(self.bullets, field="AlertInput.bullets")
        for bullet in bullets:
            if not isinstance(bullet, DriverBullet):
                raise TemplateError("AlertInput.bullets must contain DriverBullet values")
        if not isinstance(self.no_clear_driver, bool):
            raise TemplateError("AlertInput.no_clear_driver must be a boolean")
        if not isinstance(self.driver_withheld, bool):
            raise TemplateError("AlertInput.driver_withheld must be a boolean")
        if self.driver_withheld and self.no_clear_driver:
            raise TemplateError("an alert cannot be both no-clear and driver-withheld")
        if self.driver_withheld and bullets:
            raise TemplateError("a driver-withheld alert cannot carry verified driver bullets")
        if self.no_clear_driver and bullets:
            raise TemplateError("a no-clear-driver alert cannot carry verified driver bullets")
        if not self.no_clear_driver and not self.driver_withheld and not bullets:
            raise TemplateError(
                "an alert needs at least one verified bullet, driver_withheld=True "
                "or no_clear_driver=True"
            )
        object.__setattr__(self, "bullets", bullets)

        background = _tuple_of(self.background, field="AlertInput.background")
        for point in background:
            if not isinstance(point, DataPoint):
                raise TemplateError("AlertInput.background must contain DataPoint values")
        object.__setattr__(self, "background", background)
        object.__setattr__(self, "unknowns", _clean_sequence(self.unknowns, field="AlertInput.unknowns"))
        object.__setattr__(self, "headlines", _clean_sequence(self.headlines, field="AlertInput.headlines"))
        driver_label = clean_text(self.driver_label, field="AlertInput.driver_label", required=False)
        object.__setattr__(self, "driver_label", driver_label)
        object.__setattr__(self, "analysis_id", _optional_int(self.analysis_id, field="AlertInput.analysis_id"))
        if self.analysis_id is not None and self.analysis_id < 1:
            raise TemplateError("AlertInput.analysis_id must be positive when set")
        object.__setattr__(
            self,
            "currency_note",
            clean_text(self.currency_note, field="AlertInput.currency_note", required=False),
        )
        if not isinstance(self.fred_notice, bool):
            raise TemplateError("AlertInput.fred_notice must be a boolean")

    def trigger_move_row(self) -> MoveRow | None:
        for row in self.moves:
            if row.instrument.casefold() == self.trigger.instrument.casefold():
                return row
        return None

    def trigger_display_name(self) -> str:
        row = self.trigger_move_row()
        if row is not None:
            return row.display_name
        return self.trigger.instrument.replace("_", " ").title()


@dataclass(frozen=True, slots=True)
class BriefInput:
    """Everything needed to render a morning or evening brief."""

    kind: Literal["morning", "evening"]
    now_utc: datetime
    moves: tuple[MoveRow, ...]
    recipients: tuple[str, ...]
    sender: str
    drivers: tuple[DriverBullet, ...] = ()
    events: tuple[EventRow, ...] = ()
    data: tuple[DataPoint, ...] = ()
    summary: str = ""
    drivers_withheld: int = 0
    currency_note: str = ""
    fred_notice: bool = False
    period_start_utc: datetime | None = None

    def __post_init__(self) -> None:
        kind = clean_text(self.kind, field="BriefInput.kind").casefold()
        if kind not in ("morning", "evening"):
            raise TemplateError("BriefInput.kind must be morning or evening")
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "now_utc", _utc(self.now_utc, field="BriefInput.now_utc"))
        if self.period_start_utc is not None:
            start = _utc(self.period_start_utc, field="BriefInput.period_start_utc")
            if start > self.now_utc:
                raise TemplateError("BriefInput.period_start_utc must not be after now_utc")
            object.__setattr__(self, "period_start_utc", start)
        object.__setattr__(self, "recipients", _validate_recipients(self.recipients))
        object.__setattr__(self, "sender", _sender(self.sender))

        moves = _tuple_of(self.moves, field="BriefInput.moves")
        if len(moves) != 4:
            raise TemplateError(f"a brief needs exactly four move rows (one per instrument), got {len(moves)}")
        for row in moves:
            if not isinstance(row, MoveRow):
                raise TemplateError("BriefInput.moves must contain MoveRow values")
        instruments = [row.instrument.casefold() for row in moves]
        if len(set(instruments)) != len(instruments):
            raise TemplateError("BriefInput.moves must have one row per instrument (duplicate found)")
        object.__setattr__(self, "moves", moves)

        drivers = _tuple_of(self.drivers, field="BriefInput.drivers")
        for bullet in drivers:
            if not isinstance(bullet, DriverBullet):
                raise TemplateError("BriefInput.drivers must contain DriverBullet values")
        object.__setattr__(self, "drivers", drivers)

        events = _tuple_of(self.events, field="BriefInput.events")
        for event in events:
            if not isinstance(event, EventRow):
                raise TemplateError("BriefInput.events must contain EventRow values")
        object.__setattr__(self, "events", events)

        data = _tuple_of(self.data, field="BriefInput.data")
        for point in data:
            if not isinstance(point, DataPoint):
                raise TemplateError("BriefInput.data must contain DataPoint values")
        object.__setattr__(self, "data", data)
        object.__setattr__(self, "summary", clean_text(self.summary, field="BriefInput.summary", required=False))
        if isinstance(self.drivers_withheld, bool) or not isinstance(self.drivers_withheld, int):
            raise TemplateError("BriefInput.drivers_withheld must be an integer")
        if self.drivers_withheld < 0:
            raise TemplateError("BriefInput.drivers_withheld must be >= 0")
        object.__setattr__(
            self,
            "currency_note",
            clean_text(self.currency_note, field="BriefInput.currency_note", required=False),
        )
        if not isinstance(self.fred_notice, bool):
            raise TemplateError("BriefInput.fred_notice must be a boolean")


@dataclass(frozen=True, slots=True)
class HealthInput:
    """Operational health problems; never model output."""

    now_utc: datetime
    recipients: tuple[str, ...]
    sender: str
    stale_feeds: tuple[str, ...] = ()
    prices_stopped: tuple[str, ...] = ()
    send_failures: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "now_utc", _utc(self.now_utc, field="HealthInput.now_utc"))
        object.__setattr__(self, "recipients", _validate_recipients(self.recipients))
        object.__setattr__(self, "sender", _sender(self.sender))
        object.__setattr__(self, "stale_feeds", _clean_sequence(self.stale_feeds, field="HealthInput.stale_feeds"))
        object.__setattr__(
            self, "prices_stopped", _clean_sequence(self.prices_stopped, field="HealthInput.prices_stopped")
        )
        object.__setattr__(
            self, "send_failures", _clean_sequence(self.send_failures, field="HealthInput.send_failures")
        )
        object.__setattr__(self, "notes", _clean_sequence(self.notes, field="HealthInput.notes"))


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------


def _wrap_bullet(text: str) -> list[str]:
    return textwrap.wrap(
        text,
        width=MAX_WIDTH,
        initial_indent="- ",
        subsequent_indent="  ",
        break_long_words=False,
        break_on_hyphens=False,
    ) or ["-"]


def _wrap_plain(text: str, *, indent: str = "  ") -> list[str]:
    return textwrap.wrap(
        text,
        width=MAX_WIDTH,
        initial_indent=indent,
        subsequent_indent=indent,
        break_long_words=False,
        break_on_hyphens=False,
    ) or [indent.rstrip()]


def _driver_block(
    bullets: Sequence[DriverBullet],
    *,
    limit: int | None = None,
) -> list[str]:
    """Numbered claim lines only; sources live in one block at the bottom."""

    lines: list[str] = []
    selected = list(bullets[:limit] if limit is not None else bullets)
    for index, bullet in enumerate(selected, start=1):
        claim = strip_citation_markers(bullet.text, field="driver bullet")
        lines.extend(
            textwrap.wrap(
                f"{index}. {claim}",
                width=MAX_WIDTH,
                subsequent_indent="   ",
                break_long_words=False,
                break_on_hyphens=False,
            )
        )
    return lines


def _sources_section(
    bullets: Sequence[DriverBullet],
    *,
    move_date: date | None = None,
) -> list[str]:
    """One ``SOURCES`` section with a single compact line per cited source."""

    refs = unique_citations(bullets)
    if not refs:
        return []
    lines = ["SOURCES"]
    for ref in refs:
        lines.extend(
            textwrap.wrap(
                format_source_ref_compact(ref, move_date=move_date),
                width=MAX_WIDTH,
                subsequent_indent="  ",
                break_long_words=False,
                break_on_hyphens=False,
            )
        )
    return lines


def _bullet_block(items: Iterable[str]) -> list[str]:
    lines: list[str] = []
    for item in items:
        lines.extend(_wrap_bullet(item))
    return lines


def _section(title: str, items: Iterable[str]) -> list[str]:
    return [title, *_bullet_block(items)]


def _assemble(sections: Sequence[Sequence[str]]) -> str:
    lines: list[str] = []
    for index, section in enumerate(sections):
        if index:
            lines.append("")
        lines.extend(section)
    lines.append("")
    lines.append(TIMES_NOTE)
    lines.append(FOOTER)
    return "\n".join(lines) + "\n"


def _alert_move_lines(data: AlertInput) -> list[str]:
    trigger = data.trigger
    minutes = trigger_window_minutes(trigger)
    end = format_ist(trigger.window_end_utc, with_date=False)
    first = (
        f"{data.trigger_display_name()} {format_pct(trigger.return_pct)} "
        f"({format_window(minutes)} to {end})."
    )
    others = [
        f"{row.display_name} {format_pct(row.move_pct)}"
        for row in data.moves
        if row.instrument.casefold() != trigger.instrument.casefold()
    ]
    lines = _wrap_bullet(first)
    if others:
        lines.extend(_wrap_plain(", ".join(others) + "."))
    return lines


def _brief_move_section(data: BriefInput) -> list[str]:
    width = max(10, len("Instrument"), *(len(row.display_name) for row in data.moves))
    pct_width = max(5, len("Move"), *(len(format_pct(row.move_pct)) for row in data.moves))
    window_width = max(
        6,
        len("Window"),
        *(len(format_window(row.window_minutes)) for row in data.moves if row.window_minutes is not None),
    )
    lines = [
        "MOVES SINCE LAST BRIEF",
        f"  {'Instrument':<{width}}  {'Move':>{pct_width}}  {'Window':>{window_width}}",
    ]
    for row in data.moves:
        window = format_window(row.window_minutes) if row.window_minutes is not None else "-"
        lines.append(
            f"  {row.display_name:<{width}}  {format_pct(row.move_pct):>{pct_width}}  {window:>{window_width}}"
        )
    return lines


def _brief_events(data: BriefInput) -> list[EventRow]:
    horizon = data.now_utc + timedelta(hours=24)
    return sorted(
        (
            event
            for event in data.events
            if data.now_utc <= event.time_utc <= horizon
            or "below threshold" in event.note.casefold()
        ),
        key=lambda event: (event.time_utc, event.name),
    )


def brief_events(data: BriefInput) -> tuple[EventRow, ...]:
    """Public wrapper for the next-24-hours filter used by both renderers."""

    return tuple(_brief_events(data))


def format_data_value(value: float | str, *, field: str = "value") -> str:
    """Public display formatter for a :class:`DataPoint` value."""

    return _format_value(value, field=field)


def format_data_change(value: float | str | None) -> str:
    """Public display formatter for a :class:`DataPoint` change."""

    return _format_change(value)


def _brief_quiet(data: BriefInput) -> bool:
    return not data.drivers and not _brief_events(data) and not data.data


def _fred_notice_section(flag: bool) -> list[list[str]]:
    """The FRED notice is fixed text; only its presence is data-driven.

    It is kept on one unbroken line (like the compliance footer) so the exact
    required string is present and auditable, not reflowed into a paraphrase.
    """

    return [["NOTICE", FRED_NOTICE]] if flag else []


def render_alert_body(data: AlertInput) -> str:
    move_section = [ALERT_SECTION_MOVE, *_alert_move_lines(data)]

    if data.driver_withheld:
        # A verified pass whose bullets could not be published.  This is not
        # "no driver": say exactly what happened, with no LIKELY DRIVER heading.
        driver_lines = [VERIFIED_WITHHELD_LINE]
        if data.currency_note:
            driver_lines.append(data.currency_note)
        driver_section = _bullet_block(driver_lines)
        headline_items = data.headlines or [NO_HEADLINES_LINE]
        headline_section = _section(ALERT_SECTION_HEADLINES, headline_items)
        return _assemble(
            [move_section, driver_section, headline_section]
            + _fred_notice_section(data.fred_notice)
        )

    if data.no_clear_driver:
        # The variant is deliberately flat: the move, one honest line, then
        # headline titles.  No "LIKELY DRIVER" heading promises a driver.
        driver_lines = [NO_DRIVER_LINE]
        if data.currency_note:
            driver_lines.append(data.currency_note)
        driver_section = _bullet_block(driver_lines)
        headline_items = data.headlines or [NO_HEADLINES_LINE]
        headline_section = _section(ALERT_SECTION_HEADLINES, headline_items)
        return _assemble(
            [move_section, driver_section, headline_section]
            + _fred_notice_section(data.fred_notice)
        )

    driver_section = [
        ALERT_SECTION_DRIVER,
        *_driver_block(data.bullets, limit=3),
    ]
    background_items = [point.render() for point in data.background]
    if data.currency_note:
        background_items.insert(0, data.currency_note)
    background_section = _section(
        ALERT_SECTION_BACKGROUND,
        background_items or [NO_BACKGROUND_LINE],
    )
    unknown_section = _section(ALERT_SECTION_UNKNOWN, list(data.unknowns) or [NO_UNKNOWN_LINE])
    sources_section = _sources_section(
        data.bullets[:3],
        move_date=data.trigger.window_end_utc.date(),
    )
    sections = [move_section, driver_section, background_section, unknown_section]
    if sources_section:
        sections.append(sources_section)
    return _assemble(sections + _fred_notice_section(data.fred_notice))


def render_brief_body(data: BriefInput) -> str:
    sections: list[list[str]] = [
        [
            f"{data.kind.upper()} BRIEF",
            *_bullet_block([f"As of {format_dated_time(data.now_utc)}"]),
        ],
        _brief_move_section(data),
    ]

    quiet = _brief_quiet(data)
    if data.summary:
        sections.append(_section("SUMMARY", [data.summary]))
    elif quiet:
        sections.append(_section("SUMMARY", ["Nothing unusual since the last brief."]))

    driver_lines = _driver_block(data.drivers) or [
        VERIFIED_WITHHELD_LINE
        if data.drivers_withheld
        else "No verified driver since the last brief."
    ]
    sections.append(["DRIVERS SINCE LAST BRIEF", *driver_lines])
    sections.append(
        _section(
            "EVENTS NEXT 24 HOURS",
            [event.render() for event in _brief_events(data)] or ["Nothing scheduled in the next 24 hours."],
        )
    )
    sections.append(
        _section(
            "SUPPLY AND POSITIONING",
            [point.render() for point in data.data] or ["No new supply or positioning data."],
        )
    )
    if data.currency_note:
        sections.append(_section("CURRENCY", [data.currency_note]))
    sources_section = _sources_section(data.drivers, move_date=data.now_utc.date())
    if sources_section:
        sections.append(sources_section)
    sections.extend(_fred_notice_section(data.fred_notice))
    return _assemble(sections)


def render_health_body(data: HealthInput) -> str:
    sections: list[list[str]] = [
        [
            "HEALTH CHECK",
            *_bullet_block([f"Checked {format_dated_time(data.now_utc)}"]),
        ]
    ]
    if data.stale_feeds:
        sections.append(_section("STALE FEEDS", data.stale_feeds))
    if data.prices_stopped:
        sections.append(_section("PRICES STOPPED", data.prices_stopped))
    if data.send_failures:
        sections.append(_section("SEND FAILURES", data.send_failures))
    if data.notes:
        sections.append(_section("NOTES", data.notes))
    if len(sections) == 1:
        sections.append(_section("STATUS", ["No problems detected."]))
    return _assemble(sections)


# ---------------------------------------------------------------------------
# Public body renderers (the EmailMessage wrappers live in render.py)
# ---------------------------------------------------------------------------


__all__ = [
    "ALERT_SECTION_BACKGROUND",
    "ALERT_SECTION_DRIVER",
    "ALERT_SECTION_HEADLINES",
    "ALERT_SECTION_MOVE",
    "ALERT_SECTION_UNKNOWN",
    "AlertInput",
    "BriefInput",
    "DataPoint",
    "DriverBullet",
    "EventRow",
    "FLAT_THRESHOLD",
    "FOOTER",
    "FRED_NOTICE",
    "HealthInput",
    "MAX_WIDTH",
    "MoveRow",
    "NO_BACKGROUND_LINE",
    "NO_DRIVER_LINE",
    "TIMES_NOTE",
    "VERIFIED_WITHHELD_LINE",
    "NO_HEADLINES_LINE",
    "NO_UNKNOWN_LINE",
    "SourceRef",
    "TemplateError",
    "build_alert_subject",
    "build_brief_subject",
    "brief_events",
    "clean_text",
    "format_compact_time",
    "format_data_change",
    "format_data_value",
    "format_dated_time",
    "format_pct",
    "format_source_ref",
    "format_source_ref_compact",
    "format_source_ref_line",
    "format_window",
    "qualitative_bullet_problem",
    "render_alert_body",
    "render_brief_body",
    "render_health_body",
    "sanitise_driver_label",
    "short_driver_label",
    "strip_citation_markers",
    "trigger_window_minutes",
    "unique_citations",
]
