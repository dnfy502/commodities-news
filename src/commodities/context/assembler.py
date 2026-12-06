"""Build one bounded, citable context pack for a trigger.

Public API
----------
``build_context_pack(conn, trigger, *, config, now, logger=None)`` returns an
:class:`AssembledContext`.  ``trigger`` may be a
:class:`~commodities.models.Trigger`, a
:class:`~commodities.models.ContextTrigger`, or a mapping (see
``context._util.coerce_context_trigger``).

Token policy
------------
The pack is serialised with :meth:`ContextPack.to_json` and estimated at
``ceil(characters / 3.5)`` tokens.  That ratio is conservative for English
prose and deliberately tokenizer-free (no model dependency, no network).  The
trigger, prices, data and events are always included.  Headlines are dropped
from the lowest rank upward until the estimate is at or below
``limits.context_token_cap`` (default 24000).  Official Fed headlines are
protected until no non-Fed headline remains.  If structured content alone
exceeds the cap, the pack is returned over budget with a warning rather than
truncating evidence.
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Iterable

from ..models import (
    ContextDataPoint,
    ContextEvent,
    ContextItem,
    ContextMemory,
    ContextPack,
    ContextPrice,
)
from ..timeutil import parse_utc, resolve_now, to_utc_iso
from ._util import coerce_context_trigger, limit
from .data import select_data_points
from .events import select_events
from .prices import compute_other_moves
from .ranking import HeadlineCandidate, select_headlines

TOKENS_PER_CHARACTER = 3.5


def estimate_tokens(text: str) -> int:
    """Conservative tokenizer-free estimate: ``ceil(chars / 3.5)``."""

    if not text:
        return 0
    return int(math.ceil(len(text) / TOKENS_PER_CHARACTER))


def estimate_pack_tokens(pack: ContextPack) -> int:
    """Estimate tokens for the exact JSON representation of a pack."""

    return estimate_tokens(pack.to_json())


@dataclass(frozen=True, slots=True)
class TokenFit:
    """Outcome of applying the token cap to a pack."""

    pack: ContextPack
    tokens_estimated: int
    dropped_ids: tuple[str, ...]
    warnings: tuple[str, ...]


def fit_to_token_cap(
    pack: ContextPack,
    *,
    token_cap: int | None,
    protected_ids: Iterable[str] = (),
) -> TokenFit:
    """Drop headlines, lowest rank first, until the pack fits.

    ``protected_ids`` are ids of official Fed headlines that should be dropped
    only when no unprotected headline remains.  Structured data, events and the
    trigger are never touched.
    """

    if token_cap is None:
        tokens = estimate_pack_tokens(pack)
        return TokenFit(pack=pack, tokens_estimated=tokens, dropped_ids=(), warnings=())

    cap = int(token_cap)
    protected = set(protected_ids)
    entries: list[tuple[ContextItem, bool, str]] = [
        (item, item.id in protected, item.id) for item in pack.items
    ]
    current = pack
    tokens = estimate_pack_tokens(current)
    dropped: list[str] = []
    protected_dropped = 0

    while tokens > cap and entries:
        victim_index = next(
            (index for index in range(len(entries) - 1, -1, -1) if not entries[index][1]),
            len(entries) - 1,
        )
        _, was_protected, original_id = entries.pop(victim_index)
        dropped.append(original_id)
        if was_protected:
            protected_dropped += 1

        renumbered = tuple(
            replace(item, id=f"H{index + 1}") for index, (item, _, _) in enumerate(entries)
        )
        current = ContextPack(
            trigger=current.trigger,
            prices=current.prices,
            items=renumbered,
            data=current.data,
            events=current.events,
            background=current.background,
        )
        tokens = estimate_pack_tokens(current)

    warnings: list[str] = []
    if tokens > cap:
        warnings.append(
            f"context_token_cap={cap} cannot be met without truncating structured data; "
            f"kept trigger/prices/data/events and produced an estimated {tokens} tokens"
        )
    if protected_dropped:
        warnings.append(
            f"dropped {protected_dropped} official Fed headline(s) to meet "
            f"context_token_cap={cap} after all non-Fed headlines were removed"
        )
    return TokenFit(
        pack=current,
        tokens_estimated=tokens,
        dropped_ids=tuple(dropped),
        warnings=tuple(warnings),
    )


@dataclass(frozen=True, slots=True)
class AssembledContext:
    """A context pack plus the bookkeeping the cycle and analyst need."""

    pack: ContextPack
    tokens_estimated: int
    headlines_considered: int
    headlines_included: int
    items_dropped: int
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack": self.pack.to_dict(),
            "tokens_estimated": self.tokens_estimated,
            "headlines_considered": self.headlines_considered,
            "headlines_included": self.headlines_included,
            "items_dropped": self.items_dropped,
            "warnings": list(self.warnings),
        }


def _headline_item(candidate: HeadlineCandidate, item_id: str) -> ContextItem:
    text = candidate.description or ""
    if candidate.undated:
        marker = (
            "[undated: no publish time; using first-seen time "
            f"{to_utc_iso(candidate.first_seen_utc)}]"
        )
        text = f"{marker} {text}".strip()
    return ContextItem(
        id=item_id,
        source=candidate.feed_name,
        pub_utc=candidate.effective_utc,
        seen_utc=candidate.first_seen_utc,
        title=candidate.title,
        text=text,
        headline_only=candidate.headline_only,
    )


def _select_background(
    conn: sqlite3.Connection,
    *,
    instrument: str,
    now: datetime,
    max_facts: int,
    token_cap: int,
) -> tuple[ContextMemory, ...]:
    """Load dated facts for the instrument + MACRO, balanced by scope.

    ``max_facts <= 0`` means no count cap; ``token_cap <= 0`` means no token
    cap.  Selection is round-robin across ``(scope, horizon)`` buckets so a
    long run of structural instrument facts can never starve MACRO or
    episodic/transient facts.  Refs are stable and DB-backed: ``M<fact_id>``.
    """

    from ..memory.store import get_active_facts

    scopes = [instrument]
    if "MACRO" not in scopes:
        scopes.append("MACRO")
    try:
        facts = get_active_facts(conn, scopes=scopes, now_utc=now)
    except sqlite3.Error:
        return ()

    buckets: dict[tuple[str, str], list[ContextMemory]] = {}
    for fact in facts:
        try:
            memory = ContextMemory(
                ref=f"M{int(fact['id'])}",
                fact_id=int(fact["id"]),
                scope=str(fact["scope"]),
                horizon=str(fact["horizon"]),
                sentiment=str(fact["sentiment"]),
                summary=str(fact["summary"]),
                status=str(fact["status"]),
                first_seen_utc=parse_utc(str(fact["first_seen_utc"]), field="memory.first_seen_utc"),
                last_confirmed_utc=parse_utc(
                    str(fact["last_confirmed_utc"]), field="memory.last_confirmed_utc"
                ),
                expires_at_utc=(
                    parse_utc(str(fact["expires_at_utc"]), field="memory.expires_at_utc")
                    if fact.get("expires_at_utc")
                    else None
                ),
            )
        except (KeyError, TypeError, ValueError):
            continue
        buckets.setdefault((memory.scope, memory.horizon), []).append(memory)

    # Horizon-major, instrument-before-MACRO.  Round-robin over these buckets
    # reserves a slot for every populated bucket before any bucket gets a
    # second one, which keeps structural instrument facts from evicting MACRO
    # or episodic facts when a small cap is configured.
    bucket_order: list[tuple[str, str]] = []
    for horizon in ("structural", "episodic", "transient"):
        for scope in scopes:
            key = (scope, horizon)
            if key not in bucket_order:
                bucket_order.append(key)
    # Any leftover bucket (defensive; scopes are instrument + MACRO only).
    for key in buckets:
        if key not in bucket_order:
            bucket_order.append(key)

    unlimited_facts = max_facts <= 0
    unlimited_tokens = token_cap <= 0
    selected: list[ContextMemory] = []
    tokens_used = 0

    while True:
        progressed = False
        for key in bucket_order:
            queue = buckets.get(key) or []
            if not queue:
                continue
            if not unlimited_facts and len(selected) >= max_facts:
                return tuple(selected)
            candidate = queue[0]
            cost = estimate_tokens(
                json.dumps(candidate.to_dict(), ensure_ascii=False, sort_keys=True)
            ) + 1
            if not unlimited_tokens and tokens_used + cost > token_cap:
                # Drop this fact and keep scanning: a later, shorter fact in
                # another bucket may still fit inside the same budget.
                queue.pop(0)
                progressed = True
                continue
            selected.append(candidate)
            tokens_used += cost
            queue.pop(0)
            progressed = True
        if not progressed:
            break
    return tuple(selected)


def _log(logger: Any, level: str, message: str, *args: Any) -> None:
    if logger is None:
        return
    emit = getattr(logger, level, None)
    if callable(emit):
        emit(message, *args)


def build_context_pack(
    conn: sqlite3.Connection,
    trigger: Any,
    *,
    config: Any,
    now: str | datetime | None = None,
    logger: Any | None = None,
) -> AssembledContext:
    """Build the context pack for one trigger.  Read-only and deterministic.

    ``now`` pins event classification and data cut-off.  ``None`` means the
    real clock; callers replaying a past move should pass the trigger's
    analysis time explicitly.
    """

    instant = resolve_now(now, field="context now")
    context_trigger = coerce_context_trigger(trigger)

    headlines = select_headlines(
        conn,
        instrument=context_trigger.instrument,
        window_start_utc=context_trigger.window_start_utc,
        window_end_utc=context_trigger.window_end_utc,
        config=config,
    )
    data_points = select_data_points(
        conn,
        instrument=context_trigger.instrument,
        config=config,
        now=instant,
    )
    events = select_events(
        conn,
        instrument=context_trigger.instrument,
        window_start_utc=context_trigger.window_start_utc,
        window_end_utc=context_trigger.window_end_utc,
        config=config,
        now=instant,
    )
    moves = compute_other_moves(
        conn,
        instrument=context_trigger.instrument,
        window_start_utc=context_trigger.window_start_utc,
        window_end_utc=context_trigger.window_end_utc,
        config=config,
    )

    items = tuple(_headline_item(candidate, f"H{index + 1}") for index, candidate in enumerate(headlines.items))
    protected = {
        f"H{index + 1}" for index, candidate in enumerate(headlines.items) if candidate.is_fed
    }
    data = tuple(
        ContextDataPoint(
            id=f"D{index + 1}",
            series=point.series,
            value=point.value,
            as_of_utc=point.as_of_utc,
            unit=point.unit,
            change=point.change,
            source=point.source,
        )
        for index, point in enumerate(data_points)
    )
    event_items = tuple(
        ContextEvent(
            id=f"E{index + 1}",
            name=event.name,
            time_utc=event.scheduled_utc,
            kind=f"{event.kind}:{event.phase}",
        )
        for index, event in enumerate(events)
    )
    prices = tuple(
        ContextPrice(instrument=move.instrument, move_pct=move.move_pct) for move in moves
    )

    memory_config = getattr(config, "memory", None)
    background = _select_background(
        conn,
        instrument=context_trigger.instrument,
        now=instant,
        max_facts=int(getattr(memory_config, "max_pack_facts", 0)),
        token_cap=int(getattr(memory_config, "token_cap", 20000)),
    )

    initial = ContextPack(
        trigger=context_trigger,
        prices=prices,
        items=items,
        data=data,
        events=event_items,
        background=background,
    )
    token_cap = int(limit(config, "context_token_cap", 24000))
    fitted = fit_to_token_cap(initial, token_cap=token_cap, protected_ids=protected)

    warnings: list[str] = []
    if headlines.cap_exceeded_by_fed:
        warnings.append(
            f"max_headlines={headlines.max_headlines} exceeded: "
            f"{headlines.fed_count} official Fed item(s) are always included"
        )
    warnings.extend(fitted.warnings)

    considered = len(items)
    included = len(fitted.pack.items)
    assembled = AssembledContext(
        pack=fitted.pack,
        tokens_estimated=fitted.tokens_estimated,
        headlines_considered=considered,
        headlines_included=included,
        items_dropped=considered - included,
        warnings=tuple(warnings),
    )

    _log(
        logger,
        "info",
        "context pack instrument=%s window=%s..%s headlines=%d/%d data=%d events=%d prices=%d "
        "background=%d tokens=%d dropped=%d warnings=%d",
        context_trigger.instrument,
        to_utc_iso(context_trigger.window_start_utc),
        to_utc_iso(context_trigger.window_end_utc),
        included,
        considered,
        len(data),
        len(event_items),
        len(prices),
        len(fitted.pack.background),
        assembled.tokens_estimated,
        assembled.items_dropped,
        len(assembled.warnings),
    )
    return assembled


__all__ = [
    "AssembledContext",
    "TOKENS_PER_CHARACTER",
    "TokenFit",
    "build_context_pack",
    "estimate_pack_tokens",
    "estimate_tokens",
    "fit_to_token_cap",
]
