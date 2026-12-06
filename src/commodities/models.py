"""Shared data contracts for every phase of the commodities pipeline.

These dataclasses are the boundary between collectors, the context assembler,
the analyst/verifier and the mailer.  They are deliberately plain: no I/O and
no dependency on the config or database modules.

Timestamps inside these objects are timezone-aware UTC ``datetime`` values.
Serialisation to JSON and SQLite always uses the canonical ``...Z`` form from
:mod:`commodities.timeutil`.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

from .timeutil import ensure_utc, parse_utc, to_utc_iso

InstrumentName = str
TriggerKind = Literal["price", "event", "scheduled"]
FeedRole = Literal["wire", "official", "context"]
FeedVerdict = Literal["alive", "stale", "blocked", "dead", "unreachable", "unknown"]
EmailKind = Literal["alert", "brief", "health"]
EmailStatus = Literal["draft", "dry_run", "sent", "failed"]
VerifierVerdict = Literal["pass", "fail"]
DriverTiming = Literal["before", "after", "unclear"]
Confidence = Literal["high", "medium", "low"]


class ContractError(ValueError):
    """Raised when a model or LLM payload violates its contract."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ContractError(message)


def _as_mapping(value: Any, field_name: str) -> Mapping[str, Any]:
    _require(isinstance(value, Mapping), f"{field_name} must be an object")
    return value


def _as_sequence(value: Any, field_name: str) -> Sequence[Any]:
    _require(isinstance(value, (list, tuple)), f"{field_name} must be an array")
    return value


def _as_str(value: Any, field_name: str, *, allow_empty: bool = False) -> str:
    _require(isinstance(value, str), f"{field_name} must be a string")
    if not allow_empty:
        _require(bool(value.strip()), f"{field_name} must not be empty")
    return value


def _as_float(value: Any, field_name: str) -> float:
    _require(isinstance(value, (int, float)) and not isinstance(value, bool), f"{field_name} must be a number")
    return float(value)


def _as_int(value: Any, field_name: str) -> int:
    _require(isinstance(value, int) and not isinstance(value, bool), f"{field_name} must be an integer")
    return int(value)


def _as_bool(value: Any, field_name: str) -> bool:
    _require(isinstance(value, bool), f"{field_name} must be a boolean")
    return value


def _optional_utc(value: Any, field_name: str) -> datetime | None:
    if value is None:
        return None
    _require(isinstance(value, str), f"{field_name} must be an ISO 8601 string or null")
    try:
        return parse_utc(value, field=field_name)
    except ValueError as exc:
        raise ContractError(str(exc)) from exc


_JSON_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.IGNORECASE | re.DOTALL)


def parse_json_object(text: str, *, field_name: str = "LLM response") -> dict[str, Any]:
    """Strictly parse one JSON object, tolerating a surrounding Markdown fence.

    LLM output must be JSON only.  Fences are stripped for robustness; any
    other prose is a parse failure and must count as a failed attempt.
    """

    _require(isinstance(text, str) and bool(text.strip()), f"{field_name} is empty")
    raw = text.strip()
    fenced = _JSON_FENCE.match(raw)
    if fenced:
        raw = fenced.group(1).strip()
    _require(raw.startswith("{") and raw.endswith("}"), f"{field_name} must contain a single JSON object")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ContractError(f"{field_name} is not valid JSON: {exc.msg} at line {exc.lineno} column {exc.colno}") from exc
    _require(isinstance(value, dict), f"{field_name} must be a JSON object")
    return value


def hash_link(url: str) -> str:
    """Stable hash of a URL for cross-feed dedupe.

    Lower-cases scheme/host, drops fragments and a trailing slash on the path,
    keeps the query string (it often identifies the article).
    """

    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()
    path = parts.path.rstrip("/") or "/"
    normalised = urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, parts.query, ""))
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()


def normalise_title(title: str) -> str:
    """Lower-case, collapse whitespace and strip punctuation for title dedupe."""

    lowered = (title or "").casefold()
    lowered = re.sub(r"[^\w\s]", " ", lowered, flags=re.UNICODE)
    return re.sub(r"\s+", " ", lowered).strip()


@dataclass(frozen=True, slots=True)
class Bar:
    """One OHLCV bar. ``ts_utc`` is the bar's opening time."""

    instrument: InstrumentName
    ts_utc: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    source: str = "unknown"

    def __post_init__(self) -> None:
        object.__setattr__(self, "ts_utc", ensure_utc(self.ts_utc, field="Bar.ts_utc"))
        _require(bool(self.instrument), "Bar.instrument must not be empty")
        _require(self.high >= self.low, "Bar.high must be >= Bar.low")
        _require(max(self.open, self.close) <= self.high + 1e-9, "Bar.open/close must be <= Bar.high")
        _require(min(self.open, self.close) >= self.low - 1e-9, "Bar.open/close must be >= Bar.low")

    def to_tick(self) -> Tick:
        return Tick(instrument=self.instrument, ts_utc=self.ts_utc, price=self.close, source=self.source)

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument": self.instrument,
            "ts_utc": to_utc_iso(self.ts_utc),
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class Tick:
    """Latest observed price for an instrument."""

    instrument: InstrumentName
    ts_utc: datetime
    price: float
    source: str = "unknown"

    def __post_init__(self) -> None:
        object.__setattr__(self, "ts_utc", ensure_utc(self.ts_utc, field="Tick.ts_utc"))
        _require(bool(self.instrument), "Tick.instrument must not be empty")
        _require(self.price > 0, "Tick.price must be positive")

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument": self.instrument,
            "ts_utc": to_utc_iso(self.ts_utc),
            "price": self.price,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class FeedItem:
    """One collected headline, before it is written to SQLite."""

    feed_name: str
    guid: str
    link: str
    title: str
    description: str = ""
    pub_utc: datetime | None = None
    first_seen_utc: datetime | None = None
    commodities: tuple[str, ...] = ()
    themes: tuple[str, ...] = ()
    is_backlog: bool = False

    def __post_init__(self) -> None:
        _require(bool(self.feed_name), "FeedItem.feed_name must not be empty")
        _require(bool(self.title.strip()), "FeedItem.title must not be empty")
        if self.pub_utc is not None:
            object.__setattr__(self, "pub_utc", ensure_utc(self.pub_utc, field="FeedItem.pub_utc"))
        if self.first_seen_utc is not None:
            object.__setattr__(
                self, "first_seen_utc", ensure_utc(self.first_seen_utc, field="FeedItem.first_seen_utc")
            )

    @property
    def link_hash(self) -> str:
        return hash_link(self.link)

    @property
    def headline_only(self) -> bool:
        return not bool((self.description or "").strip())

    def to_dict(self) -> dict[str, Any]:
        return {
            "feed_name": self.feed_name,
            "guid": self.guid,
            "link": self.link,
            "title": self.title,
            "description": self.description,
            "pub_utc": to_utc_iso(self.pub_utc) if self.pub_utc else None,
            "first_seen_utc": to_utc_iso(self.first_seen_utc) if self.first_seen_utc else None,
            "commodities": list(self.commodities),
            "themes": list(self.themes),
            "is_backlog": self.is_backlog,
        }


@dataclass(frozen=True, slots=True)
class Observation:
    """One value from a structured source (inventories, stocks, COT, releases)."""

    series: str
    as_of_utc: datetime
    value: float
    unit: str = ""
    source: str = ""
    published_utc: datetime | None = None

    def __post_init__(self) -> None:
        _require(bool(self.series), "Observation.series must not be empty")
        object.__setattr__(self, "as_of_utc", ensure_utc(self.as_of_utc, field="Observation.as_of_utc"))
        if self.published_utc is not None:
            object.__setattr__(
                self, "published_utc", ensure_utc(self.published_utc, field="Observation.published_utc")
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "series": self.series,
            "as_of_utc": to_utc_iso(self.as_of_utc),
            "published_utc": to_utc_iso(self.published_utc) if self.published_utc else None,
            "value": self.value,
            "unit": self.unit,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class Event:
    """A scheduled calendar event (FOMC, EIA release, macro data)."""

    name: str
    scheduled_utc: datetime
    kind: str = "other"
    status: str = "scheduled"
    instruments: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require(bool(self.name), "Event.name must not be empty")
        object.__setattr__(self, "scheduled_utc", ensure_utc(self.scheduled_utc, field="Event.scheduled_utc"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "scheduled_utc": to_utc_iso(self.scheduled_utc),
            "kind": self.kind,
            "status": self.status,
            "instruments": list(self.instruments),
        }


@dataclass(frozen=True, slots=True)
class Trigger:
    """Why an analysis ran."""

    instrument: str
    kind: TriggerKind
    window_start_utc: datetime
    window_end_utc: datetime
    return_pct: float
    threshold_used: float
    status: str = "pending"
    event_id: int | None = None

    def __post_init__(self) -> None:
        _require(self.kind in ("price", "event", "scheduled"), f"invalid trigger kind {self.kind!r}")
        if self.event_id is not None:
            _require(
                isinstance(self.event_id, int) and not isinstance(self.event_id, bool) and self.event_id > 0,
                "Trigger.event_id must be a positive integer or None",
            )
        object.__setattr__(
            self, "window_start_utc", ensure_utc(self.window_start_utc, field="Trigger.window_start_utc")
        )
        object.__setattr__(
            self, "window_end_utc", ensure_utc(self.window_end_utc, field="Trigger.window_end_utc")
        )
        _require(self.window_end_utc > self.window_start_utc, "Trigger window end must be after start")

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument": self.instrument,
            "kind": self.kind,
            "window_start_utc": to_utc_iso(self.window_start_utc),
            "window_end_utc": to_utc_iso(self.window_end_utc),
            "return_pct": self.return_pct,
            "threshold_used": self.threshold_used,
            "status": self.status,
            "event_id": self.event_id,
        }


# ---------------------------------------------------------------------------
# Context pack (phase 4 output, phase 5 input)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ContextTrigger:
    instrument: str
    move_pct: float
    window_start_utc: datetime
    window_end_utc: datetime

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "window_start_utc", ensure_utc(self.window_start_utc, field="ContextTrigger.window_start_utc")
        )
        object.__setattr__(
            self, "window_end_utc", ensure_utc(self.window_end_utc, field="ContextTrigger.window_end_utc")
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ContextTrigger:
        window = _as_sequence(data.get("window_utc"), "trigger.window_utc")
        _require(len(window) == 2, "trigger.window_utc must have exactly two timestamps")
        return cls(
            instrument=_as_str(data.get("instrument"), "trigger.instrument"),
            move_pct=_as_float(data.get("move_pct"), "trigger.move_pct"),
            window_start_utc=parse_utc(_as_str(window[0], "trigger.window_utc[0]")),
            window_end_utc=parse_utc(_as_str(window[1], "trigger.window_utc[1]")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument": self.instrument,
            "move_pct": self.move_pct,
            "window_utc": [to_utc_iso(self.window_start_utc), to_utc_iso(self.window_end_utc)],
        }


@dataclass(frozen=True, slots=True)
class ContextPrice:
    instrument: str
    move_pct: float

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ContextPrice:
        return cls(
            instrument=_as_str(data.get("instrument"), "prices[].instrument"),
            move_pct=_as_float(data.get("move_pct"), "prices[].move_pct"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {"instrument": self.instrument, "move_pct": self.move_pct}


@dataclass(frozen=True, slots=True)
class ContextItem:
    """A headline inside the context pack, with the id the analyst must cite."""

    id: str
    source: str
    pub_utc: datetime
    seen_utc: datetime
    title: str
    text: str = ""
    headline_only: bool = False

    def __post_init__(self) -> None:
        _require(bool(self.id), "ContextItem.id must not be empty")
        object.__setattr__(self, "pub_utc", ensure_utc(self.pub_utc, field="ContextItem.pub_utc"))
        object.__setattr__(self, "seen_utc", ensure_utc(self.seen_utc, field="ContextItem.seen_utc"))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ContextItem:
        return cls(
            id=_as_str(data.get("id"), "items[].id"),
            source=_as_str(data.get("source"), "items[].source"),
            pub_utc=parse_utc(_as_str(data.get("pub_utc"), "items[].pub_utc")),
            seen_utc=parse_utc(_as_str(data.get("seen_utc"), "items[].seen_utc")),
            title=_as_str(data.get("title"), "items[].title"),
            text=_as_str(data.get("text", ""), "items[].text", allow_empty=True),
            headline_only=_as_bool(data.get("headline_only", False), "items[].headline_only"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "pub_utc": to_utc_iso(self.pub_utc),
            "seen_utc": to_utc_iso(self.seen_utc),
            "title": self.title,
            "text": self.text,
            "headline_only": self.headline_only,
        }


@dataclass(frozen=True, slots=True)
class ContextDataPoint:
    id: str
    series: str
    value: float | str
    as_of_utc: datetime
    unit: str = ""
    change: float | str | None = None
    source: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of_utc", ensure_utc(self.as_of_utc, field="ContextDataPoint.as_of_utc"))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ContextDataPoint:
        change = data.get("change")
        if change is not None and not isinstance(change, (int, float, str)):
            raise ContractError("data[].change must be a number, string or null")
        return cls(
            id=_as_str(data.get("id"), "data[].id"),
            series=_as_str(data.get("series"), "data[].series"),
            value=data.get("value"),
            as_of_utc=parse_utc(_as_str(data.get("as_of_utc"), "data[].as_of_utc")),
            unit=_as_str(data.get("unit", ""), "data[].unit", allow_empty=True),
            change=change,
            source=_as_str(data.get("source", ""), "data[].source", allow_empty=True),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "series": self.series,
            "value": self.value,
            "change": self.change,
            "as_of_utc": to_utc_iso(self.as_of_utc),
            "unit": self.unit,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class ContextEvent:
    id: str
    name: str
    time_utc: datetime
    kind: str = "other"

    def __post_init__(self) -> None:
        object.__setattr__(self, "time_utc", ensure_utc(self.time_utc, field="ContextEvent.time_utc"))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ContextEvent:
        return cls(
            id=_as_str(data.get("id"), "events[].id"),
            name=_as_str(data.get("name"), "events[].name"),
            time_utc=parse_utc(_as_str(data.get("time_utc"), "events[].time_utc")),
            kind=_as_str(data.get("kind", "other"), "events[].kind", allow_empty=True),
        )

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "time_utc": to_utc_iso(self.time_utc), "kind": self.kind}


@dataclass(frozen=True, slots=True)
class ContextMemory:
    """One dated memory fact attached to a pack as *background*.

    Memory facts are not fresh evidence: they describe an ongoing fundamental
    (central-bank policy, OPEC+ quotas, a strike, a tariff) and are explicitly
    dated.  The analyst may cite ``ref`` when framing them as ongoing context
    and must never present them as breaking news from today.
    """

    ref: str
    fact_id: int
    scope: str
    horizon: str
    sentiment: str
    summary: str
    status: str
    first_seen_utc: datetime
    last_confirmed_utc: datetime
    expires_at_utc: datetime | None = None

    def __post_init__(self) -> None:
        _require(bool(self.ref), "background[].ref must not be empty")
        _require(isinstance(self.fact_id, int) and not isinstance(self.fact_id, bool), "background[].fact_id must be an integer")
        _require(self.horizon in ("structural", "episodic", "transient"), f"invalid background horizon {self.horizon!r}")
        _require(
            self.sentiment in ("bullish", "bearish", "neutral", "mixed"),
            f"invalid background sentiment {self.sentiment!r}",
        )
        _require(bool(self.summary.strip()), "background[].summary must not be empty")
        object.__setattr__(
            self, "first_seen_utc", ensure_utc(self.first_seen_utc, field="background[].first_seen_utc")
        )
        object.__setattr__(
            self,
            "last_confirmed_utc",
            ensure_utc(self.last_confirmed_utc, field="background[].last_confirmed_utc"),
        )
        if self.expires_at_utc is not None:
            object.__setattr__(
                self, "expires_at_utc", ensure_utc(self.expires_at_utc, field="background[].expires_at_utc")
            )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ContextMemory:
        return cls(
            ref=_as_str(data.get("ref"), "background[].ref"),
            fact_id=_as_int(data.get("fact_id"), "background[].fact_id"),
            scope=_as_str(data.get("scope"), "background[].scope"),
            horizon=_as_str(data.get("horizon"), "background[].horizon"),
            sentiment=_as_str(data.get("sentiment"), "background[].sentiment"),
            summary=_as_str(data.get("summary"), "background[].summary"),
            status=_as_str(data.get("status"), "background[].status"),
            first_seen_utc=parse_utc(_as_str(data.get("first_seen_utc"), "background[].first_seen_utc")),
            last_confirmed_utc=parse_utc(
                _as_str(data.get("last_confirmed_utc"), "background[].last_confirmed_utc")
            ),
            expires_at_utc=_optional_utc(data.get("expires_at_utc"), "background[].expires_at_utc"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "fact_id": self.fact_id,
            "scope": self.scope,
            "horizon": self.horizon,
            "sentiment": self.sentiment,
            "summary": self.summary,
            "status": self.status,
            "first_seen_utc": to_utc_iso(self.first_seen_utc),
            "last_confirmed_utc": to_utc_iso(self.last_confirmed_utc),
            "expires_at_utc": to_utc_iso(self.expires_at_utc) if self.expires_at_utc else None,
        }


@dataclass(frozen=True, slots=True)
class ContextPack:
    """Bounded, citable evidence handed to both the analyst and verifier."""

    trigger: ContextTrigger
    prices: tuple[ContextPrice, ...] = ()
    items: tuple[ContextItem, ...] = ()
    data: tuple[ContextDataPoint, ...] = ()
    events: tuple[ContextEvent, ...] = ()
    background: tuple[ContextMemory, ...] = ()

    def __post_init__(self) -> None:
        ids = (
            [item.id for item in self.items]
            + [point.id for point in self.data]
            + [event.id for event in self.events]
            + [memory.ref for memory in self.background]
        )
        _require(len(ids) == len(set(ids)), "context pack ids must be unique across items, data, events and background")

    def to_dict(self) -> dict[str, Any]:
        return {
            "trigger": self.trigger.to_dict(),
            "prices": [price.to_dict() for price in self.prices],
            "items": [item.to_dict() for item in self.items],
            "data": [point.to_dict() for point in self.data],
            "events": [event.to_dict() for event in self.events],
            "background": [memory.to_dict() for memory in self.background],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ContextPack:
        return cls(
            trigger=ContextTrigger.from_dict(_as_mapping(data.get("trigger"), "trigger")),
            prices=tuple(ContextPrice.from_dict(_as_mapping(v, "prices[]")) for v in _as_sequence(data.get("prices", []), "prices")),
            items=tuple(ContextItem.from_dict(_as_mapping(v, "items[]")) for v in _as_sequence(data.get("items", []), "items")),
            data=tuple(ContextDataPoint.from_dict(_as_mapping(v, "data[]")) for v in _as_sequence(data.get("data", []), "data")),
            events=tuple(ContextEvent.from_dict(_as_mapping(v, "events[]")) for v in _as_sequence(data.get("events", []), "events")),
            # Historical (v4) ``context_json`` rows have no ``background`` key.
            # Defaulting to an empty tuple keeps ``replay`` working unchanged.
            background=tuple(
                ContextMemory.from_dict(_as_mapping(v, "background[]"))
                for v in _as_sequence(data.get("background") or [], "background")
            ),
        )

    @classmethod
    def from_json(cls, text: str) -> ContextPack:
        return cls.from_dict(parse_json_object(text, field_name="context pack"))


# ---------------------------------------------------------------------------
# Analyst and verifier contracts
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AnalystDriver:
    rank: int
    claim: str
    cites: tuple[str, ...]
    timing: DriverTiming
    confidence: Confidence

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AnalystDriver:
        timing = _as_str(data.get("timing"), "drivers[].timing")
        confidence = _as_str(data.get("confidence"), "drivers[].confidence")
        if timing not in ("before", "after", "unclear"):
            raise ContractError(f"drivers[].timing must be before, after or unclear, got {timing!r}")
        if confidence not in ("high", "medium", "low"):
            raise ContractError(f"drivers[].confidence must be high, medium or low, got {confidence!r}")
        cites = tuple(_as_str(v, "drivers[].cites[]") for v in _as_sequence(data.get("cites"), "drivers[].cites"))
        _require(bool(cites), "drivers[].cites must contain at least one citation id")
        return cls(
            rank=_as_int(data.get("rank"), "drivers[].rank"),
            claim=_as_str(data.get("claim"), "drivers[].claim"),
            cites=cites,
            timing=timing,  # type: ignore[arg-type]
            confidence=confidence,  # type: ignore[arg-type]
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "claim": self.claim,
            "cites": list(self.cites),
            "timing": self.timing,
            "confidence": self.confidence,
        }


@dataclass(frozen=True, slots=True)
class AnalystDraft:
    no_clear_driver: bool
    summary: str
    drivers: tuple[AnalystDriver, ...] = ()
    other_instruments: str = ""
    unknowns: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AnalystDraft:
        return cls(
            no_clear_driver=_as_bool(data.get("no_clear_driver"), "no_clear_driver"),
            summary=_as_str(data.get("summary"), "summary"),
            drivers=tuple(
                AnalystDriver.from_dict(_as_mapping(v, "drivers[]"))
                for v in _as_sequence(data.get("drivers", []), "drivers")
            ),
            other_instruments=_as_str(
                data.get("other_instruments", ""), "other_instruments", allow_empty=True
            ),
            unknowns=tuple(
                _as_str(v, "unknowns[]") for v in _as_sequence(data.get("unknowns", []), "unknowns")
            ),
        )

    @classmethod
    def from_json(cls, text: str) -> AnalystDraft:
        return cls.from_dict(parse_json_object(text, field_name="analyst response"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "no_clear_driver": self.no_clear_driver,
            "summary": self.summary,
            "drivers": [driver.to_dict() for driver in self.drivers],
            "other_instruments": self.other_instruments,
            "unknowns": list(self.unknowns),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)


@dataclass(frozen=True, slots=True)
class VerifierIssue:
    claim: str
    problem: str

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VerifierIssue:
        return cls(
            claim=_as_str(data.get("claim"), "issues[].claim"),
            problem=_as_str(data.get("problem"), "issues[].problem"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {"claim": self.claim, "problem": self.problem}


@dataclass(frozen=True, slots=True)
class VerifierResult:
    verdict: VerifierVerdict
    issues: tuple[VerifierIssue, ...] = ()
    bullets: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VerifierResult:
        verdict = _as_str(data.get("verdict"), "verdict")
        if verdict not in ("pass", "fail"):
            raise ContractError(f"verdict must be pass or fail, got {verdict!r}")
        return cls(
            verdict=verdict,  # type: ignore[arg-type]
            issues=tuple(
                VerifierIssue.from_dict(_as_mapping(v, "issues[]"))
                for v in _as_sequence(data.get("issues", []), "issues")
            ),
            bullets=tuple(_as_str(v, "bullets[]") for v in _as_sequence(data.get("bullets", []), "bullets")),
        )

    @classmethod
    def from_json(cls, text: str) -> VerifierResult:
        return cls.from_dict(parse_json_object(text, field_name="verifier response"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "issues": [issue.to_dict() for issue in self.issues],
            "bullets": list(self.bullets),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)


@dataclass(slots=True)
class EmailMessage:
    """An email ready to render or send.  ``analysis_id`` is null for health mail."""

    kind: EmailKind
    subject: str
    body: str
    recipients: tuple[str, ...]
    sender: str = ""
    analysis_id: int | None = None
    status: EmailStatus = "draft"
    sent_utc: datetime | None = None
    error: str | None = None
    html_body: str | None = None
    cc: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in ("alert", "brief", "health"):
            raise ContractError(f"invalid email kind {self.kind!r}")
        if not self.subject.strip():
            raise ContractError("EmailMessage.subject must not be empty")
        if not self.recipients:
            raise ContractError("EmailMessage.recipients must not be empty")
        if self.html_body is not None and not isinstance(self.html_body, str):
            raise ContractError("EmailMessage.html_body must be a string or None")
        if isinstance(self.cc, (str, bytes)):
            raise ContractError("EmailMessage.cc must be a sequence of addresses")
        object.__setattr__(self, "cc", tuple(self.cc))
        if self.sent_utc is not None:
            self.sent_utc = ensure_utc(self.sent_utc, field="EmailMessage.sent_utc")

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "subject": self.subject,
            "body": self.body,
            "html_body": self.html_body,
            "recipients": list(self.recipients),
            "cc": list(self.cc),
            "sender": self.sender,
            "analysis_id": self.analysis_id,
            "status": self.status,
            "sent_utc": to_utc_iso(self.sent_utc) if self.sent_utc else None,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class RunRecord:
    """Read model for one run_log row."""

    id: int
    component: str
    started_utc: datetime
    finished_utc: datetime | None
    ok: bool
    detail: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> RunRecord:
        detail_raw = row["detail"]
        if isinstance(detail_raw, str) and detail_raw:
            try:
                detail = json.loads(detail_raw)
            except json.JSONDecodeError:
                detail = {"raw": detail_raw}
        else:
            detail = detail_raw or {}
        return cls(
            id=int(row["id"]),
            component=str(row["component"]),
            started_utc=parse_utc(str(row["started_utc"])),
            finished_utc=parse_utc(str(row["finished_utc"])) if row["finished_utc"] else None,
            ok=bool(row["ok"]),
            detail=detail if isinstance(detail, dict) else {"value": detail},
        )


__all__ = [
    "AnalystDriver",
    "AnalystDraft",
    "Bar",
    "Confidence",
    "ContextDataPoint",
    "ContextEvent",
    "ContextItem",
    "ContextMemory",
    "ContextPack",
    "ContextPrice",
    "ContextTrigger",
    "ContractError",
    "DriverTiming",
    "EmailKind",
    "EmailMessage",
    "EmailStatus",
    "Event",
    "FeedItem",
    "FeedRole",
    "FeedVerdict",
    "InstrumentName",
    "Observation",
    "RunRecord",
    "Tick",
    "Trigger",
    "TriggerKind",
    "VerifierIssue",
    "VerifierResult",
    "VerifierVerdict",
    "hash_link",
    "normalise_title",
    "parse_json_object",
]
