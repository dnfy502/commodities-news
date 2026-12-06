"""The read-only evaluation report and its three kill criteria.

``build_report`` composes the section reports and answers the spec's questions
from stored data only.  Every metric carries its sample size; a section with
nothing to measure says ``n=0`` and the kill criterion says ``NOT MEASURED`` or
``INCONCLUSIVE`` instead of inventing a pass.

Kill criteria
-------------
1. **Move coverage.** Fewer than 6 of the 10 largest 30-minute moves have a
   verified (``verdict='pass'``) analysis whose trigger window overlaps the
   move -> KILL.  A fallback is an "unclear" alert, so it is reported as a
   diagnostic covered move but cannot satisfy the verified-driver gate.
   Fewer than 10 measurable moves -> INCONCLUSIVE; none -> NOT MEASURED.
2. **Reader value.** More than 30% of feedback responses marked not useful or
   already known -> KILL.  Schema v1 has no feedback table -> NOT MEASURED.
3. **Lateness.** The median first-seen lag of wire feeds is longer than the
   median move-to-news gap -> KILL.  Either side missing -> INCONCLUSIVE.

The move-to-news gap is defined here as the earliest post-move publication of
an item tagged to the instrument, minus the move start, capped at six hours.
It is computed only for the ten selected moves that have such an item.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ._util import (
    MAX_MARKDOWN_WIDTH,
    as_list,
    column_names,
    fetch_all,
    fetch_one,
    format_seconds,
    from_iso,
    jsonable,
    median,
    render_markdown_table,
    safe_json,
    table_names,
    truthy,
    wrap_lines,
)
from .bakeoff import BakeoffReport, run_bakeoff
from .lateness import LatenessReport, analyse_lateness
from .moves import TOP_MOVES, MovesReport, analyse_moves
from .quality import QualityReport, analyse_quality
from .timing import TimingReport, analyse_timing

#: Kill threshold for move coverage: at least 6 of 10.
MOVE_COVERAGE_MINIMUM = 6

#: Kill threshold for reader value: more than 30% bad.
READER_BAD_MAXIMUM = 0.30

#: A post-move headline older than this is not a plausible explanation of the move.
MOVE_NEWS_GAP_HOURS = 6.0


@dataclass(frozen=True)
class KillCriterion:
    key: str
    name: str
    status: str  # KILL | PASS | INCONCLUSIVE | NOT MEASURED
    value: str
    threshold: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "status": self.status,
            "value": self.value,
            "threshold": self.threshold,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class EvaluationReport:
    generated_at: datetime
    window_start_utc: datetime
    window_end_utc: datetime
    days: int
    moves: MovesReport
    timing: TimingReport
    lateness: LatenessReport
    quality: QualityReport
    bakeoff: BakeoffReport
    kill_criteria: tuple[KillCriterion, ...]
    decision: str
    schema: dict[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()

    # Convenience views for callers that prefer the metric name at top level.
    @property
    def move_coverage(self) -> MovesReport:
        return self.moves

    @property
    def false_triggers(self):
        return self.quality.false_triggers

    @property
    def verifier_rejections(self):
        return self.quality.verifier

    @property
    def cost(self):
        return self.quality.cost

    @property
    def reader_value(self):
        return self.quality.reader_value

    @property
    def kill_criteria_by_key(self) -> dict[str, KillCriterion]:
        return {criterion.key: criterion for criterion in self.kill_criteria}

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "generated_at_utc": self.generated_at,
                "window": {
                    "start_utc": self.window_start_utc,
                    "end_utc": self.window_end_utc,
                    "days": self.days,
                },
                "decision": self.decision,
                "kill_criteria": [
                    criterion.to_dict() for criterion in self.kill_criteria
                ],
                "moves": self.moves.to_dict(),
                "move_coverage": self.moves.to_dict(),
                "timing": self.timing.to_dict(),
                "lateness": self.lateness.to_dict(),
                "quality": self.quality.to_dict(),
                "false_triggers": self.quality.false_triggers.to_dict(),
                "verifier_rejections": self.quality.verifier.to_dict(),
                "cost": self.quality.cost.to_dict(),
                "reader_value": self.quality.reader_value.to_dict(),
                "bakeoff": self.bakeoff.to_dict(),
                "schema": dict(sorted(self.schema.items())),
                "warnings": list(self.warnings),
            }
        )

    def to_json(self) -> str:
        import json

        return json.dumps(
            self.to_dict(), ensure_ascii=False, sort_keys=True, indent=2
        ) + "\n"

    def to_markdown(self) -> str:
        return _markdown(self)


def _fmt_pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f}%"


def _fmt_share(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0%}"


def _fmt_dt(value: datetime | None) -> str:
    return "-" if value is None else value.strftime("%Y-%m-%dT%H:%MZ")


def _fmt_money(value: float | None) -> str:
    return "not recorded" if value is None else f"${value:.4f}"


def _move_news_gaps(
    conn,
    moves: MovesReport,
    *,
    start: datetime,
    end: datetime,
) -> tuple[float | None, int]:
    """Median post-move publication gap and the number of moves measured."""

    if not moves.top:
        return None, 0
    tables = table_names(conn)
    if "items" not in tables:
        return None, 0
    rows = fetch_all(
        conn,
        """
        SELECT id, pub_utc, commodities, is_backlog
        FROM items
        WHERE pub_utc IS NOT NULL AND pub_utc >= ? AND pub_utc <= ?
        ORDER BY pub_utc, id
        """,
        (start.strftime("%Y-%m-%dT%H:%M:%SZ"), end.strftime("%Y-%m-%dT%H:%M:%SZ")),
    )
    tagged: list[tuple[datetime, tuple[str, ...]]] = []
    for row in rows:
        if truthy(row["is_backlog"]):
            continue
        pub = from_iso(row["pub_utc"])
        if pub is None:
            continue
        raw_tags = safe_json(row["commodities"])
        tags = tuple(
            str(tag).strip().casefold()
            for tag in as_list(raw_tags)
            if str(tag).strip()
        )
        tagged.append((pub, tags))

    gaps: list[float] = []
    horizon = timedelta(hours=MOVE_NEWS_GAP_HOURS)
    for move in moves.top:
        earliest: datetime | None = None
        for pub, tags in tagged:
            if move.instrument not in tags:
                continue
            if pub < move.start_utc or pub > move.end_utc + horizon:
                continue
            if earliest is None or pub < earliest:
                earliest = pub
        if earliest is not None:
            gaps.append((earliest - move.start_utc).total_seconds())
    return median(gaps), len(gaps)


def _kill_criteria(
    moves: MovesReport,
    quality: QualityReport,
    lateness: LatenessReport,
    *,
    move_news_gap: float | None,
    move_news_n: int,
) -> tuple[KillCriterion, ...]:
    criteria: list[KillCriterion] = []

    if moves.denominator == 0:
        move_status = "NOT MEASURED"
        move_value = "0/0 moves"
        move_detail = "no usable 30-minute moves in the window (n=0)"
    elif moves.denominator < TOP_MOVES:
        move_status = "INCONCLUSIVE"
        move_value = f"{moves.pass_only}/{moves.denominator} verified"
        move_detail = (
            f"only {moves.denominator} measurable move(s); the criterion needs "
            f"{TOP_MOVES} (verified coverage {moves.pass_only}/{moves.denominator})"
        )
    else:
        # SPEC asks for a plausible driver found AND verified.  A fallback is
        # a move alert that says the driver is unclear, so it cannot satisfy
        # the kill criterion; it remains visible as a diagnostic.
        move_status = "KILL" if moves.pass_only < MOVE_COVERAGE_MINIMUM else "PASS"
        move_value = f"{moves.pass_only}/{moves.denominator} verified"
        move_detail = (
            f"{moves.pass_only} of {moves.denominator} largest moves have an "
            "analysis with verdict pass (verified driver); "
            f"pass-or-fallback coverage is {moves.covered}/{moves.denominator}"
        )
    criteria.append(
        KillCriterion(
            key="move_coverage",
            name="Move coverage (10 largest 30-minute moves)",
            status=move_status,
            value=move_value,
            threshold=f">= {MOVE_COVERAGE_MINIMUM} of {TOP_MOVES} with a verified driver",
            detail=move_detail,
        )
    )

    reader = quality.reader_value
    if reader.status == "captured" and reader.total > 0:
        bad = reader.not_useful + reader.already_known
        share = bad / reader.total
        reader_status = "KILL" if share > READER_BAD_MAXIMUM else "PASS"
        reader_value = f"{bad}/{reader.total} bad ({share:.1%})"
        reader_detail = f"feedback responses from {reader.table}.{reader.column} (n={reader.total})"
    elif reader.status == "captured":
        reader_status = "NOT MEASURED"
        reader_value = "no responses"
        reader_detail = "a feedback table exists but has no responses (n=0)"
    else:
        reader_status = "NOT MEASURED"
        reader_value = "not captured in v1"
        reader_detail = reader.message
    criteria.append(
        KillCriterion(
            key="reader_value",
            name="Reader value (>30% not useful or already known)",
            status=reader_status,
            value=reader_value,
            threshold="<= 30% bad responses",
            detail=reader_detail,
        )
    )

    lag = lateness.wire_median_lag_seconds if lateness.wire_n > 0 else lateness.median_lag_seconds
    lag_n = lateness.wire_n if lateness.wire_n > 0 else lateness.dated_count
    if lag is None or move_news_gap is None:
        lateness_status = "INCONCLUSIVE"
        lateness_value = f"lag {format_seconds(lag)} vs gap {format_seconds(move_news_gap)}"
        lateness_detail = (
            f"lag n={lag_n}, move-to-news gap n={move_news_n}; "
            "both sides need data before this criterion can be evaluated"
        )
    else:
        lateness_status = "KILL" if lag > move_news_gap else "PASS"
        lateness_value = f"{format_seconds(lag)} vs {format_seconds(move_news_gap)}"
        lateness_detail = (
            f"median first-seen lag n={lag_n}; median first post-move headline "
            f"gap n={move_news_n}"
        )
    criteria.append(
        KillCriterion(
            key="lateness_vs_news_gap",
            name="Lateness vs move-to-news gap",
            status=lateness_status,
            value=lateness_value,
            threshold="median first-seen lag <= move-to-news gap",
            detail=lateness_detail,
        )
    )
    return tuple(criteria)


def _schema_summary(conn) -> dict[str, Any]:
    tables = table_names(conn)
    version: int | None = None
    if "schema_meta" in tables:
        row = fetch_one(
            conn, "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        )
        if row is not None:
            try:
                version = int(row["value"])
            except (TypeError, ValueError, KeyError, IndexError):
                version = None
    analyses_columns = sorted(column_names(conn, "analyses"))
    optional = (
        "fallback",
        "cost_usd",
        "allowance_usd",
        "billing_source",
        "transport",
        "session_id",
    )
    return {
        "schema_version": version,
        "tables": sorted(tables),
        "analyses_columns": analyses_columns,
        "optional_analyses_columns": {
            name: name in analyses_columns for name in optional
        },
    }


def build_report(
    conn,
    *,
    days: int = 14,
    now: datetime | str | None = None,
    session=None,
) -> EvaluationReport:
    """Build the complete evaluation report from stored rows only."""

    from ..timeutil import resolve_now

    if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
        raise ValueError("days must be a positive integer")
    instant = resolve_now(now, field="eval --now")
    start = instant - timedelta(days=days)

    moves = analyse_moves(conn, start=start, end=instant, session=session)
    timing = analyse_timing(conn, start=start, end=instant)
    lateness = analyse_lateness(conn, start=start, end=instant)
    quality = analyse_quality(conn, start=start, end=instant)
    bakeoff = run_bakeoff(
        conn,
        start=start,
        end=instant,
        days=days,
        moves=moves,
        session=session,
    )
    move_news_gap, move_news_n = _move_news_gaps(
        conn, moves, start=start, end=instant
    )
    kill_criteria = _kill_criteria(
        moves,
        quality,
        lateness,
        move_news_gap=move_news_gap,
        move_news_n=move_news_n,
    )

    statuses = [criterion.status for criterion in kill_criteria]
    if "KILL" in statuses:
        decision = "KILL"
    elif "INCONCLUSIVE" in statuses:
        decision = "INCONCLUSIVE"
    elif "NOT MEASURED" in statuses:
        decision = "NOT MEASURED"
    else:
        decision = "PASS"

    warnings: list[str] = [
        "move detection assumes the MCX 09:00-23:30 IST weekday session; "
        "windows outside it are ignored",
    ]
    warnings.extend(moves.warnings)
    warnings.extend(timing.warnings)
    warnings.extend(lateness.warnings)
    warnings.extend(quality.warnings)
    warnings.extend(bakeoff.warnings)
    warnings.append(
        f"backlog items excluded: {lateness.backlog_excluded} "
        "(lag, relevance, first-to-publish and move coverage)"
    )
    warnings = list(dict.fromkeys(warnings))

    return EvaluationReport(
        generated_at=instant,
        window_start_utc=start,
        window_end_utc=instant,
        days=days,
        moves=moves,
        timing=timing,
        lateness=lateness,
        quality=quality,
        bakeoff=bakeoff,
        kill_criteria=kill_criteria,
        decision=decision,
        schema=_schema_summary(conn),
        warnings=tuple(warnings),
    )


def _markdown(report: EvaluationReport) -> str:
    lines: list[str] = [
        "# Commodities evaluation report",
        "",
    ]
    for line in wrap_lines(
        f"Window: {_fmt_dt(report.window_start_utc)} to "
        f"{_fmt_dt(report.window_end_utc)} ({report.days} days). "
        f"Generated: {_fmt_dt(report.generated_at)}."
    ):
        lines.append(line)
    for line in wrap_lines(f"Decision: {report.decision}."):
        lines.append(line)
    lines.append("")

    lines.append("## Kill criteria")
    lines.append("")
    lines.extend(
        render_markdown_table(
            ["Criterion", "Status", "Value", "Threshold"],
            [
                [criterion.name, criterion.status, criterion.value, criterion.threshold]
                for criterion in report.kill_criteria
            ],
        )
    )
    lines.append("")
    for criterion in report.kill_criteria:
        for line in wrap_lines(f"- {criterion.name}: {criterion.detail}"):
            lines.append(line)
    lines.append("")

    lines.append("## Move coverage")
    lines.append("")
    for line in wrap_lines(
        f"Coverage: {report.moves.covered}/{report.moves.denominator} "
        f"({_fmt_pct(report.moves.coverage_pct)}) with pass or fallback; "
        f"pass-only {report.moves.pass_only}/{report.moves.denominator}. "
        f"Candidate windows: {report.moves.candidate_windows} "
        f"(n={report.moves.denominator})."
    ):
        lines.append(line)
    lines.append("")
    if report.moves.top:
        lines.extend(
            render_markdown_table(
                ["Instrument", "Move", "Window (UTC)", "Source", "Covered", "Analysis"],
                [
                    [
                        move.instrument,
                        f"{move.return_pct:+.2f}%",
                        f"{move.start_utc.strftime('%m-%d %H:%M')}-"
                        f"{move.end_utc.strftime('%H:%M')}",
                        move.source,
                        f"yes ({move.coverage})" if move.covered else "no",
                        ", ".join(str(value) for value in move.covered_by) or "-",
                    ]
                    for move in report.moves.top
                ],
            )
        )
    else:
        lines.append("No usable 30-minute moves in the window (n=0).")
    lines.append("")
    if report.moves.by_instrument:
        lines.extend(
            render_markdown_table(
                ["Instrument", "Moves measured", "Largest move"],
                [
                    [
                        instrument,
                        len(moves),
                        f"{moves[0].return_pct:+.2f}%",
                    ]
                    for instrument, moves in sorted(report.moves.by_instrument.items())
                ],
            )
        )
        lines.append("")

    lines.append("## Timing and consequence risk")
    lines.append("")
    timing = report.timing
    lines.extend(
        render_markdown_table(
            ["Metric", "Value", "n"],
            [
                ["Analyses", timing.analyses_total, timing.analyses_total],
                ["Analyses with citations", timing.analyses_with_citations, timing.analyses_total],
                ["Cited sources", timing.cited_sources_total, timing.cited_sources_total],
                [
                    "Sources before / after / unclear",
                    f"{timing.before_count} / {timing.after_count} / {timing.unclear_count}",
                    timing.cited_sources_total,
                ],
                [
                    "Drivers with a post-move source",
                    _fmt_pct(timing.consequence_risk_pct),
                    timing.drivers_with_classified_cites,
                ],
                [
                    "Post-move drivers acknowledged",
                    _fmt_pct(timing.acknowledgement_pct),
                    timing.drivers_with_after_source,
                ],
            ],
        )
    )
    lines.append("")
    for line in wrap_lines(
        "Consequence risk is driver-level: of the drivers with at least one "
        "classifiable citation, the share citing a source published after the "
        "trigger window start. A draft acknowledges it when its timing field "
        "says after/unclear or its text says the source may be a consequence."
    ):
        lines.append(line)
    lines.append("")

    lines.append("## Lateness")
    lines.append("")
    lateness = report.lateness
    feed_rows = [
        [
            feed.feed,
            feed.item_count,
            f"{feed.items_per_day:.2f}",
            format_seconds(feed.median_lag_seconds),
            format_seconds(feed.p90_lag_seconds),
            f"{feed.undated_share:.0%}" if feed.undated_share is not None else "n/a",
            feed.last_status,
        ]
        for feed in lateness.feeds
    ]
    if feed_rows:
        lines.extend(
            render_markdown_table(
                ["Feed", "Items", "/day", "Median", "p90", "Undated", "Status"],
                feed_rows,
            )
        )
    else:
        lines.append("No feeds configured (n=0).")
    lines.append("")
    for line in wrap_lines(
        f"All feeds: median {format_seconds(lateness.median_lag_seconds)}, "
        f"p90 {format_seconds(lateness.p90_lag_seconds)} "
        f"(n={lateness.dated_count}); wire feeds: median "
        f"{format_seconds(lateness.wire_median_lag_seconds)} "
        f"(n={lateness.wire_n}); backlog excluded: {lateness.backlog_excluded}."
    ):
        lines.append(line)
    lines.append("")

    lines.append("## Quality")
    lines.append("")
    quality = report.quality
    lines.extend(
        render_markdown_table(
            ["Metric", "Value", "n"],
            [
                [
                    "False triggers (no items and no events)",
                    _fmt_pct(quality.false_triggers.noise_share_pct),
                    quality.false_triggers.measured,
                ],
                [
                    "Price triggers unmeasured",
                    quality.false_triggers.unmeasured,
                    quality.false_triggers.price_triggers,
                ],
                [
                    "Verifier rejections (fail or fallback)",
                    _fmt_pct(quality.verifier.rejection_share_pct),
                    quality.verifier.total,
                ],
                ["Verifier unknown verdict", quality.verifier.unknown, quality.verifier.total],
                [
                    "LLM cost",
                    _fmt_money(quality.cost.total_cost_usd),
                    quality.cost.analyses_with_cost,
                ],
                [
                    "Reader value",
                    quality.reader_value.status.replace("_", " "),
                    quality.reader_value.total,
                ],
            ],
        )
    )
    lines.append("")
    if quality.verifier.reasons:
        lines.append("Verifier failure reasons:")
        lines.append("")
        lines.extend(
            render_markdown_table(
                ["Reason", "Count"],
                [[reason, count] for reason, count in quality.verifier.reasons],
            )
        )
        lines.append("")
    if quality.cost.available and quality.cost.per_day:
        lines.append("Cost by UTC day:")
        lines.append("")
        lines.extend(
            render_markdown_table(
                ["Day", "Cost USD", "Analyses", "Allowance USD"],
                [
                    [
                        row["day"],
                        f"{row['cost_usd']:.4f}",
                        row["analyses"],
                        "-" if row["allowance_usd"] is None else f"{row['allowance_usd']:.4f}",
                    ]
                    for row in quality.cost.per_day
                ],
            )
        )
        lines.append("")
    else:
        for line in wrap_lines(f"Cost: {quality.cost.status} - {quality.cost.message}"):
            lines.append(line)
        lines.append("")
    reader = quality.reader_value
    if reader.status == "captured":
        for line in wrap_lines(
            f"Reader value: {reader.useful} useful, {reader.not_useful} not useful, "
            f"{reader.already_known} already known, {reader.other} other "
            f"(n={reader.total})."
        ):
            lines.append(line)
    else:
        for line in wrap_lines(f"Reader value: {reader.message}."):
            lines.append(line)
    lines.append("")

    lines.append("## Feed bake-off")
    lines.append("")
    bakeoff = report.bakeoff
    for line in wrap_lines(
        f"Measurable moves: {bakeoff.moves_sample}; near-duplicate clusters: "
        f"{bakeoff.clusters} ({bakeoff.tie_clusters} tie(s)); "
        f"sample sufficient: {'yes' if bakeoff.sample_sufficient else 'no'}."
    ):
        lines.append(line)
    lines.append("")
    if bakeoff.feeds:
        lines.extend(
            render_markdown_table(
                ["Feed", "Items", "Relevance", "Moves", "First", "Label"],
                [
                    [
                        feed.feed,
                        feed.item_count,
                        _fmt_share(feed.relevance_rate),
                        f"{feed.move_hits}/{bakeoff.moves_sample}"
                        if bakeoff.moves_sample
                        else "n/a",
                        _fmt_share(feed.first_publish_share),
                        feed.label,
                    ]
                    for feed in bakeoff.feeds
                ],
            )
        )
    else:
        lines.append("No feeds configured (n=0).")
    lines.append("")

    lines.append("## Notes and unmeasurable metrics")
    lines.append("")
    notes = list(report.warnings)
    if not report.reader_value.captured:
        notes.append(
            "Reader feedback is not captured in v1: there is no usable "
            "feedback table, so email usefulness cannot be measured."
        )
    notes.append(
        "Consensus surprise is not measurable: free sources do not carry the "
        "market expectation, only the released fact."
    )
    notes.append(
        "Feed availability is a current health mirror, not a poll-history "
        "percentage; the schema has no feed-health history table."
    )
    for note in dict.fromkeys(notes):
        for line in wrap_lines(f"- {note}"):
            lines.append(line)
    lines.append("")
    return "\n".join(lines) + "\n"


#: Alias used by callers that prefer the verb ``evaluate``.
evaluate = build_report


__all__ = [
    "EvaluationReport",
    "KillCriterion",
    "MAX_MARKDOWN_WIDTH",
    "MOVE_COVERAGE_MINIMUM",
    "MOVE_NEWS_GAP_HOURS",
    "READER_BAD_MAXIMUM",
    "build_report",
    "evaluate",
]
