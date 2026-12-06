"""Strict verifier-response parsing.

The verifier is a JSON call like the analyst.  Two cheap checks are applied:
a ``pass`` must carry at least one bullet (otherwise there is nothing to put in
the email), and any id-shaped citation in a bullet must exist in the pack.
"""

from __future__ import annotations

import re

from ..models import ContextPack, ContractError, VerifierResult
from .analyst import context_ids, fresh_framing_hit


_CITATION_GROUP = re.compile(r"\[([^\]]{1,160})\]")
_CITE_TOKEN = re.compile(r"^[HDEM]\d+$")
_NO_DRIVER_RE = re.compile(r"\bno\s+(?:supported\s+|clear\s+|verified\s+)?driver\b", re.IGNORECASE)


def _bullet_cites(bullet: str) -> tuple[list[str], list[str]]:
    """Return ``(all citation tokens, memory tokens)`` for one bullet."""

    tokens: list[str] = []
    for group in _CITATION_GROUP.findall(bullet):
        for token in re.split(r"[,;\s]+", group):
            token = token.strip()
            if _CITE_TOKEN.match(token):
                tokens.append(token)
    memory = [token for token in tokens if token.startswith("M")]
    return tokens, memory


def _memory_framed_as_breaking(bullet: str) -> str | None:
    tokens, memory = _bullet_cites(bullet)
    if not memory:
        return None
    if any(token[0] in "HDE" for token in tokens):
        return None
    return fresh_framing_hit(_CITATION_GROUP.sub(" ", bullet))


def parse_verifier(
    text: str,
    context_pack: ContextPack | None = None,
) -> VerifierResult:
    """Parse one verifier response strictly."""

    try:
        result = VerifierResult.from_json(text)
    except ContractError as exc:
        raise ContractError(f"verifier response is not a valid VerifierResult: {exc}") from exc

    if result.verdict == "pass" and not result.bullets:
        raise ContractError("verifier passed the draft but returned no bullets")

    if context_pack is not None:
        known = context_ids(context_pack)
        unknown: list[str] = []
        for bullet in result.bullets:
            for group in _CITATION_GROUP.findall(bullet):
                for token in re.split(r"[,;\s]+", group):
                    token = token.strip()
                    if _CITE_TOKEN.match(token) and token not in known:
                        unknown.append(token)
        if unknown:
            unique = sorted(set(unknown))
            raise ContractError(
                "verifier bullets cite id(s) not present in the context pack: "
                + ", ".join(unique)
            )
        for bullet in result.bullets:
            tokens, _memory = _bullet_cites(bullet)
            if not tokens and not _NO_DRIVER_RE.search(_CITATION_GROUP.sub(" ", bullet)):
                raise ContractError(
                    "verifier bullet makes a claim without a citation id "
                    f"({bullet.strip()!r}); cite H#/D#/E# or M#"
                )
            framing = _memory_framed_as_breaking(bullet)
            if framing:
                raise ContractError(
                    "verifier bullet presents dated background as breaking news "
                    f"({framing!r}); M# facts are ongoing context, not today's catalyst"
                )

    return result


__all__ = ["parse_verifier"]
