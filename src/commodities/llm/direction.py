"""Code-level direction consistency guard for verified analysis text.

The verifier is a language model and can pass a bullet that contradicts the
sign of the trigger move (the live replay did: ``gold fell`` for a ``+0.9%``
move).  This module is the deterministic backstop: it looks for a direction
word near the trigger instrument and compares that word with the sign of
``context_pack.trigger.move_pct``.

Only words within ``WINDOW_WORDS`` of an instrument mention are considered,
and a sentence that mentions both directions is judged by the direction word
nearest the instrument, as the live-test brief requires.  A text that mentions
the instrument without any direction word is not judged.

The checks are deliberately narrow: they can only reject a contradiction, never
invent a direction or rewrite a sentence.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Sequence

# The exact vocabulary from the live-test brief, plus the regular third-person
# and plural forms of the same verbs so a tense change cannot hide a
# contradiction.
UP_WORDS = frozenset(
    """
    rise rises rose rising gain gains gained higher climb climbs climbed
    surge surges surged jump jumps jumped advance advances advanced rally
    rallies rallied strengthen strengthens strengthened rebound rebounds
    rebounded up
    """.split()
)
DOWN_WORDS = frozenset(
    """
    fall falls fell falling drop drops dropped decline declines declined lower
    slip slips slipped slump slumps slumped tumble tumbles tumbled retreat
    retreats retreated weaken weakens weakened slide slides slid down
    """.split()
)

#: How many words on either side of an instrument mention still count as
#: "near" it.  Eight keeps ``gold fell as the dollar index strengthened``
#: judgeable while avoiding a direction word in the next sentence.
WINDOW_WORDS = 8

_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:['\u2019\-][A-Za-z0-9]+)*")
_WORD_SPLIT_RE = re.compile(r"[^A-Za-z0-9]+")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class DirectionConflict:
    """One text that states the opposite direction to the trigger move."""

    text: str
    move_pct: float
    direction: str
    instrument_word: str

    @property
    def message(self) -> str:
        """The verifier issue body, in the exact live-test wording."""

        return (
            f"Direction mismatch: {self.text} contradicts the trigger move of "
            f"{self.move_pct:+.1f}%."
        )


def instrument_terms(
    instrument: str,
    display_name: str = "",
    aliases: Sequence[str] | Iterable[str] = (),
) -> frozenset[str]:
    """Normalise the trigger instrument and its display/alias words.

    ``crude_oil`` contributes both ``crude`` and ``oil``; an alias such as
    ``xau`` is matched as a whole word.  Terms are lower-cased because the
    guard is case-insensitive.
    """

    terms: set[str] = set()
    values: list[str] = []
    if isinstance(instrument, str):
        values.append(instrument)
    if isinstance(display_name, str) and display_name:
        values.append(display_name)
    for alias in aliases or ():
        if isinstance(alias, str) and alias:
            values.append(alias)
    for value in values:
        for token in _WORD_SPLIT_RE.split(value.casefold()):
            if token:
                terms.add(token)
    return frozenset(terms)


def _words(text: str) -> list[str]:
    words: list[str] = []
    for raw in _TOKEN_RE.findall(text or ""):
        word = raw.casefold()
        if word.endswith("'s") or word.endswith("\u2019s"):
            word = word[:-2]
        words.append(word)
    return words


def _is_instrument(word: str, terms: frozenset[str]) -> bool:
    return word in terms


def direction_word(
    text: str,
    terms: frozenset[str],
    *,
    window: int = WINDOW_WORDS,
) -> tuple[str, str] | None:
    """Return ``(direction, instrument_word)`` for the nearest direction word.

    ``direction`` is ``"up"`` or ``"down"``.  ``None`` means the text does not
    mention the instrument or has no direction word close enough, so it must
    not be judged by this guard.
    """

    words = _words(text)
    if not words or not terms:
        return None
    best: tuple[int, int, str, str] | None = None
    for index, word in enumerate(words):
        if not _is_instrument(word, terms):
            continue
        start = max(0, index - window)
        end = min(len(words), index + window + 1)
        for other in range(start, end):
            candidate = words[other]
            if candidate in UP_WORDS:
                direction = "up"
            elif candidate in DOWN_WORDS:
                direction = "down"
            else:
                continue
            distance = abs(other - index)
            key = (distance, other, direction, word)
            if best is None or key[:2] < best[:2]:
                best = key
    if best is None:
        return None
    return best[2], best[3]


def direction_conflict(
    text: str,
    *,
    instrument: str,
    move_pct: float,
    display_name: str = "",
    aliases: Sequence[str] | Iterable[str] = (),
    window: int = WINDOW_WORDS,
) -> DirectionConflict | None:
    """Compare one bullet/claim with the trigger sign.

    Returns a :class:`DirectionConflict` only when the instrument is mentioned
    with a near direction word and that word opposes ``move_pct``.  A zero move
    is never judged.
    """

    if not isinstance(text, str) or not text.strip():
        return None
    try:
        move = float(move_pct)
    except (TypeError, ValueError):
        return None
    if move == 0.0:
        return None
    terms = instrument_terms(instrument, display_name, aliases)
    found = direction_word(text, terms, window=window)
    if found is None:
        return None
    direction, word = found
    if (move > 0 and direction == "down") or (move < 0 and direction == "up"):
        cleaned = _WHITESPACE_RE.sub(" ", text).strip()
        return DirectionConflict(
            text=cleaned,
            move_pct=move,
            direction=direction,
            instrument_word=word,
        )
    return None


__all__ = [
    "DOWN_WORDS",
    "DirectionConflict",
    "UP_WORDS",
    "WINDOW_WORDS",
    "direction_conflict",
    "direction_word",
    "instrument_terms",
]
