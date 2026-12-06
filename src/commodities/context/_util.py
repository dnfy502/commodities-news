"""Small, dependency-free helpers shared by the context modules.

Keeping these here avoids a circular import between the assembler (which owns
trigger normalisation) and the individual selectors.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Iterable, Mapping

from ..models import ContextTrigger, Trigger
from ..timeutil import parse_utc

# Sentinel used by the structured-data relevance map.  A series tagged with it
# is relevant to every configured instrument (indirect macro context).
ALL_INSTRUMENTS = "*"


def limit(config: Any, name: str, default: Any) -> Any:
    """Read one ``config.limits`` value defensively.

    The real :class:`commodities.config.LimitsConfig` always has these fields;
    the fallback keeps small test doubles and older configs working without
    silently changing production defaults.
    """

    limits = getattr(config, "limits", None)
    if limits is None:
        return default
    value = getattr(limits, name, default)
    return default if value is None else value


def json_string_list(raw: Any) -> tuple[str, ...]:
    """Decode a JSON list column, tolerating legacy comma-separated values.

    Items and events store labels as ``json.dumps(list(...))``.  Fixtures from
    earlier phases sometimes used a plain comma-separated string, so both are
    accepted.  Values are lower-cased and de-duplicated in first-seen order.
    """

    if raw is None:
        return ()
    if isinstance(raw, (list, tuple, set, frozenset)):
        values: Iterable[Any] = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return ()
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = [part.strip() for part in text.split(",")]
        if isinstance(parsed, (list, tuple)):
            values = parsed
        else:
            values = (parsed,)
    else:
        values = (raw,)

    result: list[str] = []
    for value in values:
        if not isinstance(value, str):
            continue
        normalised = value.strip().casefold()
        if normalised and normalised not in result:
            result.append(normalised)
    return tuple(result)


def _first(data: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return None


def _window_pair(value: Any, *, field: str) -> tuple[Any, Any]:
    if isinstance(value, Mapping):
        start = _first(value, "start_utc", "start", "window_start_utc", "from_utc", "from")
        end = _first(value, "end_utc", "end", "window_end_utc", "to_utc", "to")
        if start is None or end is None:
            raise ValueError(f"{field} must contain a start and an end")
        return start, end
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return value[0], value[1]
    raise ValueError(f"{field} must be a two-item window or an object with start/end")


def coerce_context_trigger(trigger: Any) -> ContextTrigger:
    """Normalise a models.Trigger or a loose trigger mapping.

    Accepted mapping shapes (the first matching key wins)::

        {"instrument": "gold", "kind": "price", "return_pct": -1.4,
         "window_utc": ["2026-...Z", "2026-...Z"]}
        {"instrument": "gold", "move_pct": -1.4,
         "window": {"start": "...", "end": "..."}}
        {"instrument": "gold", "window_start_utc": "...", "window_end_utc": "..."}

    ``move_pct`` and ``return_pct`` are synonyms.  ``kind`` defaults to
    ``"price"``.  The returned :class:`ContextTrigger` is validated only for
    non-empty instrument and a forward window; trigger kind is carried for
    callers but does not change pack construction.
    """

    if isinstance(trigger, ContextTrigger):
        candidate = trigger
        instrument = candidate.instrument
        move_pct = candidate.move_pct
        start_raw = candidate.window_start_utc
        end_raw = candidate.window_end_utc
    elif isinstance(trigger, Trigger):
        instrument = trigger.instrument
        move_pct = trigger.return_pct
        start_raw = trigger.window_start_utc
        end_raw = trigger.window_end_utc
    elif isinstance(trigger, Mapping):
        instrument = _first(trigger, "instrument")
        move_pct = _first(trigger, "return_pct", "move_pct", "return")
        start_raw = _first(trigger, "window_start_utc", "start_utc", "start")
        end_raw = _first(trigger, "window_end_utc", "end_utc", "end")
        if start_raw is None or end_raw is None:
            window = _first(trigger, "window_utc", "window")
            if window is None:
                raise ValueError("trigger must contain a window")
            start_raw, end_raw = _window_pair(window, field="trigger.window")
        if instrument is None:
            raise ValueError("trigger must contain an instrument")
        if move_pct is None:
            raise ValueError("trigger must contain return_pct (or move_pct)")
    else:
        raise TypeError(
            "trigger must be a commodities.models.Trigger, a ContextTrigger or a mapping"
        )

    if not isinstance(instrument, str) or not instrument.strip():
        raise ValueError("trigger.instrument must be a non-empty string")
    try:
        move = float(move_pct)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"trigger move must be a number, got {move_pct!r}") from exc

    start = parse_utc(start_raw, field="trigger.window_start_utc")
    end = parse_utc(end_raw, field="trigger.window_end_utc")
    if end <= start:
        raise ValueError("trigger window end must be after start")

    return ContextTrigger(
        instrument=instrument.strip().casefold(),
        move_pct=move,
        window_start_utc=start,
        window_end_utc=end,
    )


def parse_optional_utc(value: Any, *, field: str) -> datetime | None:
    if value is None or value == "":
        return None
    return parse_utc(value, field=field)


__all__ = [
    "ALL_INSTRUMENTS",
    "coerce_context_trigger",
    "json_string_list",
    "limit",
    "parse_optional_utc",
]
