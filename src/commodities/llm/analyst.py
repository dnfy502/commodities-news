"""Strict analyst-response parsing with cheap semantic guardrails.

A parse failure, an unknown citation, a driver with no citation or an obvious
price prediction is a *failed attempt*: the orchestrator feeds the reason to
the analyst's single content retry and then falls back if it happens again.
"""

from __future__ import annotations

import re

from ..models import AnalystDraft, ContextPack, ContractError


_DIRECTION = (
    r"(?:rise|fall|drop|climb|decline|rebound|surge|gain|jump|soar|tumble|slide|"
    r"advance|retreat|rally|weaken|strengthen)"
)

_SUBJECT = (
    r"(?:gold|silver|copper|crude|oil|bullion|prices?|futures?|commodit(?:y|ies)|"
    r"the\s+metal|the\s+market)"
)

# Deliberately conservative: "may be a consequence", "the Fed will signal a
# rise in rates" and "is scheduled to meet" must pass.  A hit needs a
# commodity/price subject near a modal and a direction, or an explicit target.
_PREDICTION_PATTERNS = (
    re.compile(
        rf"\b{_SUBJECT}\b[^.]{{0,80}}?\b(?:will|would|could|should|may|might|going\s+to)\b"
        rf"[^.]{{0,30}}?\b{_DIRECTION}\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b{_SUBJECT}\b[^.]{{0,80}}?\b(?:expected|forecast|projected|predicted)\s+to\s+{_DIRECTION}\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:price\s+target|target\s+price)\b", re.IGNORECASE),
)

#: Framing that turns dated background into a false "this just happened" claim.
#: A mere "weighed on prices today" is allowed: the fact is still dated
#: background.  The rejected shape is an old fact presented as a fresh event
#: ("the Fed announced today", "breaking", "just decided").
_FRESH_FRAMING_PATTERNS = (
    re.compile(r"\bbreaking\b", re.IGNORECASE),
    re.compile(
        r"\bjust\b[^.]{0,50}?\b(?:announc\w*|decid\w*|decision|hike\w*|cut\w*|rais\w*|"
        r"lower\w*|impos\w*|struck|strikes?\b|broke\b|report\w*|said\b)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:today|this\s+morning|this\s+afternoon|this\s+evening|overnight)\b"
        r"[^.]{0,80}?\b(?:announc\w*|decid\w*|decision|hike\w*|cut\w*|rais\w*|lower\w*|"
        r"impos\w*|struck|strikes?\b|broke\b|broke\s+out|report\w*|said\b|warn\w*|"
        r"agreed|unveil\w*|halt\w*|resum\w*|held\b|kept\b)\b",
        re.IGNORECASE,
    ),
)


def fresh_framing_hit(text: str) -> str | None:
    """Return the phrase that frames a memory fact as breaking news, if any."""

    for pattern in _FRESH_FRAMING_PATTERNS:
        match = pattern.search(text or "")
        if match:
            return match.group(0)
    return None


def context_ids(context_pack: ContextPack) -> set[str]:
    """Every id that may legally be cited by an analyst draft.

    ``M#`` refs are legal, but they are dated background rather than fresh
    evidence.  The verifier and the cheap guard below enforce that distinction.
    """

    ids: set[str] = set()
    ids.update(item.id for item in context_pack.items)
    ids.update(point.id for point in context_pack.data)
    ids.update(event.id for event in context_pack.events)
    ids.update(memory.ref for memory in context_pack.background)
    return ids


def _first_prediction(text: str) -> str | None:
    for pattern in _PREDICTION_PATTERNS:
        match = pattern.search(text or "")
        if match:
            start = max(0, match.start() - 40)
            return (text[start : match.end() + 40]).strip()
    return None


def _check_predictions(draft: AnalystDraft) -> None:
    candidates: list[tuple[str, str]] = [("summary", draft.summary)]
    candidates.extend((f"driver {driver.rank}", driver.claim) for driver in draft.drivers)
    if draft.other_instruments:
        candidates.append(("other_instruments", draft.other_instruments))

    for field_name, text in candidates:
        excerpt = _first_prediction(text)
        if excerpt is not None:
            raise ContractError(
                f"analyst draft reads as a price prediction in {field_name} ({excerpt!r}); "
                "predictions are not allowed"
            )


def _check_memory_framing(draft: AnalystDraft, context_pack: ContextPack) -> None:
    """Reject an old M# fact presented as breaking/today news.

    Only a driver whose citations are *all* memory refs is checked: a mixed
    driver may legitimately lean on a fresh ``H``/``D``/``E`` item.
    """

    memory_refs = {memory.ref for memory in context_pack.background}
    if not memory_refs:
        return
    for driver in draft.drivers:
        cites = tuple(str(cite) for cite in driver.cites)
        if not cites or any(cite not in memory_refs for cite in cites):
            continue
        framing = fresh_framing_hit(driver.claim)
        if framing:
            raise ContractError(
                "analyst draft presents dated background as breaking news in "
                f"driver {driver.rank} ({framing!r}); M# facts are ongoing "
                "context, not today's catalyst"
            )


def parse_analyst(text: str, context_pack: ContextPack | None = None) -> AnalystDraft:
    """Parse one analyst response and enforce the cheap rules.

    ``context_pack`` is optional for a pure schema parse, but the orchestrator
    always passes it so citation ids can be checked.
    """

    try:
        draft = AnalystDraft.from_json(text)
    except ContractError as exc:
        raise ContractError(f"analyst response is not a valid AnalystDraft: {exc}") from exc

    if context_pack is not None:
        known = context_ids(context_pack)
        unknown: list[str] = []
        for driver in draft.drivers:
            unknown.extend(cite for cite in driver.cites if cite not in known)
        if unknown:
            unique = sorted(set(unknown))
            raise ContractError(
                "analyst draft cites id(s) not present in the context pack: "
                + ", ".join(unique)
            )
        _check_memory_framing(draft, context_pack)

    _check_predictions(draft)
    return draft


__all__ = ["context_ids", "fresh_framing_hit", "parse_analyst"]
