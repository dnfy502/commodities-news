"""Largest 30-minute price moves and whether an analysis covered them.

Selection rules
---------------
* Only ticks in ``price_ticks`` are read; nothing is written.
* A move is a return over exactly 30 minutes between two ticks from the
  **same source** (same contract).  A roll therefore cannot create a move: the
  two contracts are grouped separately.
* The window must sit inside one trading session.  The default is the MCX
  weekday session from the spec (09:00-23:30 Asia/Kolkata).  Pass a
  ``SessionConfig`` to override it.
* Every internal gap must be at most 10 minutes.  A window with a missing
  bar at each end of a 30-minute span is rejected; one missing 5-minute bar
  (a 10-minute gap) is tolerated.
* Only windows fully inside ``[start, end]`` are considered.
* Overlapping windows of the same instrument are not counted twice.  The
  largest absolute move wins, then the next-largest non-overlapping window.

Coverage
--------
A move is covered when at least one analysis for the same instrument has a
trigger window overlapping the move and a ``verdict`` of ``pass`` or an
optional ``fallback = 1`` column value.  ``pass_only`` is the verified-driver
count the kill criterion uses; pass-or-fallback coverage remains a diagnostic
and is never allowed to pass the verified gate.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable, Sequence

from ..config import SessionConfig
from ..prices.sessions import DEFAULT_SESSION, same_session
from ..timeutil import parse_utc
from ._util import (
    column_names,
    fetch_all,
    from_iso,
    jsonable,
    percentage,
    resolve_window,
    round_opt,
    table_names,
    truthy,
)

#: Number of largest moves the spec asks about.
TOP_MOVES = 10

#: Return window length.
MOVE_MINUTES = 30

#: A window with a longer internal gap is not a usable 30-minute move.
MAX_INTERNAL_GAP_MINUTES = 10

#: Tolerated spacing between ticks in a window (one missing 5-minute bar).
MIN_TICK_GAP_SECONDS = 1


@dataclass(frozen=True)
class Move:
    """One usable 30-minute move, optionally annotated with its coverage."""

    instrument: str
    start_utc: datetime
    end_utc: datetime
    return_pct: float
    source: str
    covered: bool = False
    covered_by: tuple[int, ...] = ()
    coverage: str = ""  # "pass", "fallback" or ""
    pass_only: bool = False

    @property
    def move_pct(self) -> float:
        return self.return_pct

    @property
    def coverage_kind(self) -> str:
        return self.coverage

    @property
    def verified(self) -> bool:
        return self.pass_only

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "instrument": self.instrument,
                "start_utc": self.start_utc,
                "end_utc": self.end_utc,
                "return_pct": round_opt(self.return_pct),
                "source": self.source,
                "covered": self.covered,
                "covered_by": list(self.covered_by),
                "coverage": self.coverage,
                "pass_only": self.pass_only,
            }
        )


@dataclass(frozen=True)
class MovesReport:
    """The ten largest moves plus the coverage numerator and denominator."""

    window_start_utc: datetime
    window_end_utc: datetime
    top: tuple[Move, ...]
    by_instrument: dict[str, tuple[Move, ...]]
    candidate_windows: int
    limit: int
    denominator: int
    covered: int
    pass_only: int
    coverage_pct: float | None
    warnings: tuple[str, ...] = ()

    @property
    def target(self) -> int:
        return TOP_MOVES

    @property
    def top_moves(self) -> tuple[Move, ...]:
        return self.top

    @property
    def numerator(self) -> int:
        return self.covered

    @property
    def coverage_fraction(self) -> float | None:
        return None if self.denominator == 0 else self.covered / self.denominator

    @property
    def verified_drivers(self) -> int:
        return self.pass_only

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "window_start_utc": self.window_start_utc,
                "window_end_utc": self.window_end_utc,
                "target": TOP_MOVES,
                "limit": self.limit,
                "candidate_windows": self.candidate_windows,
                "denominator": self.denominator,
                "numerator": self.covered,
                "covered": self.covered,
                "pass_only": self.pass_only,
                "verified_drivers": self.pass_only,
                "coverage_pct": round_opt(self.coverage_pct),
                "coverage_fraction": round_opt(self.coverage_fraction),
                "top": [move.to_dict() for move in self.top],
                "by_instrument": {
                    name: [move.to_dict() for move in moves]
                    for name, moves in sorted(self.by_instrument.items())
                },
                "warnings": list(self.warnings),
            }
        )


@dataclass(frozen=True)
class _CoverageAnalysis:
    id: int
    instrument: str
    start_utc: datetime
    end_utc: datetime
    kind: str  # "pass" | "fallback"


def _parse_tick_rows(
    conn,
    start: datetime,
    end: datetime,
) -> tuple[dict[tuple[str, str], list[tuple[datetime, float]]], tuple[str, ...]]:
    """Load ticks grouped by ``(instrument, source)``.

    A later row for the same timestamp/source wins (idempotent correction),
    which mirrors ``prices.series.merge_bars``.
    """

    warnings: list[str] = []
    if "price_ticks" not in table_names(conn):
        return {}, ("price_ticks table is missing; moves are unmeasured",)
    rows = fetch_all(
        conn,
        """
        SELECT instrument, ts_utc, price, source
        FROM price_ticks
        WHERE ts_utc >= ? AND ts_utc <= ?
        ORDER BY instrument, source, ts_utc, id
        """,
        (start.strftime("%Y-%m-%dT%H:%M:%SZ"), end.strftime("%Y-%m-%dT%H:%M:%SZ")),
    )
    grouped: dict[tuple[str, str], dict[datetime, float]] = {}
    invalid = 0
    for row in rows:
        instrument = str(row["instrument"]).strip().casefold()
        source = str(row["source"] or "").strip()
        when = from_iso(row["ts_utc"])
        try:
            price = float(row["price"])
        except (TypeError, ValueError):
            price = 0.0
        if not instrument or not source or when is None or price <= 0:
            invalid += 1
            continue
        grouped.setdefault((instrument, source), {})[when] = price

    if invalid:
        warnings.append(f"{invalid} malformed price_ticks row(s) were ignored")

    ordered: dict[tuple[str, str], list[tuple[datetime, float]]] = {}
    for key in sorted(grouped):
        ordered[key] = sorted(grouped[key].items(), key=lambda item: item[0])
    return ordered, tuple(warnings)


def _candidate_moves(
    grouped: dict[tuple[str, str], list[tuple[datetime, float]]],
    *,
    window_start: datetime,
    window_end: datetime,
    session: SessionConfig,
) -> list[Move]:
    """Every valid 30-minute window, before overlap suppression."""

    span = timedelta(minutes=MOVE_MINUTES)
    max_gap = timedelta(minutes=MAX_INTERNAL_GAP_MINUTES)
    candidates: list[Move] = []

    for (instrument, source), ticks in grouped.items():
        by_time = dict(ticks)
        positions = {when: index for index, (when, _) in enumerate(ticks)}
        for end_index in range(len(ticks)):
            end_ts, end_price = ticks[end_index]
            if end_ts > window_end:
                continue
            start_ts = end_ts - span
            if start_ts < window_start:
                continue
            start_index = positions.get(start_ts)
            if start_index is None or start_index >= end_index:
                continue
            start_price = by_time.get(start_ts)
            if start_price is None or start_price <= 0:
                continue

            usable = True
            for earlier, later in zip(ticks[start_index : end_index + 1], ticks[start_index + 1 : end_index + 1]):
                gap = (later[0] - earlier[0]).total_seconds()
                if gap < MIN_TICK_GAP_SECONDS or gap > max_gap.total_seconds():
                    usable = False
                    break
            if not usable:
                continue
            if not same_session(start_ts, end_ts, session):
                continue

            return_pct = (end_price / start_price - 1.0) * 100.0
            if return_pct == 0:
                return_pct = 0.0
            candidates.append(
                Move(
                    instrument=instrument,
                    start_utc=start_ts,
                    end_utc=end_ts,
                    return_pct=float(round(return_pct, 6)),
                    source=source,
                )
            )
    return candidates


def _select_non_overlapping(candidates: Iterable[Move], limit: int) -> list[Move]:
    """Greedy largest-first selection that never double-counts one move."""

    ordered = sorted(
        candidates,
        key=lambda move: (
            -abs(move.return_pct),
            move.end_utc,
            move.start_utc,
            move.instrument,
            move.source,
        ),
    )
    selected: list[Move] = []
    for candidate in ordered:
        if any(
            candidate.instrument == existing.instrument
            and candidate.start_utc < existing.end_utc
            and candidate.end_utc > existing.start_utc
            for existing in selected
        ):
            continue
        selected.append(candidate)
        if len(selected) >= limit:
            break
    return selected


def _coverage_analyses(conn) -> tuple[list[_CoverageAnalysis], tuple[str, ...]]:
    warnings: list[str] = []
    tables = table_names(conn)
    if "analyses" not in tables:
        return [], ("analyses table is missing; move coverage is unmeasured",)
    columns = column_names(conn, "analyses")
    fallback_expr = (
        "COALESCE(a.fallback, 0) AS fallback" if "fallback" in columns else "0 AS fallback"
    )
    trigger_join = "LEFT JOIN triggers t ON t.id = a.trigger_id" if "triggers" in tables else ""
    trigger_select = (
        "t.instrument AS trigger_instrument, "
        "t.window_start_utc AS trigger_start, "
        "t.window_end_utc AS trigger_end"
        if "triggers" in tables
        else "NULL AS trigger_instrument, NULL AS trigger_start, NULL AS trigger_end"
    )
    rows = fetch_all(
        conn,
        f"""
        SELECT a.id, a.context_json, a.verdict, {fallback_expr},
               {trigger_select}
        FROM analyses a
        {trigger_join}
        ORDER BY a.id
        """,
    )
    analyses: list[_CoverageAnalysis] = []
    malformed = 0
    for row in rows:
        instrument, start, end = resolve_window(
            row["trigger_instrument"],
            row["trigger_start"],
            row["trigger_end"],
            row["context_json"],
        )
        if not instrument or start is None or end is None:
            malformed += 1
            continue
        verdict = str(row["verdict"] or "").strip().casefold()
        is_pass = verdict == "pass"
        is_fallback = truthy(row["fallback"])
        if not (is_pass or is_fallback):
            continue
        analyses.append(
            _CoverageAnalysis(
                id=int(row["id"]),
                instrument=instrument,
                start_utc=start,
                end_utc=end,
                kind="pass" if is_pass else "fallback",
            )
        )
    if malformed:
        warnings.append(
            f"{malformed} analysis row(s) had no usable trigger window and were skipped for coverage"
        )
    return analyses, tuple(warnings)


def _annotate(moves: Sequence[Move], analyses: Sequence[_CoverageAnalysis]) -> list[Move]:
    annotated: list[Move] = []
    for move in moves:
        pass_ids: list[int] = []
        fallback_ids: list[int] = []
        for analysis in analyses:
            if analysis.instrument != move.instrument:
                continue
            if not (analysis.start_utc < move.end_utc and analysis.end_utc > move.start_utc):
                continue
            if analysis.kind == "pass":
                pass_ids.append(analysis.id)
            else:
                fallback_ids.append(analysis.id)
        ids = tuple(sorted(set(pass_ids) | set(fallback_ids)))
        kind = "pass" if pass_ids else ("fallback" if fallback_ids else "")
        annotated.append(
            Move(
                instrument=move.instrument,
                start_utc=move.start_utc,
                end_utc=move.end_utc,
                return_pct=move.return_pct,
                source=move.source,
                covered=bool(ids),
                covered_by=ids,
                coverage=kind,
                pass_only=bool(pass_ids),
            )
        )
    return annotated


def find_largest_moves(
    conn,
    start: datetime | str,
    end: datetime | str,
    *,
    limit: int = TOP_MOVES,
    session: SessionConfig | None = None,
) -> list[Move]:
    """Return the ``limit`` largest moves across instruments (no coverage)."""

    window_start = parse_utc(start, field="moves start")
    window_end = parse_utc(end, field="moves end")
    if window_end <= window_start:
        raise ValueError("moves end must be after start")
    if limit <= 0:
        raise ValueError("limit must be positive")
    grouped, _ = _parse_tick_rows(conn, window_start, window_end)
    candidates = _candidate_moves(
        grouped,
        window_start=window_start,
        window_end=window_end,
        session=session or DEFAULT_SESSION,
    )
    return _select_non_overlapping(candidates, limit)


def analyse_moves(
    conn,
    start: datetime | str,
    end: datetime | str,
    *,
    limit: int = TOP_MOVES,
    session: SessionConfig | None = None,
) -> MovesReport:
    """Build the top-10 report with per-instrument lists and coverage."""

    window_start = parse_utc(start, field="moves start")
    window_end = parse_utc(end, field="moves end")
    if window_end <= window_start:
        raise ValueError("moves end must be after start")
    if limit <= 0:
        raise ValueError("limit must be positive")

    grouped, tick_warnings = _parse_tick_rows(conn, window_start, window_end)
    candidates = _candidate_moves(
        grouped,
        window_start=window_start,
        window_end=window_end,
        session=session or DEFAULT_SESSION,
    )
    top = _select_non_overlapping(candidates, limit)

    by_instrument: dict[str, tuple[Move, ...]] = {}
    instruments = sorted({move.instrument for move in candidates})
    for instrument in instruments:
        selected = _select_non_overlapping(
            (move for move in candidates if move.instrument == instrument), limit
        )
        if selected:
            by_instrument[instrument] = tuple(selected)

    analyses, coverage_warnings = _coverage_analyses(conn)
    annotated_top = tuple(_annotate(top, analyses))
    annotated_by_instrument = {
        name: tuple(_annotate(moves, analyses))
        for name, moves in by_instrument.items()
    }

    covered = sum(1 for move in annotated_top if move.covered)
    pass_only = sum(1 for move in annotated_top if move.pass_only)
    denominator = len(annotated_top)
    warnings = list(tick_warnings) + list(coverage_warnings)
    if denominator == 0:
        warnings.append("no usable 30-minute moves in the window (n=0)")
    elif denominator < TOP_MOVES:
        warnings.append(
            f"only {denominator} usable 30-minute move(s) in the window; "
            f"the kill criterion needs {TOP_MOVES}"
        )

    return MovesReport(
        window_start_utc=window_start,
        window_end_utc=window_end,
        top=annotated_top,
        by_instrument=annotated_by_instrument,
        candidate_windows=len(candidates),
        limit=limit,
        denominator=denominator,
        covered=covered,
        pass_only=pass_only,
        coverage_pct=percentage(covered, denominator),
        warnings=tuple(warnings),
    )


#: Convenience aliases used by callers that prefer the verb first.
largest_moves = find_largest_moves
move_coverage = analyse_moves
build_moves_report = analyse_moves


__all__ = [
    "MAX_INTERNAL_GAP_MINUTES",
    "MOVE_MINUTES",
    "Move",
    "MovesReport",
    "TOP_MOVES",
    "analyse_moves",
    "build_moves_report",
    "find_largest_moves",
    "largest_moves",
    "move_coverage",
]
