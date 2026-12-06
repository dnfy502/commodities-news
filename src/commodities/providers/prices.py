"""Price provider contracts, the offline CSV replay provider and Kite Connect.

:class:`CsvReplayProvider` is the offline path used by tests and the replay
CLI.  :class:`KiteProvider` is the live path: it resolves MCX front months from
Kite's daily instrument dump, applies the documented roll rule, fetches
5-minute candles and LTP quotes, and clips every bar to the configured session.
The transport, clock and sleeper are injectable, so the live path is testable
without a socket.
"""

from __future__ import annotations

import csv
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable

from ..config import config_root
from ..models import Bar, Tick
from ..secrets import Secrets
from ..timeutil import ensure_utc, parse_utc, resolve_now
from ..prices.kite import (
    DEFAULT_TIMEOUT_SECONDS,
    FrontMonthResolution,
    Instrument,
    KiteAuthError,
    KiteClient,
    interval_name,
)
from ..prices.sessions import is_bar_in_session

_SAFE_INSTRUMENT = re.compile(r"^[a-z][a-z0-9_]*$")
#: The five variables the auto-login flow needs.  ``KITE_ACCESS_TOKEN`` is
#: deliberately absent: the whole point of a refresh is that it is dead.
_AUTOLOGIN_KEYS: tuple[str, ...] = (
    "KITE_USER_ID",
    "KITE_PASSWORD",
    "KITE_TOTP_KEY",
    "KITE_API_KEY",
    "KITE_API_SECRET",
)
_LEGACY_WIRING_MESSAGE = (
    "KiteProvider has no resolved MCX contracts: construct it with config=... "
    "(KiteProvider.from_config) or contracts={slug: Instrument} before calling "
    "data methods.  Bare credentials are not enough to resolve a contract; "
    "this is the phase 2 wiring path."
)


def auto_token_refresher(
    env: Mapping[str, str] | None = None,
) -> Callable[[], str] | None:
    """Build the bounded 403 refresh callback when auto-login creds are present.

    Returns ``None`` unless ``KITE_USER_ID``, ``KITE_PASSWORD``,
    ``KITE_TOTP_KEY``, ``KITE_API_KEY`` and ``KITE_API_SECRET`` are all
    non-empty.  The check uses :class:`commodities.secrets.Secrets`, so only
    known environment names are considered and values are never printed.
    """

    source = os.environ if env is None else env
    secrets = Secrets(environ=source)
    if any(not secrets.get(name).strip() for name in _AUTOLOGIN_KEYS):
        return None
    from ..prices.kite_login import default_token_refresher

    return default_token_refresher(env=source)


class PriceProviderError(RuntimeError):
    """A price source could not supply usable data."""


@runtime_checkable
class PriceProvider(Protocol):
    """Phase 2 contract for live/replayed prices.

    Timestamps are UTC and refer to the opening time of a bar for
    :meth:`bars`, and the observation time for :meth:`latest_ticks`.  Bars are
    returned oldest-first with no gaps invented: session breaks stay absent.
    Implementations must not return a bar outside the requested range.
    """

    name: str

    def latest_ticks(self, instruments: Sequence[str]) -> list[Tick]:
        """Return the most recent tick for each instrument, in input order."""

        ...

    def bars(
        self,
        instrument: str,
        start_utc: datetime | None = None,
        end_utc: datetime | None = None,
        interval_minutes: int = 5,
    ) -> list[Bar]:
        """Return OHLCV bars, oldest first.

        ``start_utc`` and ``end_utc`` are inclusive bounds; ``None`` means the
        provider's full retained range.  ``interval_minutes`` selects the bar
        size and must be supported by the provider.
        """

        ...


class CsvReplayProvider:
    """Fully working offline provider backed by ``<instrument>_5m.csv`` files.

    Fixture format::

        # comments and blank lines are ignored
        ts_utc,open,high,low,close,volume
        2026-11-09T00:00:00Z,60000.0,60010.0,59990.0,60005.0,120

    The files in ``fixtures/prices`` are synthetic and clearly labelled; they
    exist to exercise the trigger rule and CLI without a network.
    """

    name = "csv_replay"

    def __init__(
        self,
        directory: str | Path,
        *,
        files: Mapping[str, str | Path] | None = None,
        source: str = "csv_replay",
        default_interval_minutes: int = 5,
    ) -> None:
        self.directory = Path(directory).expanduser()
        self.files = {name: Path(path).expanduser() for name, path in (files or {}).items()}
        self.source = source
        self.default_interval_minutes = default_interval_minutes

    def _path_for(self, instrument: str, interval_minutes: int) -> Path:
        if not _SAFE_INSTRUMENT.match(instrument):
            raise ValueError(f"invalid instrument name {instrument!r}")
        if instrument in self.files:
            return self.files[instrument]
        return self.directory / f"{instrument}_{interval_minutes}m.csv"

    @staticmethod
    def _read_rows(path: Path) -> list[dict[str, str]]:
        if not path.is_file():
            raise FileNotFoundError(f"price fixture not found: {path}")
        lines = [
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        if not lines:
            raise PriceProviderError(f"price fixture is empty: {path}")
        reader = csv.DictReader(lines)
        required = {"ts_utc", "open", "high", "low", "close"}
        fieldnames = {name.strip() for name in (reader.fieldnames or []) if name}
        missing = required - fieldnames
        if missing:
            raise PriceProviderError(f"{path}: missing CSV column(s): {', '.join(sorted(missing))}")
        return [dict(row) for row in reader]

    def bars(
        self,
        instrument: str,
        start_utc: datetime | None = None,
        end_utc: datetime | None = None,
        interval_minutes: int = 5,
    ) -> list[Bar]:
        path = self._path_for(instrument, interval_minutes)
        start = ensure_utc(start_utc, field="start_utc") if start_utc is not None else None
        end = ensure_utc(end_utc, field="end_utc") if end_utc is not None else None
        if start is not None and end is not None and end < start:
            raise ValueError("end_utc must be after start_utc")

        bars: list[Bar] = []
        previous: datetime | None = None
        for line_number, row in enumerate(self._read_rows(path), start=2):
            try:
                timestamp = parse_utc(row["ts_utc"], field=f"{path}:{line_number} ts_utc")
                bar = Bar(
                    instrument=instrument,
                    ts_utc=timestamp,
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                    volume=float(row.get("volume") or 0.0),
                    source=self.source,
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise PriceProviderError(f"{path}:{line_number}: invalid bar: {exc}") from exc
            if previous is not None and bar.ts_utc <= previous:
                raise PriceProviderError(f"{path}:{line_number}: timestamps must be strictly increasing")
            previous = bar.ts_utc
            if start is not None and bar.ts_utc < start:
                continue
            if end is not None and bar.ts_utc > end:
                continue
            bars.append(bar)
        return bars

    def latest_ticks(self, instruments: Sequence[str]) -> list[Tick]:
        ticks: list[Tick] = []
        for instrument in instruments:
            bars = self.bars(instrument, interval_minutes=self.default_interval_minutes)
            if not bars:
                raise PriceProviderError(f"no bars found for {instrument!r}")
            ticks.append(bars[-1].to_tick())
        return ticks

    def available_instruments(self, interval_minutes: int = 5) -> list[str]:
        """Discover fixture instruments from ``*_<interval>m.csv`` filenames."""

        if not self.directory.is_dir():
            return sorted(self.files)
        suffix = f"_{interval_minutes}m.csv"
        discovered = {
            path.name[: -len(suffix)]
            for path in self.directory.glob(f"*{suffix}")
            if path.is_file()
        }
        return sorted(discovered | set(self.files))


class KiteProvider:
    """Zerodha Kite Connect price provider.

    Resolution
    ----------
    Configured instruments carry a placeholder ``kite_symbol`` (``GOLD_FRONT``).
    The provider maps that to Kite's exact ``name`` column (``GOLD``), reads
    the daily MCX dump and selects the nearest non-expired ``FUT`` contract.
    Matching is exact, so ``GOLDM``, ``GOLDGUINEA``, ``SILVERMIC`` and
    ``CRUDEOILM`` never leak into a series.

    Roll rule
    ---------
    The front month rolls to the next expiry three calendar days before the
    front expires, or after two consecutive polls where next-month volume
    exceeds front-month volume (never more than seven days before expiry).
    The decision and its two-poll streak live in ``var/state/front_month.json``
    as atomic JSON, not in SQLite.

    Returns
    -------
    ``bars()`` returns only the active front contract.  ``bars_by_contract()``
    returns the front and next contract separately, which is what the price
    monitor stores; :mod:`commodities.prices.series` then computes returns per
    contract so a roll cannot create a false jump.

    Credentials are never in ``repr``, exceptions or logs.  Constructing the
    object performs no I/O.  The bare constructor (no config and no contracts)
    cannot resolve a symbol and raises ``NotImplementedError`` from data
    methods; that keeps the foundation contract honest rather than guessing a
    contract name.
    """

    name = "kite"

    def __init__(
        self,
        *,
        api_key: str,
        api_secret: str = "",
        access_token: str,
        base_url: str = "https://api.kite.trade",
        config: Any | None = None,
        client: KiteClient | None = None,
        contracts: Mapping[str, Instrument] | None = None,
        next_contracts: Mapping[str, Instrument] | None = None,
        cache_dir: str | Path | None = None,
        state_dir: str | Path | None = None,
        transport: Any | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] | None = None,
        logger: Any | None = None,
        contract_ttl_seconds: int = 300,
        token_refresher: Callable[[], str] | None = None,
    ) -> None:
        self._api_key = api_key
        # api_secret is accepted for the foundation constructor signature; the
        # daily login job owns it.  Quotes and history use the access token.
        self._access_token = access_token
        self.base_url = base_url.rstrip("/")
        self._config = config
        self._logger = logger
        self._clock = clock
        self._state_dir_override = Path(state_dir).expanduser() if state_dir is not None else None
        self._contract_ttl = timedelta(seconds=max(0, int(contract_ttl_seconds)))
        self._resolved_at: datetime | None = None

        root: Path | None = None
        if config is not None and getattr(config, "config_path", None) is not None:
            root = config_root(config.config_path)
        resolved_cache = Path(cache_dir) if cache_dir is not None else (root / "var/cache" if root else None)
        resolved_state = Path(state_dir) if state_dir is not None else (root / "var/state" if root else None)

        if client is None:
            refresher = token_refresher or auto_token_refresher()
            client = KiteClient(
                api_key=api_key,
                access_token=access_token,
                base_url=self.base_url,
                transport=transport,
                clock=clock,
                sleep=sleep,
                cache_dir=resolved_cache or Path("var/cache"),
                state_dir=resolved_state or Path("var/state"),
                logger=logger,
                token_refresher=refresher,
            )
        self._client = client

        self._fronts: dict[str, FrontMonthResolution] = {}
        if contracts:
            for slug, contract in contracts.items():
                self._fronts[slug] = FrontMonthResolution(
                    instrument=slug,
                    underlying=contract.name,
                    front=contract,
                    next=next_contracts.get(slug) if next_contracts else None,
                    decision=None,
                    dump_source="provided",
                )
        if self._fronts:
            self._resolved_at = self._now()

    # -- construction ---------------------------------------------------

    @classmethod
    def from_config(
        cls,
        config: Any,
        *,
        env: Mapping[str, str] | None = None,
        transport: Any | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] | None = None,
        cache_dir: str | Path | None = None,
        state_dir: str | Path | None = None,
        logger: Any | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> KiteProvider:
        """Build from ``KITE_API_KEY`` and ``KITE_ACCESS_TOKEN``.

        ``KITE_API_SECRET`` is not needed for quotes or history; the login job
        uses it.  A missing key or token raises :class:`KiteAuthError` naming
        only the environment variables, never a value.
        """

        values = os.environ if env is None else env
        api_key = (values.get("KITE_API_KEY") or "").strip()
        access_token = (values.get("KITE_ACCESS_TOKEN") or "").strip()
        missing = [
            name
            for name, value in (("KITE_API_KEY", api_key), ("KITE_ACCESS_TOKEN", access_token))
            if not value
        ]
        if missing:
            raise KiteAuthError(
                "Kite credentials are missing: " + ", ".join(missing) + " (values are never printed)"
            )
        refresher = auto_token_refresher(values)
        client = KiteClient(
            api_key=api_key,
            access_token=access_token,
            transport=transport,
            clock=clock,
            sleep=sleep,
            cache_dir=cache_dir or (config_root(config.config_path) / "var/cache"),
            state_dir=state_dir or (config_root(config.config_path) / "var/state"),
            timeout=timeout,
            logger=logger,
            token_refresher=refresher,
        )
        return cls(
            api_key=api_key,
            access_token=access_token,
            config=config,
            client=client,
            cache_dir=cache_dir,
            state_dir=state_dir,
            clock=clock,
            logger=logger,
            token_refresher=refresher,
        )

    def __repr__(self) -> str:
        return f"KiteProvider(base_url={self.base_url!r}, credentials=<redacted>)"

    @property
    def token_refresher(self) -> Callable[[], str] | None:
        """The client's bounded 403 auto-refresh callback (or ``None``)."""

        return getattr(self._client, "token_refresher", None)

    # -- resolution -----------------------------------------------------

    def _now(self) -> datetime:
        if self._clock is not None:
            return ensure_utc(self._clock(), field="KiteProvider.clock")
        return resolve_now(None)

    def _has_resolver(self) -> bool:
        return self._config is not None or bool(self._fronts)

    def _require_resolver(self) -> None:
        if not self._has_resolver():
            raise NotImplementedError(_LEGACY_WIRING_MESSAGE)

    def refresh_contracts(
        self,
        now: datetime | None = None,
        *,
        include_volume: bool = False,
    ) -> dict[str, FrontMonthResolution]:
        """Resolve front/next contracts and refresh roll state.

        ``include_volume=True`` adds one ``/quote`` call for the roll rule.
        The monitor calls this explicitly once per run; data methods refresh
        lazily with a short TTL so a 4-instrument run does not repeat it.
        """

        self._require_resolver()
        if self._config is None:
            return dict(self._fronts)
        instant = ensure_utc(now) if now is not None else self._now()
        self._fronts = self._client.resolve_contracts(
            self._config.instruments,
            now=instant,
            include_volume=include_volume,
            state_path=self._state_path(),
        )
        self._resolved_at = instant
        return dict(self._fronts)

    def _state_path(self) -> Path:
        if self._state_dir_override is not None:
            return self._state_dir_override / "front_month.json"
        if self._config is None:
            return Path("var/state/front_month.json")
        return config_root(self._config.config_path) / "var/state/front_month.json"

    def _ensure_fronts(self, now: datetime | None = None) -> None:
        if self._config is None:
            return
        instant = ensure_utc(now) if now is not None else self._now()
        if (
            self._fronts
            and self._resolved_at is not None
            and instant - self._resolved_at < self._contract_ttl
        ):
            return
        self.refresh_contracts(instant)

    def _resolution(self, instrument: str, now: datetime | None = None) -> FrontMonthResolution:
        self._require_resolver()
        self._ensure_fronts(now)
        resolution = self._fronts.get(instrument)
        if resolution is None:
            raise PriceProviderError(
                f"instrument {instrument!r} has no resolved Kite contract; configured: "
                + ", ".join(sorted(self._fronts))
            )
        if resolution.front is None:
            raise PriceProviderError(
                f"instrument {instrument!r} ({resolution.underlying}) has no live MCX future: "
                + (resolution.error or "not in the instrument dump")
            )
        return resolution

    # -- provider protocol ---------------------------------------------

    def latest_ticks(self, instruments: Sequence[str]) -> list[Tick]:
        self._require_resolver()
        instant = self._now()
        resolutions = [self._resolution(slug, instant) for slug in instruments]
        keys = [resolution.front.key for resolution in resolutions if resolution.front is not None]
        quotes = self._client.ltp(keys)
        ticks: list[Tick] = []
        missing: list[str] = []
        for slug, resolution in zip(instruments, resolutions):
            contract = resolution.front
            assert contract is not None
            quote = quotes.get(contract.key)
            if quote is None:
                missing.append(f"{slug} ({contract.tradingsymbol})")
                continue
            try:
                tick = Tick(
                    instrument=slug,
                    ts_utc=quote.timestamp_utc or instant,
                    price=quote.last_price,
                    source=f"kite:{contract.tradingsymbol}",
                )
            except ValueError:
                missing.append(f"{slug} ({contract.tradingsymbol}, invalid price)")
                continue
            ticks.append(tick)
        if missing:
            raise PriceProviderError(
                "Kite returned no quote for: " + ", ".join(missing) + " (contract expired or untraded)"
            )
        return ticks

    def bars(
        self,
        instrument: str,
        start_utc: datetime | None = None,
        end_utc: datetime | None = None,
        interval_minutes: int = 5,
    ) -> list[Bar]:
        self._require_resolver()
        resolution = self._resolution(instrument)
        contract = resolution.front
        assert contract is not None
        return self._contract_bars(
            instrument,
            contract,
            start_utc=start_utc,
            end_utc=end_utc,
            interval_minutes=interval_minutes,
        )

    def bars_by_contract(
        self,
        instrument: str,
        start_utc: datetime | None = None,
        end_utc: datetime | None = None,
        interval_minutes: int = 5,
    ) -> dict[str, list[Bar]]:
        """Front and next contract bars, keyed by source.

        The monitor stores both.  The next contract's history exists before
        the roll day, so trigger windows on the new contract are usable as
        soon as it becomes front.
        """

        self._require_resolver()
        resolution = self._resolution(instrument)
        contracts = [resolution.front]
        if resolution.next is not None and resolution.next.instrument_token != (
            resolution.front.instrument_token if resolution.front else None
        ):
            contracts.append(resolution.next)
        grouped: dict[str, list[Bar]] = {}
        for contract in contracts:
            if contract is None:
                continue
            source = f"kite:{contract.tradingsymbol}"
            grouped[source] = self._contract_bars(
                instrument,
                contract,
                start_utc=start_utc,
                end_utc=end_utc,
                interval_minutes=interval_minutes,
            )
        return grouped

    def _contract_bars(
        self,
        instrument: str,
        contract: Instrument,
        *,
        start_utc: datetime | None,
        end_utc: datetime | None,
        interval_minutes: int,
    ) -> list[Bar]:
        instant = self._now()
        end = ensure_utc(end_utc) if end_utc is not None else instant
        start = ensure_utc(start_utc) if start_utc is not None else end - timedelta(days=30)
        if end < start:
            raise ValueError("end_utc must be on or after start_utc")
        candles = self._client.historical(
            contract.instrument_token,
            start,
            end,
            interval_name(interval_minutes),
        )
        source = f"kite:{contract.tradingsymbol}"
        cfg = None
        if self._config is not None:
            cfg = self._config.instruments.get(instrument)
        bars = [candle.to_bar(instrument, source=source) for candle in candles]
        if cfg is not None:
            bars = [bar for bar in bars if is_bar_in_session(bar.ts_utc, cfg)]
        return bars

    def quote_usdinr(self) -> Tick | None:
        """USD/INR future for context; ``None`` on any failure (never raises)."""

        try:
            return self._client.quote_usdinr(now=self._now())
        except Exception:  # noqa: BLE001 - context-only series
            return None


__all__ = [
    "CsvReplayProvider",
    "KiteProvider",
    "PriceProvider",
    "PriceProviderError",
    "auto_token_refresher",
]
