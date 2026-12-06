"""Structured-data selection for the context pack.

Only series with an explicit relevance mapping are admitted.  A series that
does not match the map is omitted rather than guessed at, and a configured
series with no rows is never invented.

Relevance map
-------------
=============  ===========================================================
Series/source  Instruments
=============  ===========================================================
EIA, series    ``crude`` (``source = eia``, ``eia_*``, or a crude/WTI/Brent
               series name)
``comex_*``    the named metal (gold, silver or copper)
``lme_copper*`` ``copper``
``cot_<i>*``   ``<i>`` when it is a configured instrument (gold, silver,
               copper, crude)
FRED / FOMC    ``gold`` and ``silver`` directly, every other configured
               instrument indirectly
``usd_inr*``   every instrument (the spec calls out USD/INR explicitly)
anything else  excluded
=============  ===========================================================

For each relevant series the newest observation by ``as_of_utc`` is returned,
plus the arithmetic change from the previous *distinct* observation time.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable

from ..timeutil import parse_utc
from ._util import ALL_INSTRUMENTS

# The four commodity slugs are part of the product spec.  They are included in
# the COT instrument vocabulary even when a reduced test config names only some
# of them, so ``cot_silver_net`` still maps to silver.
KNOWN_INSTRUMENTS: tuple[str, ...] = ("gold", "silver", "copper", "crude")
_METALS = ("gold", "silver", "copper")
_CRUDE_TOKENS = frozenset({"crude", "wti", "brent"})


@dataclass(frozen=True, slots=True)
class DataPoint:
    """One latest observation and its change, ready for a D id."""

    series: str
    value: float
    change: float | None
    as_of_utc: datetime
    published_utc: datetime | None
    unit: str
    source: str
    instruments: frozenset[str]

    @property
    def is_direct(self) -> bool:
        """True when the map names an instrument explicitly, not via '*'."""

        return bool(self.instruments) and ALL_INSTRUMENTS not in self.instruments


@dataclass(frozen=True, slots=True)
class _RawObservation:
    id: int
    series: str
    as_of_utc: datetime
    published_utc: datetime | None
    value: float
    unit: str
    source: str


def _normalise(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (value or "").casefold()).strip("_")


def series_instruments(
    series: str,
    source: str = "",
    *,
    instruments: Iterable[str] = (),
) -> frozenset[str]:
    """Return the instrument slugs a series is relevant to.

    An empty result means "unknown"; callers must exclude it.  ``ALL_INSTRUMENTS``
    in the result means all instruments indirectly.
    """

    name = _normalise(series)
    src = _normalise(source)
    vocabulary = {item.casefold() for item in instruments}
    vocabulary.update(KNOWN_INSTRUMENTS)

    if not name:
        return frozenset()

    # USD/INR: MCX prices are quoted in rupees, so a dollar move is a
    # legitimate part of every commodity move (SPEC "Price source").
    if name == "usd_inr" or name.startswith("usd_inr_"):
        return frozenset({ALL_INSTRUMENTS})

    # EIA weekly petroleum data is crude context.  Gasoline and distillate
    # series also arrive under source=eia and belong to the same complex.
    if src == "eia" or src.startswith("eia_") or name.startswith("eia_"):
        return frozenset({"crude"})
    if _CRUDE_TOKENS.intersection(name.split("_")):
        return frozenset({"crude"})

    for metal in _METALS:
        if re.search(rf"(?:^|_)comex_{metal}(?:$|_)", name):
            return frozenset({metal})
    if src in {"cme", "comex"}:
        present = [metal for metal in _METALS if metal in name.split("_")]
        if len(present) == 1:
            return frozenset({present[0]})

    if re.search(r"(?:^|_)lme_copper(?:$|_)", name):
        return frozenset({"copper"})
    if src in {"lme", "lme_com"} and "copper" in name.split("_"):
        return frozenset({"copper"})

    if name.startswith("cot_"):
        remainder = name[4:]
        for instrument in sorted(vocabulary):
            if remainder == instrument or remainder.startswith(f"{instrument}_"):
                return frozenset({instrument})
        return frozenset()

    if (
        src in {"fred", "fomc", "fed"}
        or name.startswith("fred_")
        or name == "fred"
        or name.startswith("fomc")
        or "fomc" in name.split("_")
    ):
        return frozenset({"gold", "silver", ALL_INSTRUMENTS})

    return frozenset()


def _sort_key(point: DataPoint, instrument: str) -> tuple[int, str, datetime]:
    direct = 0 if (instrument.casefold() in point.instruments and point.is_direct) else 1
    return direct, point.series.casefold(), point.as_of_utc


def select_data_points(
    conn: sqlite3.Connection,
    *,
    instrument: str,
    config: Any,
    now: str | datetime | None = None,
) -> tuple[DataPoint, ...]:
    """Latest value and change for every relevant series that has rows."""

    wanted = instrument.strip().casefold()
    configured = tuple(getattr(config, "instruments", {}) or ())
    instant = parse_utc(now, field="data now") if now is not None else None

    rows = conn.execute(
        """
        SELECT id, series, as_of_utc, published_utc, value, unit, source
        FROM observations
        ORDER BY series ASC, as_of_utc DESC, published_utc DESC, id DESC
        """
    ).fetchall()

    grouped: dict[str, list[_RawObservation]] = {}
    for row in rows:
        as_of = parse_utc(row["as_of_utc"], field="observations.as_of_utc")
        if instant is not None and as_of > instant:
            continue
        published = (
            parse_utc(row["published_utc"], field="observations.published_utc")
            if row["published_utc"]
            else None
        )
        raw = _RawObservation(
            id=int(row["id"]),
            series=str(row["series"]),
            as_of_utc=as_of,
            published_utc=published,
            value=float(row["value"]),
            unit=str(row["unit"] or ""),
            source=str(row["source"] or ""),
        )
        grouped.setdefault(raw.series, []).append(raw)

    points: list[DataPoint] = []
    for series, observations in grouped.items():
        observations.sort(
            key=lambda row: (
                row.as_of_utc,
                row.published_utc or datetime.min.replace(year=1970, tzinfo=row.as_of_utc.tzinfo),
                row.id,
            ),
            reverse=True,
        )
        latest = observations[0]
        targets = series_instruments(
            latest.series,
            latest.source,
            instruments=configured,
        )
        if not targets:
            continue
        if wanted not in targets and ALL_INSTRUMENTS not in targets:
            continue

        previous = next(
            (row for row in observations[1:] if row.as_of_utc < latest.as_of_utc),
            None,
        )
        change: float | None = None
        if previous is not None:
            change = latest.value - previous.value
            if change == 0:
                change = 0.0

        points.append(
            DataPoint(
                series=latest.series,
                value=latest.value,
                change=change,
                as_of_utc=latest.as_of_utc,
                published_utc=latest.published_utc,
                unit=latest.unit,
                source=latest.source or "unknown",
                instruments=targets,
            )
        )

    points.sort(key=lambda point: _sort_key(point, wanted))
    return tuple(points)


__all__ = [
    "DataPoint",
    "KNOWN_INSTRUMENTS",
    "select_data_points",
    "series_instruments",
]
