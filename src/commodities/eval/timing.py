"""Timing analysis: was the evidence published before or after the move?

For every analysis in the reporting window, the analyst's cited ids are
resolved against the stored context pack.  A headline item contributes its
``pub_utc``; a structured data point its ``as_of_utc``; an event its
``time_utc``.  Each source is classified against the trigger window start:

``before``
    published strictly before the move started (a possible cause);
``after``
    published strictly after the move started (a possible consequence);
``unclear``
    an unknown id, a missing timestamp, or no trigger window at all.

The consequence-risk headline number is driver-level: of the drivers whose
citations can be classified, the share that cite at least one post-move
source.  A draft "acknowledges" that risk when its structured ``timing`` field
says ``after`` or ``unclear``, or when its claim/summary explicitly says the
source may be a consequence or that timing is unclear.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from ._util import (
    as_list,
    fetch_all,
    from_iso,
    jsonable,
    percentage,
    resolve_window,
    round_opt,
    safe_json,
    table_names,
)

_ACK_PHRASES = (
    "after the move",
    "after the move started",
    "may be a consequence",
    "may be consequences",
    "timing is unclear",
    "timing was unclear",
    "consequence, not a cause",
    "could be a consequence",
)


@dataclass(frozen=True)
class SourceCheck:
    """One citation resolved against the context pack."""

    cite_id: str
    kind: str  # item | data | event | unknown
    published_utc: datetime | None
    classification: str  # before | after | unclear

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "cite_id": self.cite_id,
                "kind": self.kind,
                "published_utc": self.published_utc,
                "classification": self.classification,
            }
        )


@dataclass(frozen=True)
class DriverTiming:
    analysis_id: int
    rank: int
    cites: tuple[str, ...]
    checks: tuple[SourceCheck, ...]
    declared_timing: str
    has_after_source: bool
    acknowledged: bool

    @property
    def classification(self) -> str:
        if self.has_after_source:
            return "after"
        if any(check.classification == "before" for check in self.checks):
            return "before"
        return "unclear"

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "analysis_id": self.analysis_id,
                "rank": self.rank,
                "cites": list(self.cites),
                "checks": [check.to_dict() for check in self.checks],
                "declared_timing": self.declared_timing,
                "classification": self.classification,
                "has_after_source": self.has_after_source,
                "acknowledged": self.acknowledged,
            }
        )


@dataclass(frozen=True)
class AnalysisTiming:
    analysis_id: int
    instrument: str | None
    window_start_utc: datetime | None
    window_end_utc: datetime | None
    drivers: tuple[DriverTiming, ...]
    unreadable: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "analysis_id": self.analysis_id,
                "instrument": self.instrument,
                "window_start_utc": self.window_start_utc,
                "window_end_utc": self.window_end_utc,
                "drivers": [driver.to_dict() for driver in self.drivers],
                "unreadable": self.unreadable,
                "reason": self.reason,
            }
        )


@dataclass(frozen=True)
class TimingReport:
    window_start_utc: datetime
    window_end_utc: datetime
    analyses: tuple[AnalysisTiming, ...]
    analyses_total: int
    analyses_with_citations: int
    analyses_with_after_source: int
    analyses_without_window: int
    analyses_unreadable: int
    drivers_total: int
    drivers_without_cites: int
    drivers_with_classified_cites: int
    drivers_with_before_source: int
    drivers_with_after_source: int
    drivers_acknowledged: int
    cited_sources_total: int
    before_count: int
    after_count: int
    unclear_count: int
    consequence_risk_pct: float | None
    consequence_risk_all_pct: float | None
    acknowledgement_pct: float | None
    source_consequence_pct: float | None
    warnings: tuple[str, ...] = ()

    @property
    def share_after(self) -> float | None:
        return None if self.consequence_risk_pct is None else self.consequence_risk_pct / 100.0

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "window_start_utc": self.window_start_utc,
                "window_end_utc": self.window_end_utc,
                "analyses_total": self.analyses_total,
                "analyses_with_citations": self.analyses_with_citations,
                "analyses_with_after_source": self.analyses_with_after_source,
                "analyses_without_window": self.analyses_without_window,
                "analyses_unreadable": self.analyses_unreadable,
                "drivers_total": self.drivers_total,
                "drivers_without_cites": self.drivers_without_cites,
                "drivers_with_classified_cites": self.drivers_with_classified_cites,
                "drivers_with_before_source": self.drivers_with_before_source,
                "drivers_with_after_source": self.drivers_with_after_source,
                "drivers_acknowledged": self.drivers_acknowledged,
                "cited_sources_total": self.cited_sources_total,
                "before_count": self.before_count,
                "after_count": self.after_count,
                "unclear_count": self.unclear_count,
                "consequence_risk_pct": round_opt(self.consequence_risk_pct),
                "consequence_risk_all_pct": round_opt(self.consequence_risk_all_pct),
                "share_after": round_opt(self.share_after),
                "acknowledgement_pct": round_opt(self.acknowledgement_pct),
                "source_consequence_pct": round_opt(self.source_consequence_pct),
                "drivers": [
                    driver.to_dict()
                    for analysis in self.analyses
                    for driver in analysis.drivers
                ],
                "analyses": [analysis.to_dict() for analysis in self.analyses],
                "warnings": list(self.warnings),
            }
        )


def _context_refs(context_json: Any) -> dict[str, SourceCheck]:
    """Map every citable id in the pack to its source timestamp."""

    context = safe_json(context_json)
    refs: dict[str, SourceCheck] = {}
    if not isinstance(context, Mapping):
        return refs

    def add(ident: str, kind: str, when: datetime | None) -> None:
        ref = SourceCheck(ident, kind, when, "unclear")
        refs[ident] = ref
        refs.setdefault(ident.casefold(), ref)

    for raw in as_list(context.get("items")):
        if not isinstance(raw, Mapping):
            continue
        ident = str(raw.get("id") or "").strip()
        if not ident:
            continue
        add(ident, "item", from_iso(raw.get("pub_utc")))

    for raw in as_list(context.get("data")):
        if not isinstance(raw, Mapping):
            continue
        ident = str(raw.get("id") or "").strip()
        if not ident:
            continue
        add(ident, "data", from_iso(raw.get("as_of_utc")))

    for raw in as_list(context.get("events")):
        if not isinstance(raw, Mapping):
            continue
        ident = str(raw.get("id") or "").strip()
        if not ident:
            continue
        add(ident, "event", from_iso(raw.get("time_utc")))

    return refs


def _classify(when: datetime | None, window_start: datetime | None) -> str:
    if when is None or window_start is None:
        return "unclear"
    if when < window_start:
        return "before"
    if when > window_start:
        return "after"
    return "unclear"


def _acknowledges_wording(text: str) -> bool:
    lowered = text.casefold()
    return any(phrase in lowered for phrase in _ACK_PHRASES)


def _analyse_one(row, refs: dict[str, SourceCheck]) -> AnalysisTiming:
    analysis_id = int(row["id"])
    instrument, window_start, window_end = resolve_window(
        row["trigger_instrument"],
        row["trigger_start"],
        row["trigger_end"],
        row["context_json"],
    )
    analyst = safe_json(row["analyst_json"])
    if not isinstance(analyst, Mapping):
        return AnalysisTiming(
            analysis_id=analysis_id,
            instrument=instrument,
            window_start_utc=window_start,
            window_end_utc=window_end,
            drivers=(),
            unreadable=True,
            reason="analyst_json is missing or not a JSON object",
        )

    summary = str(analyst.get("summary") or "")
    wording_ack = _acknowledges_wording(summary)
    drivers: list[DriverTiming] = []

    for raw in as_list(analyst.get("drivers")):
        if not isinstance(raw, Mapping):
            continue
        cites_raw = as_list(raw.get("cites"))
        cites = tuple(str(cite).strip() for cite in cites_raw if str(cite).strip())
        try:
            rank = int(raw.get("rank", 0))
        except (TypeError, ValueError):
            rank = 0
        declared = str(raw.get("timing") or "unclear").strip().casefold()
        if declared not in ("before", "after", "unclear"):
            declared = "unclear"

        checks: list[SourceCheck] = []
        for cite in cites:
            ref = refs.get(cite) or refs.get(cite.casefold())
            if ref is None:
                checks.append(SourceCheck(cite, "unknown", None, "unclear"))
            else:
                checks.append(
                    SourceCheck(
                        cite_id=cite,
                        kind=ref.kind,
                        published_utc=ref.published_utc,
                        classification=_classify(ref.published_utc, window_start),
                    )
                )

        has_after = any(check.classification == "after" for check in checks)
        claim = str(raw.get("claim") or "")
        acknowledged = has_after and (
            declared in ("after", "unclear")
            or wording_ack
            or _acknowledges_wording(claim)
        )
        drivers.append(
            DriverTiming(
                analysis_id=analysis_id,
                rank=rank,
                cites=cites,
                checks=tuple(checks),
                declared_timing=declared,
                has_after_source=has_after,
                acknowledged=acknowledged,
            )
        )

    return AnalysisTiming(
        analysis_id=analysis_id,
        instrument=instrument,
        window_start_utc=window_start,
        window_end_utc=window_end,
        drivers=tuple(drivers),
    )


def analyse_timing(
    conn,
    start: datetime | str,
    end: datetime | str,
) -> TimingReport:
    """Build the timing report for analyses created in ``[start, end]``."""

    from ..timeutil import parse_utc

    window_start = parse_utc(start, field="timing start")
    window_end = parse_utc(end, field="timing end")
    if window_end <= window_start:
        raise ValueError("timing end must be after start")

    tables = table_names(conn)
    if "analyses" not in tables:
        return TimingReport(
            window_start_utc=window_start,
            window_end_utc=window_end,
            analyses=(),
            analyses_total=0,
            analyses_with_citations=0,
            analyses_with_after_source=0,
            analyses_without_window=0,
            analyses_unreadable=0,
            drivers_total=0,
            drivers_without_cites=0,
            drivers_with_classified_cites=0,
            drivers_with_before_source=0,
            drivers_with_after_source=0,
            drivers_acknowledged=0,
            cited_sources_total=0,
            before_count=0,
            after_count=0,
            unclear_count=0,
            consequence_risk_pct=None,
            consequence_risk_all_pct=None,
            acknowledgement_pct=None,
            source_consequence_pct=None,
            warnings=("analyses table is missing; timing is unmeasured",),
        )

    trigger_select = (
        "t.instrument AS trigger_instrument, "
        "t.window_start_utc AS trigger_start, "
        "t.window_end_utc AS trigger_end"
        if "triggers" in tables
        else "NULL AS trigger_instrument, NULL AS trigger_start, NULL AS trigger_end"
    )
    trigger_join = "LEFT JOIN triggers t ON t.id = a.trigger_id" if "triggers" in tables else ""
    rows = fetch_all(
        conn,
        f"""
        SELECT a.id, a.trigger_id, a.context_json, a.analyst_json, a.created_at,
               {trigger_select}
        FROM analyses a
        {trigger_join}
        WHERE a.created_at >= ? AND a.created_at <= ?
        ORDER BY a.id
        """,
        (
            window_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            window_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
    )

    analyses: list[AnalysisTiming] = []
    warnings: list[str] = []
    for row in rows:
        refs = _context_refs(row["context_json"])
        analyses.append(_analyse_one(row, refs))

    analyses_total = len(analyses)
    analyses_with_citations = sum(
        1
        for analysis in analyses
        if any(driver.cites for driver in analysis.drivers)
    )
    analyses_with_after = sum(
        1
        for analysis in analyses
        if any(driver.has_after_source for driver in analysis.drivers)
    )
    analyses_without_window = sum(
        1 for analysis in analyses if analysis.window_start_utc is None
    )
    analyses_unreadable = sum(1 for analysis in analyses if analysis.unreadable)

    all_drivers = [driver for analysis in analyses for driver in analysis.drivers]
    drivers_total = len(all_drivers)
    drivers_without_cites = sum(1 for driver in all_drivers if not driver.cites)
    drivers_with_classified = sum(
        1
        for driver in all_drivers
        if any(check.classification in ("before", "after") for check in driver.checks)
    )
    drivers_with_before = sum(
        1
        for driver in all_drivers
        if any(check.classification == "before" for check in driver.checks)
    )
    drivers_with_after = sum(1 for driver in all_drivers if driver.has_after_source)
    drivers_acknowledged = sum(1 for driver in all_drivers if driver.acknowledged)
    checks = [check for driver in all_drivers for check in driver.checks]
    before_count = sum(1 for check in checks if check.classification == "before")
    after_count = sum(1 for check in checks if check.classification == "after")
    unclear_count = sum(1 for check in checks if check.classification == "unclear")

    if analyses_without_window:
        warnings.append(
            f"{analyses_without_window} analysis row(s) had no trigger window; "
            "their citations are classified unclear"
        )
    if analyses_unreadable:
        warnings.append(
            f"{analyses_unreadable} analysis row(s) had unreadable analyst_json"
        )
    if analyses_total == 0:
        warnings.append("no analyses in the window (n=0)")
    elif drivers_with_classified == 0:
        warnings.append("no cited source could be classified against a move start (n=0)")

    return TimingReport(
        window_start_utc=window_start,
        window_end_utc=window_end,
        analyses=tuple(analyses),
        analyses_total=analyses_total,
        analyses_with_citations=analyses_with_citations,
        analyses_with_after_source=analyses_with_after,
        analyses_without_window=analyses_without_window,
        analyses_unreadable=analyses_unreadable,
        drivers_total=drivers_total,
        drivers_without_cites=drivers_without_cites,
        drivers_with_classified_cites=drivers_with_classified,
        drivers_with_before_source=drivers_with_before,
        drivers_with_after_source=drivers_with_after,
        drivers_acknowledged=drivers_acknowledged,
        cited_sources_total=len(checks),
        before_count=before_count,
        after_count=after_count,
        unclear_count=unclear_count,
        consequence_risk_pct=percentage(drivers_with_after, drivers_with_classified),
        consequence_risk_all_pct=percentage(drivers_with_after, drivers_total),
        acknowledgement_pct=percentage(drivers_acknowledged, drivers_with_after),
        source_consequence_pct=percentage(after_count, before_count + after_count),
        warnings=tuple(warnings),
    )


#: Alias for callers that name the section first.
build_timing_report = analyse_timing


__all__ = [
    "AnalysisTiming",
    "DriverTiming",
    "SourceCheck",
    "TimingReport",
    "analyse_timing",
    "build_timing_report",
]
