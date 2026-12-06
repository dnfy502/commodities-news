"""Zerodha Kite Connect v3 client for MCX prices.

Everything here is standard library: ``urllib`` for transport, ``csv`` for the
instrument dump and ``json`` for quotes.  There is no dependency on
``requests`` and no global socket use, so tests can inject a fake transport and
never touch the network.

Endpoints used (all from the Kite Connect v3 documentation, mirrored in
``docs/research/data-sources.md``; do not guess others):

* ``GET /instruments/MCX`` - daily instrument dump, public in practice,
  conditional on ``If-None-Match``.
* ``GET /instruments`` - all-exchange dump, needed only for the CDS USD/INR
  future.
* ``GET /instruments/historical/{token}/{interval}`` - candles, 3 req/s.
* ``GET /quote/ltp`` and ``GET /quote`` - quotes, 1 req/s.
* ``GET /user/profile`` - token health check.

Credentials
-----------
``Authorization: token <api_key>:<access_token>``.  Values come from the
process environment (or the shared :mod:`commodities.secrets` loader when
:meth:`KiteClient.from_env` is used), are never written to disk, and are
redacted from every exception and log line.

Failure classification
----------------------
* 401/403 -> :class:`TokenExpired` (the daily 06:00 IST token death is an
  operational event, not a retryable error).  When a 403 comes from an expired
  session and the client was given a ``token_refresher``, it may refresh the
  token **once** and retry the request once; a 401 (bad API key) never does;
* 429 -> :class:`RateLimited` carrying ``Retry-After``;
* 5xx and network failures -> retried three times with exponential backoff,
  then :class:`KiteAPIError` / :class:`Unreachable`;
* every other 4xx -> immediate :class:`KiteAPIError` (never retried).
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from ..config import InstrumentConfig
from ..models import Bar, Tick
from ..secrets import Secrets, redact as _redact_secret
from ..timeutil import IST, ensure_utc, parse_utc, to_ist, to_utc_iso, utc_now

KITE_BASE_URL = "https://api.kite.trade"
MCX = "MCX"
CDS = "CDS"
DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_INSTRUMENT_TTL_HOURS = 24
DEFAULT_REFRESH_HOUR_IST = 8
MAX_STALE_CACHE_HOURS = 48
HISTORY_CHUNK_DAYS = 30
MAX_RETRY_AFTER_SECONDS = 60.0
SUPPORTED_INTERVALS = (
    "minute",
    "3minute",
    "5minute",
    "10minute",
    "15minute",
    "30minute",
    "60minute",
    "day",
)
_USER_AGENT = "commodities-news/0.1 (personal research; Kite Connect v3)"

#: Config's ``kite_symbol`` is a placeholder (``GOLD_FRONT``).  This is the
#: documented default mapping from an instrument slug/placeholder to Kite's
#: ``name`` column.  A future config key ``kite_underlying`` overrides it.
DEFAULT_UNDERLYINGS: dict[str, str] = {
    "gold": "GOLD",
    "silver": "SILVER",
    "copper": "COPPER",
    "crude": "CRUDEOIL",
    "crudeoil": "CRUDEOIL",
    "crude_oil": "CRUDEOIL",
}
KNOWN_UNDERLYINGS = frozenset(
    {
        "GOLD",
        "SILVER",
        "COPPER",
        "CRUDEOIL",
        "GOLDM",
        "GOLDGUINEA",
        "GOLDPETAL",
        "SILVERM",
        "SILVERMIC",
        "CRUDEOILM",
    }
)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class KiteError(RuntimeError):
    """Base class for every Kite failure.  Messages never contain secrets."""


class KiteAuthError(KiteError):
    """Credentials are missing or unusable before a request is made."""


class KiteConfigError(KiteError):
    """Configuration cannot be mapped to a Kite instrument."""


class TokenExpired(KiteAuthError):
    """The server answered 401/403: log in again, do not retry.

    ``status_code``, ``kite_message`` and ``error_type`` are optional context
    so the client can tell an expired session (403 ``TokenException``) apart
    from a bad API key (401).  Messages never contain credentials.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        kite_message: str = "",
        error_type: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.kite_message = kite_message
        self.error_type = error_type


class TokenException(TokenExpired):
    """HTTP 403 with Kite ``error_type == "TokenException"``.

    This is the documented "access token is invalid or has expired" response:
    the daily login minted a token that the server no longer accepts.
    """


class RateLimited(KiteError):
    """The server answered 429."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after

    @property
    def retry_after_seconds(self) -> float | None:
        return self.retry_after


class Unreachable(KiteError):
    """DNS, TLS or connection failure; the request may work later."""


class KiteAPIError(KiteError):
    """A non-success HTTP status or a ``status: error`` JSON body."""

    def __init__(self, message: str, *, status_code: int | None = None, kite_message: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.kite_message = kite_message


class KiteProtocolError(KiteError):
    """The response parsed as HTTP but not as the documented Kite shape."""


class KiteParseError(KiteProtocolError):
    """A CSV row or candle array is malformed."""


class InstrumentNotFound(KiteError):
    """No live contract matched the requested underlying."""


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HttpRequest:
    method: str
    url: str
    headers: Mapping[str, str] = field(repr=False)
    body: bytes | None = None


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes = b""

    def header(self, name: str) -> str | None:
        wanted = name.lower()
        for key, value in self.headers.items():
            if key.lower() == wanted:
                return value
        return None

    def json(self) -> Any:
        if not self.body:
            raise KiteProtocolError("empty response body")
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise KiteProtocolError(f"response is not valid UTF-8 JSON: {exc}") from exc


class TransportError(OSError):
    """A transport failed before producing an HTTP response."""


class UrllibTransport:
    """Default stdlib transport.  ``HTTPError`` becomes a normal response.

    ``opener`` may be a ``urllib.request.OpenerDirector`` or any callable with
    the ``urlopen`` signature; tests inject a fake transport instead.
    """

    def __init__(self, opener: Any | None = None) -> None:
        self._opener = opener

    def _open(self, request: Request, *, timeout: float):
        if self._opener is None:
            return urlopen(request, timeout=timeout)
        if hasattr(self._opener, "open"):
            return self._opener.open(request, timeout=timeout)
        return self._opener(request, timeout=timeout)

    def send(self, request: HttpRequest, *, timeout: float) -> HttpResponse:
        urllib_request = Request(
            request.url,
            data=request.body,
            headers=dict(request.headers),
            method=request.method,
        )
        try:
            with self._open(urllib_request, timeout=timeout) as response:
                body = response.read()
                headers = {key: value for key, value in response.headers.items()}
                return HttpResponse(status=int(response.status), headers=headers, body=body)
        except HTTPError as exc:
            try:
                body = exc.read()
            except OSError:
                body = b""
            headers = {key: value for key, value in (exc.headers.items() if exc.headers else [])}
            return HttpResponse(status=int(exc.code), headers=headers, body=body)
        except (URLError, TimeoutError, OSError) as exc:
            raise TransportError(f"{type(exc).__name__}: {exc}") from exc


# ---------------------------------------------------------------------------
# Rate limiting and retry helpers
# ---------------------------------------------------------------------------


class RateLimiter:
    """A simple minimum-interval limiter driven by injectable clocks."""

    def __init__(
        self,
        min_interval_seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        enabled: bool = True,
    ) -> None:
        self.min_interval_seconds = min_interval_seconds
        self._clock = clock
        self._sleep = sleep
        self._enabled = enabled
        self._last: float | None = None

    def acquire(self) -> None:
        if not self._enabled:
            return
        now = self._clock()
        if self._last is not None:
            wait = self.min_interval_seconds - (now - self._last)
            if wait > 0:
                self._sleep(wait)
                now = self._clock()
        self._last = now


def parse_retry_after(value: str | None) -> float | None:
    """Parse ``Retry-After`` seconds.  HTTP-date values are not used by Kite."""

    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        return None
    if seconds < 0:
        return None
    return seconds


# ---------------------------------------------------------------------------
# Instruments
# ---------------------------------------------------------------------------

_REQUIRED_INSTRUMENT_COLUMNS = {
    "instrument_token",
    "tradingsymbol",
    "name",
    "expiry",
    "instrument_type",
    "exchange",
}


@dataclass(frozen=True, slots=True)
class Instrument:
    """One row of Kite's instrument dump, with the fields this project uses."""

    instrument_token: int
    tradingsymbol: str
    name: str
    expiry: date | None
    instrument_type: str
    segment: str
    exchange: str
    exchange_token: int | None = None
    last_price: float = 0.0
    tick_size: float = 0.0
    lot_size: float = 0.0

    @property
    def key(self) -> str:
        """Quote key, for example ``MCX:GOLD26DECFUT``."""

        return f"{self.exchange}:{self.tradingsymbol}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_token": self.instrument_token,
            "tradingsymbol": self.tradingsymbol,
            "name": self.name,
            "expiry": self.expiry.isoformat() if self.expiry else None,
            "instrument_type": self.instrument_type,
            "segment": self.segment,
            "exchange": self.exchange,
        }


def _optional_int(value: str | None) -> int | None:
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        return int(float(raw))
    except ValueError:
        return None


def _optional_float(value: Any, *, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    raw = str(value).strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def parse_instruments_csv(data: str | bytes) -> list[Instrument]:
    """Parse the documented dump (the header drives the parse).

    ``last_price`` is *not* realtime and is only kept for diagnostics.  Expired
    rows are retained: the caller filters by date and the cache preserves
    tokens that can never be re-fetched from Kite once they leave the master.
    """

    if isinstance(data, bytes):
        text = data.decode("utf-8-sig")
    else:
        text = data.lstrip("\ufeff")
    if not text.strip():
        raise KiteParseError("instrument dump is empty")

    reader = csv.DictReader(io.StringIO(text))
    fieldnames = {name.strip() for name in (reader.fieldnames or []) if name}
    missing = _REQUIRED_INSTRUMENT_COLUMNS - fieldnames
    if missing:
        raise KiteParseError(
            "instrument dump is missing column(s): " + ", ".join(sorted(missing))
        )

    instruments: list[Instrument] = []
    for line_number, row in enumerate(reader, start=2):
        cleaned = {(key or "").strip(): (value or "").strip() for key, value in row.items()}
        token_raw = cleaned.get("instrument_token", "")
        symbol = cleaned.get("tradingsymbol", "")
        if not token_raw and not symbol:
            continue
        if not token_raw or not symbol:
            raise KiteParseError(f"instrument dump line {line_number}: missing token or tradingsymbol")
        try:
            token = int(token_raw)
        except ValueError as exc:
            raise KiteParseError(
                f"instrument dump line {line_number}: instrument_token {token_raw!r} is not an integer"
            ) from exc
        expiry_raw = cleaned.get("expiry", "")
        expiry: date | None = None
        if expiry_raw:
            try:
                expiry = date.fromisoformat(expiry_raw)
            except ValueError as exc:
                raise KiteParseError(
                    f"instrument dump line {line_number}: expiry {expiry_raw!r} is not YYYY-MM-DD"
                ) from exc
        instruments.append(
            Instrument(
                instrument_token=token,
                exchange_token=_optional_int(cleaned.get("exchange_token")),
                tradingsymbol=symbol,
                name=cleaned.get("name", ""),
                expiry=expiry,
                instrument_type=cleaned.get("instrument_type", "").upper(),
                segment=cleaned.get("segment", ""),
                exchange=cleaned.get("exchange", "").upper(),
                last_price=_optional_float(cleaned.get("last_price")),
                tick_size=_optional_float(cleaned.get("tick_size")),
                lot_size=_optional_float(cleaned.get("lot_size")),
            )
        )
    if not instruments:
        raise KiteParseError("instrument dump has a header but no rows")
    return instruments


def filter_contracts(
    instruments: Iterable[Instrument],
    underlying: str,
    *,
    exchange: str = MCX,
    instrument_type: str = "FUT",
    today: date | None = None,
) -> list[Instrument]:
    """Exact-name futures chain, nearest expiry first.

    Matching is on the dump's ``name`` column, never ``tradingsymbol.startswith``.
    That is what keeps ``GOLDM``, ``GOLDGUINEA``, ``GOLDPETAL``, ``SILVERMIC``
    and ``CRUDEOILM`` out of the four commodities.
    """

    wanted = underlying.strip().upper()
    wanted_exchange = exchange.strip().upper()
    wanted_type = instrument_type.strip().upper()
    matched: list[Instrument] = []
    for instrument in instruments:
        if instrument.exchange.upper() != wanted_exchange:
            continue
        if instrument.instrument_type.upper() != wanted_type:
            continue
        if instrument.name.strip().upper() != wanted:
            continue
        if instrument.expiry is None:
            continue
        if today is not None and instrument.expiry < today:
            continue
        matched.append(instrument)
    matched.sort(key=lambda item: (item.expiry, item.tradingsymbol, item.instrument_token))
    return matched


def front_month_contract(
    instruments: Iterable[Instrument],
    underlying: str,
    *,
    exchange: str = MCX,
    today: date | None = None,
) -> Instrument:
    """Nearest non-expired future for one exact underlying."""

    chain = filter_contracts(instruments, underlying, exchange=exchange, today=today)
    if not chain:
        label = today.isoformat() if today else "today"
        raise InstrumentNotFound(f"no live {underlying.upper()} FUT contract on {exchange} for {label}")
    return chain[0]


def underlying_for(instrument_cfg: InstrumentConfig | Any) -> str:
    """Resolve the Kite ``name`` for a configured instrument.

    Order: an explicit ``kite_underlying`` attr (future config key), then the
    configured ``kite_symbol`` (``GOLD_FRONT`` -> ``GOLD``, ``CRUDE_FRONT`` ->
    ``CRUDEOIL``), then the instrument slug.  The placeholders in
    ``config/config.yaml`` are deliberately not tradingsymbols.
    """

    explicit = getattr(instrument_cfg, "kite_underlying", None)
    if explicit:
        return str(explicit).strip().upper()

    raw = str(getattr(instrument_cfg, "kite_symbol", "") or "").strip().upper()
    if raw.startswith("MCX:"):
        raw = raw.split(":", 1)[1]
    if raw.endswith("_FRONT"):
        raw = raw[: -len("_FRONT")]
    raw = raw.replace(" ", "_")
    if raw in DEFAULT_UNDERLYINGS:
        return DEFAULT_UNDERLYINGS[raw]
    if raw in KNOWN_UNDERLYINGS:
        return raw

    slug = str(getattr(instrument_cfg, "name", "") or "").strip().lower()
    if slug in DEFAULT_UNDERLYINGS:
        return DEFAULT_UNDERLYINGS[slug]
    if slug.upper() in KNOWN_UNDERLYINGS:
        return slug.upper()
    raise KiteConfigError(
        f"cannot map instrument {slug or raw!r} to a Kite underlying; "
        "set kite_symbol to GOLD/SILVER/COPPER/CRUDEOIL or add kite_underlying"
    )


# ---------------------------------------------------------------------------
# Roll rule (pure functions; no file or network access)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RollDecision:
    """The outcome of applying the documented roll rule to one chain."""

    front: Instrument
    next: Instrument | None
    action: str  # "initial" | "hold" | "roll"
    reason: str
    volume_streak: int = 0
    roll_date: date | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "front": self.front.tradingsymbol,
            "front_token": self.front.instrument_token,
            "front_expiry": self.front.expiry.isoformat() if self.front.expiry else None,
            "next": self.next.tradingsymbol if self.next else None,
            "next_token": self.next.instrument_token if self.next else None,
            "action": self.action,
            "reason": self.reason,
            "volume_streak": self.volume_streak,
            "roll_date": self.roll_date.isoformat() if self.roll_date else None,
        }


_MONTHLY_USDINR = re.compile(r"^USDINR\d{2}[A-Z]{3}FUT$")


def select_usdinr_contract(
    instruments: Iterable[Instrument],
    *,
    today: date | None = None,
) -> Instrument | None:
    """Front monthly USD/INR future from the CDS dump.

    Kite lists weekly contracts too (``USDINR26D18FUT``).  For a context
    series the monthly future is the useful one; if only weeklies exist, fall
    back to the nearest CDS USDINR future rather than returning nothing.
    """

    chain = filter_contracts(instruments, "USDINR", exchange=CDS, today=today)
    if not chain:
        return None
    monthly = [contract for contract in chain if _MONTHLY_USDINR.match(contract.tradingsymbol)]
    return (monthly or chain)[0]


def decide_front_month(
    chain: Sequence[Instrument],
    today: date,
    *,
    current_token: int | None = None,
    front_volume: float | None = None,
    next_volume: float | None = None,
    volume_streak: int = 0,
    days_before_expiry: int = 3,
    volume_window_days: int = 7,
    required_volume_streak: int = 2,
) -> RollDecision:
    """Apply the roll rule to an expiry-sorted chain.

    Rule (deliverable wording, which is the sensible reading of the research
    note's ``next.expiry - today`` line):

    1. the front month is the nearest non-expired expiry on first resolution;
    2. roll to the next expiry when the **active** contract is within three
       calendar days of its own expiry;
    3. otherwise roll when next-month volume exceeded active-month volume for
       two consecutive polls, but never more than seven days before the active
       contract expires.

    ``current_token`` is the persisted active contract.  Once a contract has
    been rolled to (for example by the volume rule before its expiry window),
    it stays the active front even though an earlier expiry is still listed.
    Letting the nearest contract win every poll would undo an early volume roll
    on the very next cycle.

    Returns a decision only; persisting the two-cycle streak is the caller's
    job (:func:`update_roll_state`).
    """

    if not chain:
        raise InstrumentNotFound("empty contract chain")

    def pair(active_index: int) -> tuple[Instrument, Instrument | None]:
        return chain[active_index], (chain[active_index + 1] if active_index + 1 < len(chain) else None)

    def build(
        active_index: int,
        *,
        action: str,
        reason: str,
        streak: int,
        origin_index: int,
    ) -> RollDecision:
        active, following = pair(active_index)
        expiry = chain[origin_index].expiry
        assert expiry is not None
        return RollDecision(
            front=active,
            next=following,
            action=action,
            reason=reason,
            volume_streak=streak,
            roll_date=expiry - timedelta(days=days_before_expiry),
        )

    if current_token is None:
        # First resolution still honours the roll window: starting an hour
        # before expiry on a contract that expires tomorrow would be wrong.
        head_expiry = chain[0].expiry
        assert head_expiry is not None
        if len(chain) > 1 and (head_expiry - today).days <= days_before_expiry:
            return build(1, action="initial", reason="expiry_window", streak=0, origin_index=0)
        return build(0, action="initial", reason="nearest_expiry", streak=0, origin_index=0)

    current_index = next(
        (index for index, instrument in enumerate(chain) if instrument.instrument_token == current_token),
        None,
    )
    if current_index is None:
        return build(0, action="roll", reason="current_contract_missing", streak=0, origin_index=0)

    active, following = pair(current_index)
    expiry = active.expiry
    assert expiry is not None
    days_to_expiry = (expiry - today).days

    if days_to_expiry <= days_before_expiry:
        if following is None:
            return build(
                current_index,
                action="hold",
                reason="expiry_window_no_next",
                streak=0,
                origin_index=current_index,
            )
        return build(
            current_index + 1,
            action="roll",
            reason="expiry_window",
            streak=0,
            origin_index=current_index,
        )

    if following is not None and front_volume is not None and next_volume is not None:
        if days_to_expiry > volume_window_days:
            return build(
                current_index,
                action="hold",
                reason="volume_outside_window",
                streak=0,
                origin_index=current_index,
            )
        streak = volume_streak + 1 if next_volume > front_volume else 0
        if streak >= required_volume_streak:
            return build(
                current_index + 1,
                action="roll",
                reason="volume",
                streak=0,
                origin_index=current_index,
            )
        return build(
            current_index,
            action="hold",
            reason="volume_wait",
            streak=streak,
            origin_index=current_index,
        )

    if following is not None:
        # A missing quote breaks the "two consecutive cycles" chain.  Carrying
        # a streak across a failed poll would make the rule fire on two
        # non-consecutive observations.
        return build(
            current_index,
            action="hold",
            reason="hold_active" if current_index > 0 else "volume_unavailable",
            streak=0,
            origin_index=current_index,
        )

    reason = "hold_active" if current_index > 0 else "hold"
    return build(
        current_index,
        action="hold",
        reason=reason,
        streak=0,
        origin_index=current_index,
    )


# ---------------------------------------------------------------------------
# Roll state (atomic JSON, not the database)
# ---------------------------------------------------------------------------


def load_roll_state(path: str | Path) -> dict[str, Any]:
    """Read ``var/state/front_month.json``; a missing/corrupt file is empty state.

    Roll state is a cache of a deterministic decision.  Losing it can cost one
    extra volume streak poll, never data, so a corrupt file must not stop the
    price monitor.
    """

    state_path = Path(path).expanduser()
    empty: dict[str, Any] = {"version": 1, "instruments": {}}
    try:
        raw = state_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return empty
    except OSError:
        return empty
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return empty
    if not isinstance(data, dict):
        return empty
    instruments = data.get("instruments")
    if not isinstance(instruments, dict):
        data["instruments"] = {}
    data.setdefault("version", 1)
    return data


def save_roll_state(path: str | Path, state: Mapping[str, Any]) -> None:
    """Atomically replace the roll-state file.

    A reader never sees a half-written JSON document: the new bytes go to a
    temporary file in the same directory, are fsynced, then ``os.replace``
    swaps them in.
    """

    state_path = Path(path).expanduser()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False).encode("utf-8")
    descriptor, temporary_name = tempfile.mkstemp(
        dir=state_path.parent,
        prefix=f".{state_path.name}.",
        suffix=".tmp",
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, state_path)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def update_roll_state(
    state: dict[str, Any],
    instrument: str,
    decision: RollDecision,
    *,
    now: datetime,
) -> dict[str, Any]:
    """Record a decision in the state document and return it (mutated)."""

    entry = state.setdefault("instruments", {}).setdefault(instrument, {})
    previous_token = entry.get("front_token")
    entry.update(
        {
            "front_token": decision.front.instrument_token,
            "front_symbol": decision.front.tradingsymbol,
            "front_expiry": decision.front.expiry.isoformat() if decision.front.expiry else None,
            "next_token": decision.next.instrument_token if decision.next else None,
            "next_symbol": decision.next.tradingsymbol if decision.next else None,
            "next_expiry": decision.next.expiry.isoformat() if decision.next and decision.next.expiry else None,
            "volume_streak": decision.volume_streak,
            "last_action": decision.action,
            "last_reason": decision.reason,
            "updated_utc": to_utc_iso(now),
        }
    )
    if decision.action == "roll":
        entry["rolled_utc"] = to_utc_iso(now)
        entry["rolled_from_token"] = previous_token
    state["updated_utc"] = to_utc_iso(now)
    return state


# ---------------------------------------------------------------------------
# Dump cache
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class InstrumentDump:
    instruments: tuple[Instrument, ...]
    source: str  # "network" | "cache" | "stale_cache"
    path: Path | None = None
    etag: str | None = None
    fetched_utc: datetime | None = None
    warning: str | None = None

    def by_underlying(self, underlying: str, *, today: date | None = None) -> list[Instrument]:
        return filter_contracts(self.instruments, underlying, today=today)


@dataclass(frozen=True, slots=True)
class FrontMonthResolution:
    instrument: str
    underlying: str
    front: Instrument | None
    next: Instrument | None
    decision: RollDecision | None
    dump_source: str
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument": self.instrument,
            "underlying": self.underlying,
            "front": self.front.tradingsymbol if self.front else None,
            "front_token": self.front.instrument_token if self.front else None,
            "front_expiry": self.front.expiry.isoformat() if self.front and self.front.expiry else None,
            "next": self.next.tradingsymbol if self.next else None,
            "next_expiry": self.next.expiry.isoformat() if self.next and self.next.expiry else None,
            "action": self.decision.action if self.decision else None,
            "reason": self.decision.reason if self.decision else None,
            "dump_source": self.dump_source,
            "error": self.error,
        }


# ---------------------------------------------------------------------------
# Timestamp formatting/parsing
# ---------------------------------------------------------------------------


def parse_kite_timestamp(value: str | None, *, field: str = "timestamp") -> datetime | None:
    """Parse a Kite timestamp.

    Kite sends IST clock values in two shapes: ``2026-11-18 14:05:12`` (quote)
    and ``2026-11-18T14:05:00+0530`` (candle).  A naive value is IST by
    definition; an explicit offset is honoured.
    """

    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise KiteParseError(f"{field}={raw!r} is not a valid Kite timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    return parsed.astimezone(timezone.utc)


def _kite_ist_query_time(value: datetime) -> str:
    return ensure_utc(value).astimezone(IST).strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# Candles and quotes
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class KiteCandle:
    ts_utc: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    oi: float | None = None

    def to_bar(self, instrument: str, *, source: str) -> Bar:
        return Bar(
            instrument=instrument,
            ts_utc=self.ts_utc,
            open=self.open,
            high=self.high,
            low=self.low,
            close=self.close,
            volume=self.volume,
            source=source,
        )


@dataclass(frozen=True, slots=True)
class Quote:
    key: str
    instrument_token: int | None
    last_price: float
    timestamp_utc: datetime | None
    volume: float = 0.0
    oi: float = 0.0
    raw: Mapping[str, Any] = field(default_factory=dict)


def parse_candles(payload: Mapping[str, Any], *, token: int | str, interval: str) -> list[KiteCandle]:
    """Parse ``{"status":"success","data":{"candles":[...]}}``."""

    if not isinstance(payload, Mapping):
        raise KiteProtocolError("candle payload is not an object")
    status = payload.get("status")
    if status != "success":
        message = payload.get("message") or "unknown Kite error"
        raise KiteAPIError(f"historical {token} {interval}: {message}")
    data = payload.get("data")
    if not isinstance(data, Mapping) or "candles" not in data:
        raise KiteProtocolError(f"historical {token} {interval}: response has no data.candles")
    candles_raw = data.get("candles")
    if not isinstance(candles_raw, list):
        raise KiteProtocolError(f"historical {token} {interval}: candles is not a list")

    candles: list[KiteCandle] = []
    for index, row in enumerate(candles_raw):
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            raise KiteParseError(
                f"historical {token} {interval}: candle {index} must have at least 6 elements"
            )
        stamp = parse_kite_timestamp(str(row[0]), field=f"candle[{index}].ts")
        assert stamp is not None
        try:
            open_price = float(row[1])
            high = float(row[2])
            low = float(row[3])
            close = float(row[4])
            volume = float(row[5]) if row[5] is not None else 0.0
            oi = float(row[6]) if len(row) > 6 and row[6] is not None else None
        except (TypeError, ValueError) as exc:
            raise KiteParseError(f"historical {token} {interval}: candle {index} has a non-numeric value") from exc
        if high < low:
            raise KiteParseError(f"historical {token} {interval}: candle {index} has high < low")
        if open_price <= 0 or close <= 0:
            raise KiteParseError(f"historical {token} {interval}: candle {index} has a non-positive price")
        candles.append(
            KiteCandle(
                ts_utc=stamp,
                open=open_price,
                high=high,
                low=low,
                close=close,
                volume=volume,
                oi=oi,
            )
        )
    candles.sort(key=lambda candle: candle.ts_utc)
    return candles


def parse_quote_payload(payload: Mapping[str, Any], *, endpoint: str) -> dict[str, Quote]:
    """Parse a ``/quote`` or ``/quote/ltp`` body, never indexing missing keys."""

    if not isinstance(payload, Mapping):
        raise KiteProtocolError(f"{endpoint}: response is not an object")
    if payload.get("status") != "success":
        message = payload.get("message") or "unknown Kite error"
        raise KiteAPIError(f"{endpoint}: {message}")
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise KiteProtocolError(f"{endpoint}: response has no data object")
    quotes: dict[str, Quote] = {}
    for key, raw in data.items():
        if not isinstance(raw, Mapping):
            continue
        last_price = raw.get("last_price")
        if last_price is None:
            continue
        try:
            price = float(last_price)
        except (TypeError, ValueError):
            continue
        quotes[str(key)] = Quote(
            key=str(key),
            instrument_token=_optional_int(str(raw.get("instrument_token", ""))),
            last_price=price,
            timestamp_utc=parse_kite_timestamp(
                raw.get("last_trade_time") or raw.get("timestamp"),
                field=f"{endpoint}.{key}.timestamp",
            ),
            volume=_optional_float(raw.get("volume")),
            oi=_optional_float(raw.get("oi")),
            raw=raw,
        )
    return quotes


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class KiteClient:
    """Kite Connect v3 client with injectable transport, clock and sleeper."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_secret: str | None = None,
        access_token: str | None = None,
        base_url: str = KITE_BASE_URL,
        transport: Any | None = None,
        opener: Any | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] | None = None,
        monotonic: Callable[[], float] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = 3,
        backoff_base_seconds: float = 0.5,
        rate_limit: bool = True,
        cache_dir: str | Path | None = None,
        state_dir: str | Path | None = None,
        instrument_ttl_hours: int = DEFAULT_INSTRUMENT_TTL_HOURS,
        refresh_hour_ist: int = DEFAULT_REFRESH_HOUR_IST,
        logger: Any | None = None,
        token_refresher: Callable[[], str] | None = None,
    ) -> None:
        self._api_key = api_key or ""
        # api_secret is accepted for constructor compatibility; quotes and
        # history need only the key and access token.  The login job owns it.
        self._access_token = access_token or ""
        # One bounded auto-refresh per client instance.  The flag is set BEFORE
        # calling the callback, so a failing refresh can never loop or hammer
        # the Zerodha account.
        self._token_refresher = token_refresher
        self._token_refreshed = False
        self.base_url = base_url.rstrip("/")
        self._transport = transport or UrllibTransport(opener)
        self._clock = clock or utc_now
        self._sleep = sleep or time.sleep
        self._monotonic = monotonic or time.monotonic
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self.backoff_base_seconds = max(0.0, float(backoff_base_seconds))
        self.cache_dir = Path(cache_dir).expanduser() if cache_dir is not None else Path("var/cache")
        self.state_dir = Path(state_dir).expanduser() if state_dir is not None else Path("var/state")
        self.instrument_ttl_hours = instrument_ttl_hours
        self.refresh_hour_ist = refresh_hour_ist
        self._logger = logger
        self._history_limiter = RateLimiter(
            1.0 / 3.0,
            clock=self._monotonic,
            sleep=self._sleep,
            enabled=rate_limit,
        )
        self._quote_limiter = RateLimiter(
            1.0,
            clock=self._monotonic,
            sleep=self._sleep,
            enabled=rate_limit,
        )
        self._dump_limiter = RateLimiter(
            0.1,
            clock=self._monotonic,
            sleep=self._sleep,
            enabled=rate_limit,
        )

    def __repr__(self) -> str:
        return f"KiteClient(base_url={self.base_url!r}, credentials=<redacted>)"

    @property
    def token_refresher(self) -> Callable[[], str] | None:
        """The bounded 403 auto-refresh callback, or ``None`` when not wired."""

        return self._token_refresher

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        **kwargs: Any,
    ) -> KiteClient:
        """Build from ``KITE_API_KEY`` / ``KITE_ACCESS_TOKEN``.

        Missing values are not an error here; quote/history calls raise
        :class:`KiteAuthError` before making a request, while the public dump
        still works without credentials.  Values are never logged.
        """

        values = os.environ if env is None else env
        if env is None:
            values = Secrets()
        return cls(
            api_key=(values.get("KITE_API_KEY") or "").strip() or None,
            access_token=(values.get("KITE_ACCESS_TOKEN") or "").strip() or None,
            **kwargs,
        )

    # -- basics ---------------------------------------------------------

    def now(self) -> datetime:
        return ensure_utc(self._clock(), field="KiteClient.clock")

    def _headers(self, *, auth: bool, accept: str = "application/json") -> dict[str, str]:
        headers = {
            "X-Kite-Version": "3",
            "Accept": accept,
            "User-Agent": _USER_AGENT,
        }
        if auth:
            if not self._api_key or not self._access_token:
                raise KiteAuthError(
                    "KITE_API_KEY and KITE_ACCESS_TOKEN are required for Kite quotes and history"
                )
            headers["Authorization"] = f"token {self._api_key}:{self._access_token}"
        return headers

    def _backoff(self, retry_index: int) -> float:
        return self.backoff_base_seconds * (2**retry_index)

    def _send_with_retries(
        self,
        request: HttpRequest,
        *,
        limiter: RateLimiter | None,
        accept_statuses: frozenset[int] = frozenset(),
        label: str = "",
    ) -> HttpResponse:
        """Send one request, retrying only 5xx, 429 and network failures."""

        retries = 0
        while True:
            if limiter is not None:
                limiter.acquire()
            try:
                response = self._transport.send(request, timeout=self.timeout)
            except (TransportError, URLError, TimeoutError, OSError) as exc:
                if retries < self.max_retries:
                    self._sleep(self._backoff(retries))
                    retries += 1
                    continue
                raise Unreachable(
                    _redact_secret(
                        f"{label or request.url}: network failure after {retries} retries "
                        f"({type(exc).__name__}: {exc})"
                    )
                ) from exc

            status = int(response.status)
            if 200 <= status < 300 or status in accept_statuses:
                return response
            if status in (401, 403):
                message = _kite_error_message(response)
                error_type = _kite_error_type(response)
                detail = f"{label or request.url}: HTTP {status} - access token rejected; rerun the Kite login job"
                if message:
                    detail += f" ({message})"
                raise (
                    TokenException
                    if status == 403 and _is_token_exception(error_type, message)
                    else TokenExpired
                )(
                    _redact_secret(detail),
                    status_code=status,
                    kite_message=message,
                    error_type=error_type,
                )
            if status == 429:
                retry_after = parse_retry_after(response.header("Retry-After"))
                if retry_after is not None and retry_after > MAX_RETRY_AFTER_SECONDS:
                    raise RateLimited(
                        f"{label or request.url}: HTTP 429 - Retry-After {retry_after:.0f}s "
                        f"exceeds the {MAX_RETRY_AFTER_SECONDS:.0f}s cap",
                        retry_after=retry_after,
                    )
                if retries < self.max_retries:
                    self._sleep(retry_after if retry_after is not None else self._backoff(retries))
                    retries += 1
                    continue
                raise RateLimited(
                    f"{label or request.url}: HTTP 429 after {retries} retries",
                    retry_after=retry_after,
                )
            message = _kite_error_message(response)
            if 500 <= status < 600:
                if retries < self.max_retries:
                    self._sleep(self._backoff(retries))
                    retries += 1
                    continue
                raise KiteAPIError(
                    _redact_secret(
                        f"{label or request.url}: HTTP {status}"
                        + (f" - {message}" if message else "")
                    ),
                    status_code=status,
                    kite_message=message,
                )
            raise KiteAPIError(
                _redact_secret(
                    f"{label or request.url}: HTTP {status}"
                    + (f" - {message}" if message else "")
                ),
                status_code=status,
                kite_message=message,
            )

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Sequence[tuple[str, str]] | None = None,
        auth: bool = False,
        accept: str = "application/json",
        limiter: RateLimiter | None = None,
        accept_statuses: frozenset[int] = frozenset(),
        rate_limited: bool = True,
    ) -> HttpResponse:
        url = f"{self.base_url}{path}"
        if params:
            query = urlencode(list(params), doseq=True)
            if query:
                url = f"{url}?{query}"
        request = HttpRequest(method=method, url=url, headers=self._headers(auth=auth, accept=accept))
        try:
            return self._send_with_retries(
                request,
                limiter=limiter if rate_limited else None,
                accept_statuses=accept_statuses,
                label=path,
            )
        except TokenExpired as exc:
            # Only an authenticated 403 (expired session) is refreshable; a
            # 401 is a bad API key and every other error must pass through.
            if not auth or exc.status_code != 403:
                raise
            if not self._refresh_token():
                raise
            retry_request = HttpRequest(
                method=method,
                url=url,
                headers=self._headers(auth=auth, accept=accept),
            )
            return self._send_with_retries(
                retry_request,
                limiter=limiter if rate_limited else None,
                accept_statuses=accept_statuses,
                label=path,
            )

    def _refresh_token(self) -> bool:
        """Run the single permitted refresh; return True to retry once.

        ``_token_refreshed`` is set before the callback runs, so a callback
        that raises (or a retry that fails again) can never trigger a second
        attempt.  Callback output is treated as a secret and never logged.
        """

        if self._token_refresher is None or self._token_refreshed:
            return False
        self._token_refreshed = True
        try:
            token = self._token_refresher()
        except Exception as exc:  # noqa: BLE001 - report, then raise the original
            self._warning(
                "Kite token auto-refresh failed (%s); rerun the Kite login job",
                type(exc).__name__,
            )
            return False
        token = str(token or "").strip()
        if not token:
            self._warning(
                "Kite token auto-refresh returned no token; rerun the Kite login job"
            )
            return False
        self._access_token = token
        os.environ["KITE_ACCESS_TOKEN"] = token
        self._info(
            "Kite access token refreshed after HTTP 403; retrying the request once "
            "(token not logged)"
        )
        return True

    def _json(
        self,
        method: str,
        path: str,
        *,
        params: Sequence[tuple[str, str]] | None = None,
        auth: bool = False,
        limiter: RateLimiter | None = None,
    ) -> Mapping[str, Any]:
        response = self._request(
            method,
            path,
            params=params,
            auth=auth,
            limiter=limiter,
        )
        payload = response.json()
        if not isinstance(payload, Mapping):
            raise KiteProtocolError(f"{path}: JSON response is not an object")
        return payload

    # -- instrument dump ------------------------------------------------

    def _dump_paths(self, exchange: str | None) -> tuple[Path, Path]:
        suffix = exchange.upper() if exchange else "all"
        csv_path = self.cache_dir / f"kite_instruments_{suffix}.csv"
        return csv_path, csv_path.with_suffix(".meta.json")

    @staticmethod
    def _read_meta(meta_path: Path) -> dict[str, Any]:
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _cache_fetched_at(self, csv_path: Path, meta: Mapping[str, Any]) -> datetime | None:
        raw = meta.get("fetched_utc")
        if isinstance(raw, str) and raw:
            try:
                return parse_utc(raw)
            except ValueError:
                pass
        try:
            return datetime.fromtimestamp(csv_path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            return None

    def _cache_is_fresh(self, fetched_at: datetime | None, now: datetime) -> bool:
        if fetched_at is None:
            return False
        age_hours = (now - fetched_at).total_seconds() / 3600.0
        if age_hours > self.instrument_ttl_hours or age_hours < -1.0:
            return False
        local = to_ist(now)
        boundary_local = local.replace(
            hour=self.refresh_hour_ist, minute=0, second=0, microsecond=0
        )
        if local < boundary_local:
            boundary_local -= timedelta(days=1)
        boundary = boundary_local.astimezone(timezone.utc)
        return fetched_at >= boundary

    def _load_cached_dump(
        self,
        exchange: str | None,
        *,
        now: datetime,
        source: str,
        warning: str | None = None,
    ) -> InstrumentDump:
        csv_path, meta_path = self._dump_paths(exchange)
        meta = self._read_meta(meta_path)
        data = csv_path.read_bytes()
        instruments = parse_instruments_csv(data)
        return InstrumentDump(
            instruments=tuple(instruments),
            source=source,
            path=csv_path,
            etag=meta.get("etag"),
            fetched_utc=self._cache_fetched_at(csv_path, meta),
            warning=warning,
        )

    def fetch_instruments(
        self,
        exchange: str | None = MCX,
        *,
        force: bool = False,
        allow_stale_cache: bool = True,
        cache_only: bool = False,
        now: datetime | None = None,
    ) -> InstrumentDump:
        """Download (or reuse) the daily dump.

        Freshness is "fetched after the most recent 08:00 IST boundary and no
        older than ``instrument_ttl_hours``".  ``If-None-Match`` produces 304
        and the cached CSV is reused.  If the host's network is down, a cache
        no older than 48 hours is used with an explicit warning; older than
        that, the network error is raised so the caller can report a real
        outage rather than silently trading on week-old contracts.
        """

        instant = ensure_utc(now) if now is not None else self.now()
        csv_path, meta_path = self._dump_paths(exchange)
        meta = self._read_meta(meta_path)
        cache_exists = csv_path.is_file()
        fetched_at = self._cache_fetched_at(csv_path, meta) if cache_exists else None

        if cache_only:
            if not cache_exists:
                raise KiteError(
                    f"offline mode: no cached instrument dump at {csv_path}; run --check-kite once with network"
                )
            warning = None
            if not self._cache_is_fresh(fetched_at, instant):
                age_text = (
                    f"{(instant - fetched_at).total_seconds() / 3600.0:.1f}h"
                    if fetched_at
                    else "unknown age"
                )
                warning = f"offline mode: using a cache of {age_text}"
            return self._load_cached_dump(exchange, now=instant, source="cache", warning=warning)

        if cache_exists and not force and self._cache_is_fresh(fetched_at, instant):
            try:
                return self._load_cached_dump(exchange, now=instant, source="cache")
            except KiteParseError:
                # A corrupt cache must not pin the process forever; fall
                # through to a full network refresh (no If-None-Match).
                meta = {}
                etag = None

        path = "/instruments" if exchange is None else f"/instruments/{exchange.upper()}"
        accept = "text/csv"
        headers = self._headers(auth=False, accept=accept)
        etag = meta.get("etag") if isinstance(meta.get("etag"), str) else None
        if etag and cache_exists:
            headers["If-None-Match"] = etag
        request = HttpRequest(method="GET", url=f"{self.base_url}{path}", headers=headers)
        try:
            response = self._send_with_retries(
                request,
                limiter=self._dump_limiter,
                accept_statuses=frozenset({304}),
                label=path,
            )
            status = int(response.status)
            if status == 304:
                if not cache_exists:
                    raise KiteProtocolError(
                        f"{path}: got 304 but no cached dump exists at {csv_path}"
                    )
                meta["content_fetched_utc"] = meta.get("fetched_utc")
                meta["fetched_utc"] = to_utc_iso(instant)
                meta["checked_utc"] = to_utc_iso(instant)
                try:
                    _atomic_write(meta_path, json.dumps(meta, indent=2, sort_keys=True).encode("utf-8"))
                except OSError:
                    pass
                return self._load_cached_dump(exchange, now=instant, source="cache")
            if status in (401, 403):
                raise TokenExpired(f"{path}: HTTP {status}")
            if status == 429:
                retry_after = parse_retry_after(response.header("Retry-After"))
                raise RateLimited(f"{path}: HTTP 429", retry_after=retry_after)
            if not 200 <= status < 300:
                raise KiteAPIError(
                    f"{path}: HTTP {status}" + (f" - {_kite_error_message(response)}" if _kite_error_message(response) else ""),
                    status_code=status,
                )
            instruments = parse_instruments_csv(response.body)
        except (Unreachable, KiteAPIError, RateLimited, TokenExpired, TransportError, OSError) as exc:
            if cache_exists and allow_stale_cache and fetched_at is not None:
                age_hours = (instant - fetched_at).total_seconds() / 3600.0
                if age_hours <= MAX_STALE_CACHE_HOURS:
                    return self._load_cached_dump(
                        exchange,
                        now=instant,
                        source="stale_cache",
                        warning=(
                            f"instrument dump refresh failed ({type(exc).__name__}); "
                            f"using cache from {to_utc_iso(fetched_at)}"
                        ),
                    )
            if isinstance(exc, (Unreachable, KiteAPIError, RateLimited, TokenExpired)):
                raise
            raise Unreachable(f"{path}: {exc}") from exc

        csv_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(csv_path, response.body)
        new_meta = {
            "etag": response.header("ETag"),
            "fetched_utc": to_utc_iso(instant),
            "url": f"{self.base_url}{path}",
            "exchange": exchange or "all",
            "rows": len(instruments),
        }
        _atomic_write(meta_path, json.dumps(new_meta, indent=2, sort_keys=True).encode("utf-8"))
        return InstrumentDump(
            instruments=tuple(instruments),
            source="network",
            path=csv_path,
            etag=new_meta["etag"],
            fetched_utc=instant,
        )

    def all_instruments(self, **kwargs: Any) -> InstrumentDump:
        return self.fetch_instruments(None, **kwargs)

    # -- historical -----------------------------------------------------

    def historical(
        self,
        instrument_token: int | str,
        from_utc: datetime,
        to_utc: datetime,
        interval: str = "5minute",
        *,
        oi: bool = False,
    ) -> list[KiteCandle]:
        """Fetch candles, chunking requests at 30 calendar days.

        ``from_utc``/``to_utc`` are inclusive UTC bounds.  Kite's query wants
        IST clock strings, so each chunk boundary is converted to IST before
        formatting.  Overlapping duplicate candles at a chunk seam are
        de-duplicated by timestamp.
        """

        if interval not in SUPPORTED_INTERVALS:
            raise ValueError(f"unsupported interval {interval!r}; expected one of {', '.join(SUPPORTED_INTERVALS)}")
        start = ensure_utc(from_utc, field="historical.from_utc")
        end = ensure_utc(to_utc, field="historical.to_utc")
        if end < start:
            raise ValueError("historical end_utc must be on or after from_utc")
        if start == end:
            return []

        chunk = timedelta(days=HISTORY_CHUNK_DAYS if interval != "day" else 365)
        merged: dict[datetime, KiteCandle] = {}
        cursor = start
        while cursor < end:
            chunk_end = min(cursor + chunk, end)
            params: list[tuple[str, str]] = [
                ("from", _kite_ist_query_time(cursor)),
                ("to", _kite_ist_query_time(chunk_end)),
            ]
            if oi:
                params.append(("oi", "1"))
            payload = self._json(
                "GET",
                f"/instruments/historical/{instrument_token}/{interval}",
                params=params,
                auth=True,
                limiter=self._history_limiter,
            )
            for candle in parse_candles(payload, token=instrument_token, interval=interval):
                if start <= candle.ts_utc <= end:
                    merged[candle.ts_utc] = candle
            cursor = chunk_end
        return [merged[key] for key in sorted(merged)]

    # -- quotes ---------------------------------------------------------

    def ltp(self, keys: Sequence[str]) -> dict[str, Quote]:
        """One ``/quote/ltp`` call.  Missing keys are absent, never invented."""

        clean = [str(key).strip() for key in keys if str(key).strip()]
        if not clean:
            return {}
        if len(clean) > 1000:
            raise ValueError("Kite /quote/ltp accepts at most 1000 instruments per call")
        params = [("i", key) for key in clean]
        payload = self._json(
            "GET",
            "/quote/ltp",
            params=params,
            auth=True,
            limiter=self._quote_limiter,
        )
        return parse_quote_payload(payload, endpoint="/quote/ltp")

    def quote(self, keys: Sequence[str]) -> dict[str, Quote]:
        """One ``/quote`` call, used only when volume/OI is needed for a roll."""

        clean = [str(key).strip() for key in keys if str(key).strip()]
        if not clean:
            return {}
        if len(clean) > 500:
            raise ValueError("Kite /quote accepts at most 500 instruments per call")
        params = [("i", key) for key in clean]
        payload = self._json(
            "GET",
            "/quote",
            params=params,
            auth=True,
            limiter=self._quote_limiter,
        )
        return parse_quote_payload(payload, endpoint="/quote")

    def profile(self) -> Mapping[str, Any]:
        """GET /user/profile; 403 is TokenExpired and means the daily token died."""

        return self._json("GET", "/user/profile", auth=True, limiter=self._quote_limiter)

    def quote_usdinr(self, *, now: datetime | None = None) -> Tick | None:
        """Front USD/INR future from the CDS segment, or ``None`` on any failure.

        There is no FX spot on Kite; the future is the series.  This is context
        for the analyst, never a trigger input, so failure is deliberately
        non-fatal.
        """

        instant = ensure_utc(now) if now is not None else self.now()
        try:
            dump = self.all_instruments(now=instant)
            today = to_ist(instant).date()
            contract = select_usdinr_contract(dump.instruments, today=today)
            if contract is None:
                return None
            quotes = self.ltp([contract.key])
            quote = quotes.get(contract.key)
            if quote is None:
                return None
            return Tick(
                instrument="usdinr",
                ts_utc=quote.timestamp_utc or instant,
                price=quote.last_price,
                source=f"kite:{contract.tradingsymbol}",
            )
        except Exception:  # noqa: BLE001 - context data is optional by contract
            return None

    # -- front-month resolution ----------------------------------------

    def resolve_contracts(
        self,
        instruments_config: Mapping[str, InstrumentConfig] | Sequence[InstrumentConfig],
        *,
        now: datetime | None = None,
        dump: InstrumentDump | None = None,
        include_volume: bool = True,
        state_path: str | Path | None = None,
    ) -> dict[str, FrontMonthResolution]:
        """Resolve and persist the front month for each configured instrument.

        One optional ``/quote`` call fetches volume for every front/next pair;
        a volume failure is non-fatal (the expiry rule still works).  Roll
        state is written atomically to ``state_path`` (default
        ``var/state/front_month.json``).
        """

        instant = ensure_utc(now) if now is not None else self.now()
        today = to_ist(instant).date()
        dump = dump or self.fetch_instruments(now=instant)
        configs = (
            list(instruments_config.values())
            if isinstance(instruments_config, Mapping)
            else list(instruments_config)
        )
        by_slug: dict[str, tuple[str, list[Instrument]]] = {}
        errors: dict[str, str] = {}
        for cfg in configs:
            if not getattr(cfg, "enabled", True):
                continue
            try:
                underlying = underlying_for(cfg)
            except KiteError as exc:
                errors[getattr(cfg, "name", "?")] = str(exc)
                continue
            chain = filter_contracts(dump.instruments, underlying, today=today)
            by_slug[cfg.name] = (underlying, chain)
            if not chain:
                errors[cfg.name] = f"no live {underlying} FUT contract in the {dump.source} dump"

        state_file = Path(state_path) if state_path is not None else self.state_dir / "front_month.json"
        state = load_roll_state(state_file)

        volume_pairs: dict[str, tuple[float, float]] = {}
        if include_volume:
            keys: list[str] = []
            volume_keys: dict[str, tuple[str, str | None]] = {}
            for slug, (_, chain) in by_slug.items():
                if not chain:
                    continue
                entry = state.get("instruments", {}).get(slug, {}) if isinstance(state.get("instruments"), dict) else {}
                current_token = entry.get("front_token") if entry else None
                active_index = next(
                    (
                        index
                        for index, contract in enumerate(chain)
                        if isinstance(current_token, int) and contract.instrument_token == current_token
                    ),
                    0,
                )
                active = chain[active_index]
                following = chain[active_index + 1] if active_index + 1 < len(chain) else None
                volume_keys[slug] = (active.key, following.key if following else None)
                for key in (active.key, following.key if following else None):
                    if key and key not in keys:
                        keys.append(key)
            if keys:
                try:
                    quotes = self.quote(keys)
                    for slug, (front_key, next_key) in volume_keys.items():
                        if next_key is None:
                            continue
                        front_quote = quotes.get(front_key)
                        next_quote = quotes.get(next_key)
                        if front_quote is not None and next_quote is not None:
                            volume_pairs[slug] = (front_quote.volume, next_quote.volume)
                except KiteError as exc:
                    self._debug("volume quote unavailable for roll rule: %s", type(exc).__name__)

        results: dict[str, FrontMonthResolution] = {}
        for slug, (underlying, chain) in by_slug.items():
            entry = state.get("instruments", {}).get(slug, {}) if isinstance(state.get("instruments"), dict) else {}
            current_token = entry.get("front_token") if entry else None
            front_volume, next_volume = volume_pairs.get(slug, (None, None))
            if chain:
                decision = decide_front_month(
                    chain,
                    today,
                    current_token=current_token if isinstance(current_token, int) else None,
                    front_volume=front_volume,
                    next_volume=next_volume,
                    volume_streak=int(entry.get("volume_streak") or 0) if entry else 0,
                )
                update_roll_state(state, slug, decision, now=instant)
                results[slug] = FrontMonthResolution(
                    instrument=slug,
                    underlying=underlying,
                    front=decision.front,
                    next=decision.next,
                    decision=decision,
                    dump_source=dump.source,
                )
            else:
                results[slug] = FrontMonthResolution(
                    instrument=slug,
                    underlying=underlying,
                    front=None,
                    next=None,
                    decision=None,
                    dump_source=dump.source,
                    error=errors.get(slug, "no contract"),
                )
        for slug, message in errors.items():
            if slug not in results:
                results[slug] = FrontMonthResolution(
                    instrument=slug,
                    underlying=DEFAULT_UNDERLYINGS.get(slug, ""),
                    front=None,
                    next=None,
                    decision=None,
                    dump_source=dump.source,
                    error=message,
                )
        try:
            save_roll_state(state_file, state)
        except OSError as exc:
            self._debug("could not persist roll state %s: %s", state_file, exc)
        return results

    def _debug(self, message: str, *args: Any) -> None:
        self._log("debug", message, *args)

    def _info(self, message: str, *args: Any) -> None:
        self._log("info", message, *args)

    def _warning(self, message: str, *args: Any) -> None:
        self._log("warning", message, *args)

    def _log(self, level: str, message: str, *args: Any) -> None:
        """Log through the injected logger; never let logging break a poll."""

        if self._logger is None:
            return
        try:
            getattr(self._logger, level)(_redact_secret(message), *args)
        except Exception:  # noqa: BLE001 - logging must not break a poll
            pass


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _kite_error_message(response: HttpResponse) -> str:
    """Best-effort message from a Kite error body, truncated and secret-free."""

    try:
        payload = response.json()
    except KiteProtocolError:
        body = response.body.decode("utf-8", errors="replace").strip()
        return body[:300]
    if isinstance(payload, Mapping):
        message = payload.get("message") or payload.get("error_type") or ""
        return str(message)[:300]
    return ""


def _kite_error_type(response: HttpResponse) -> str:
    """Return the JSON ``error_type`` field (for example ``TokenException``)."""

    try:
        payload = response.json()
    except KiteProtocolError:
        return ""
    if isinstance(payload, Mapping):
        return str(payload.get("error_type") or "").strip()
    return ""


def _is_token_exception(error_type: str, message: str) -> bool:
    """True for Kite's documented expired-session error.

    The JSON field is authoritative; the message fallback covers proxies or
    older Kite responses that only mention ``TokenException`` in text.
    """

    return error_type == "TokenException" or "TokenException" in (message or "")


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def interval_name(interval_minutes: int) -> str:
    """Map a minutes-per-bar integer to Kite's interval token."""

    mapping = {
        1: "minute",
        3: "3minute",
        5: "5minute",
        10: "10minute",
        15: "15minute",
        30: "30minute",
        60: "60minute",
    }
    try:
        return mapping[int(interval_minutes)]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            f"unsupported bar interval {interval_minutes!r}; expected one of {sorted(mapping)}"
        ) from exc


__all__ = [
    "CDS",
    "DEFAULT_INSTRUMENT_TTL_HOURS",
    "DEFAULT_REFRESH_HOUR_IST",
    "DEFAULT_UNDERLYINGS",
    "FrontMonthResolution",
    "HISTORY_CHUNK_DAYS",
    "HttpRequest",
    "HttpResponse",
    "Instrument",
    "InstrumentDump",
    "InstrumentNotFound",
    "KITE_BASE_URL",
    "KiteAPIError",
    "KiteAuthError",
    "KiteCandle",
    "KiteClient",
    "KiteConfigError",
    "KiteError",
    "KiteParseError",
    "KiteProtocolError",
    "MAX_STALE_CACHE_HOURS",
    "MCX",
    "Quote",
    "RateLimited",
    "RollDecision",
    "SUPPORTED_INTERVALS",
    "TokenException",
    "TokenExpired",
    "TransportError",
    "Unreachable",
    "UrllibTransport",
    "decide_front_month",
    "filter_contracts",
    "front_month_contract",
    "interval_name",
    "load_roll_state",
    "parse_candles",
    "parse_instruments_csv",
    "parse_kite_timestamp",
    "parse_quote_payload",
    "parse_retry_after",
    "save_roll_state",
    "select_usdinr_contract",
    "underlying_for",
    "update_roll_state",
]
