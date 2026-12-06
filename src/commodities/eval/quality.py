"""Quality metrics: noise triggers, verifier rejections, cost and feedback.

All reads are defensive.  Schema v1 has no ``analyses.cost_usd``,
``analyses.allowance_usd`` or ``analyses.fallback`` column and no feedback
table; the harness detects each optional column with ``PRAGMA table_info`` and
reports "not recorded" / "not captured in v1" rather than inventing a zero.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from ._util import (
    as_list,
    column_names,
    fetch_all,
    from_iso,
    jsonable,
    percentage,
    round_opt,
    safe_json,
    table_names,
    truthy,
)

#: Kill threshold for reader value: more than 30% bad responses.
READER_BAD_SHARE_THRESHOLD = 0.30

_USEFUL = {"useful", "yes", "y", "true", "1", "up", "helpful"}
_NOT_USEFUL = {"not_useful", "not useful", "no", "n", "false", "0", "down", "unhelpful"}
_ALREADY_KNOWN = {
    "already_known",
    "already known",
    "already_knew",
    "already knew",
    "known",
    "knew",
    "duplicate",
}
_FEEDBACK_COLUMNS = ("rating", "verdict", "feedback", "value", "usefulness", "label")


@dataclass(frozen=True)
class FalseTriggerReport:
    price_triggers: int
    measured: int
    noise: int
    unmeasured: int
    invalid_context: int
    noise_share_pct: float | None
    noise_trigger_ids: tuple[int, ...]

    @property
    def noise_share_all_pct(self) -> float | None:
        """Noise over every price trigger, treating unmeasured as not noise."""

        return percentage(self.noise, self.price_triggers)

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "price_triggers": self.price_triggers,
                "measured": self.measured,
                "noise": self.noise,
                "unmeasured": self.unmeasured,
                "invalid_context": self.invalid_context,
                "noise_share_pct": round_opt(self.noise_share_pct),
                "noise_share_all_pct": round_opt(self.noise_share_all_pct),
                "noise_trigger_ids": list(self.noise_trigger_ids),
            }
        )


@dataclass(frozen=True)
class VerifierReport:
    total: int
    passed: int
    failed: int
    fallback: int
    unknown: int
    rejected: int
    rejection_share_pct: float | None
    reasons: tuple[tuple[str, int], ...]

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "total": self.total,
                "passed": self.passed,
                "failed": self.failed,
                "fallback": self.fallback,
                "unknown": self.unknown,
                "rejected": self.rejected,
                "rejection_share_pct": round_opt(self.rejection_share_pct),
                "reasons": [
                    {"reason": reason, "count": count}
                    for reason, count in self.reasons
                ],
            }
        )


@dataclass(frozen=True)
class CostReport:
    available: bool
    recorded: bool
    status: str
    message: str
    total_cost_usd: float | None
    mean_cost_per_analysis_usd: float | None
    max_daily_allowance_usd: float | None
    analyses_with_cost: int
    analyses_without_cost: int
    nonzero_cost_analyses: int
    days_with_cost: int
    per_analysis: tuple[dict[str, Any], ...]
    per_day: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "available": self.available,
                "recorded": self.recorded,
                "status": self.status,
                "message": self.message,
                "total_cost_usd": round_opt(self.total_cost_usd),
                "mean_cost_per_analysis_usd": round_opt(self.mean_cost_per_analysis_usd),
                "max_daily_allowance_usd": round_opt(self.max_daily_allowance_usd),
                "analyses_with_cost": self.analyses_with_cost,
                "analyses_without_cost": self.analyses_without_cost,
                "nonzero_cost_analyses": self.nonzero_cost_analyses,
                "days_with_cost": self.days_with_cost,
                "per_analysis": [dict(row) for row in self.per_analysis],
                "per_day": [dict(row) for row in self.per_day],
            }
        )


@dataclass(frozen=True)
class ReaderValueReport:
    status: str  # captured | not_captured | table_present_unreadable
    message: str
    table: str | None
    column: str | None
    total: int
    useful: int
    not_useful: int
    already_known: int
    other: int
    bad_share_pct: float | None

    @property
    def captured(self) -> bool:
        return self.status == "captured"

    @property
    def bad_share(self) -> float | None:
        return None if self.bad_share_pct is None else self.bad_share_pct / 100.0

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "status": self.status,
                "message": self.message,
                "table": self.table,
                "column": self.column,
                "total": self.total,
                "useful": self.useful,
                "not_useful": self.not_useful,
                "already_known": self.already_known,
                "other": self.other,
                "bad_share_pct": round_opt(self.bad_share_pct),
            }
        )


@dataclass(frozen=True)
class QualityReport:
    window_start_utc: datetime
    window_end_utc: datetime
    false_triggers: FalseTriggerReport
    verifier: VerifierReport
    cost: CostReport
    reader_value: ReaderValueReport
    warnings: tuple[str, ...] = ()

    @property
    def false_trigger_share_pct(self) -> float | None:
        return self.false_triggers.noise_share_pct

    @property
    def verifier_rejection_share_pct(self) -> float | None:
        return self.verifier.rejection_share_pct

    @property
    def cost_total_usd(self) -> float | None:
        return self.cost.total_cost_usd

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "window_start_utc": self.window_start_utc,
                "window_end_utc": self.window_end_utc,
                "false_triggers": self.false_triggers.to_dict(),
                "verifier": self.verifier.to_dict(),
                "cost": self.cost.to_dict(),
                "reader_value": self.reader_value.to_dict(),
                "warnings": list(self.warnings),
            }
        )


def _false_triggers(conn, start: datetime, end: datetime) -> FalseTriggerReport:
    tables = table_names(conn)
    if "triggers" not in tables or "analyses" not in tables:
        return FalseTriggerReport(0, 0, 0, 0, 0, None, ())
    triggers = fetch_all(
        conn,
        """
        SELECT id
        FROM triggers
        WHERE kind = 'price' AND window_start_utc >= ? AND window_start_utc <= ?
        ORDER BY id
        """,
        (start.strftime("%Y-%m-%dT%H:%M:%SZ"), end.strftime("%Y-%m-%dT%H:%M:%SZ")),
    )
    analyses = fetch_all(
        conn,
        """
        SELECT id, trigger_id, context_json
        FROM analyses
        WHERE trigger_id IS NOT NULL
        ORDER BY id
        """,
    )
    latest: dict[int, tuple[int, Any]] = {}
    for row in analyses:
        latest[int(row["trigger_id"])] = (int(row["id"]), row["context_json"])

    measured = 0
    noise = 0
    invalid = 0
    noise_ids: list[int] = []
    for row in triggers:
        trigger_id = int(row["id"])
        entry = latest.get(trigger_id)
        if entry is None:
            continue
        _, context_json = entry
        context = safe_json(context_json)
        if not isinstance(context, Mapping):
            invalid += 1
            continue
        items = context.get("items")
        events = context.get("events")
        item_count = len(items) if isinstance(items, (list, tuple)) else 0
        event_count = len(events) if isinstance(events, (list, tuple)) else 0
        measured += 1
        if item_count == 0 and event_count == 0:
            noise += 1
            noise_ids.append(trigger_id)

    unmeasured = len(triggers) - measured - invalid
    return FalseTriggerReport(
        price_triggers=len(triggers),
        measured=measured,
        noise=noise,
        unmeasured=max(0, unmeasured),
        invalid_context=invalid,
        noise_share_pct=percentage(noise, measured),
        noise_trigger_ids=tuple(noise_ids),
    )


def _verifier(conn, start: datetime, end: datetime) -> VerifierReport:
    tables = table_names(conn)
    if "analyses" not in tables:
        return VerifierReport(0, 0, 0, 0, 0, 0, None, ())
    columns = column_names(conn, "analyses")
    fallback_expr = (
        "COALESCE(a.fallback, 0) AS fallback" if "fallback" in columns else "0 AS fallback"
    )
    rows = fetch_all(
        conn,
        f"""
        SELECT a.id, a.verdict, {fallback_expr}, a.verifier_json
        FROM analyses a
        WHERE a.created_at >= ? AND a.created_at <= ?
        ORDER BY a.id
        """,
        (start.strftime("%Y-%m-%dT%H:%M:%SZ"), end.strftime("%Y-%m-%dT%H:%M:%SZ")),
    )
    passed = failed = fallback_count = unknown = rejected = 0
    reasons: Counter[str] = Counter()
    for row in rows:
        verdict = str(row["verdict"] or "").strip().casefold()
        is_pass = verdict == "pass"
        is_fail = verdict == "fail"
        is_fallback = truthy(row["fallback"])
        if is_pass:
            passed += 1
        elif is_fail:
            failed += 1
        elif not is_fallback:
            unknown += 1
        if is_fallback:
            fallback_count += 1
        if not (is_fail or is_fallback):
            continue
        rejected += 1
        found = False
        verifier = safe_json(row["verifier_json"])
        if isinstance(verifier, Mapping):
            for issue in as_list(verifier.get("issues")):
                if not isinstance(issue, Mapping):
                    continue
                problem = " ".join(str(issue.get("problem") or "").split())
                if problem:
                    reasons[problem] += 1
                    found = True
        if not found:
            if is_fallback:
                reasons["fallback: no verified driver"] += 1
            else:
                reasons["unspecified verifier failure"] += 1

    ordered_reasons = tuple(
        sorted(reasons.items(), key=lambda pair: (-pair[1], pair[0]))
    )
    total = len(rows)
    return VerifierReport(
        total=total,
        passed=passed,
        failed=failed,
        fallback=fallback_count,
        unknown=unknown,
        rejected=rejected,
        rejection_share_pct=percentage(rejected, total),
        reasons=ordered_reasons,
    )


def _cost(conn, start: datetime, end: datetime) -> CostReport:
    tables = table_names(conn)
    if "analyses" not in tables:
        return CostReport(
            False,
            False,
            "not recorded",
            "analyses table is missing",
            None,
            None,
            None,
            0,
            0,
            0,
            0,
            (),
            (),
        )
    columns = column_names(conn, "analyses")
    if "cost_usd" not in columns:
        return CostReport(
            available=False,
            recorded=False,
            status="not recorded",
            message="analyses.cost_usd is absent in this schema (v1); cost is not recorded",
            total_cost_usd=None,
            mean_cost_per_analysis_usd=None,
            max_daily_allowance_usd=None,
            analyses_with_cost=0,
            analyses_without_cost=0,
            nonzero_cost_analyses=0,
            days_with_cost=0,
            per_analysis=(),
            per_day=(),
        )

    allowance_expr = (
        "a.allowance_usd AS allowance_usd" if "allowance_usd" in columns else "NULL AS allowance_usd"
    )
    billing_expr = (
        "a.billing_source AS billing_source" if "billing_source" in columns else "NULL AS billing_source"
    )
    transport_expr = (
        "a.transport AS transport" if "transport" in columns else "NULL AS transport"
    )
    session_expr = (
        "a.session_id AS session_id" if "session_id" in columns else "NULL AS session_id"
    )
    rows = fetch_all(
        conn,
        f"""
        SELECT a.id, a.created_at, a.cost_usd, {allowance_expr}, {billing_expr},
               {transport_expr}, {session_expr}
        FROM analyses a
        WHERE a.created_at >= ? AND a.created_at <= ?
        ORDER BY a.created_at, a.id
        """,
        (start.strftime("%Y-%m-%dT%H:%M:%SZ"), end.strftime("%Y-%m-%dT%H:%M:%SZ")),
    )
    per_analysis: list[dict[str, Any]] = []
    per_day: dict[str, dict[str, Any]] = {}
    total = 0.0
    with_cost = 0
    without_cost = 0
    nonzero_cost = 0
    for row in rows:
        created = from_iso(row["created_at"])
        try:
            cost = None if row["cost_usd"] is None else float(row["cost_usd"])
        except (TypeError, ValueError):
            cost = None
        try:
            allowance = (
                None if row["allowance_usd"] is None else float(row["allowance_usd"])
            )
        except (TypeError, ValueError):
            allowance = None
        if cost is None:
            without_cost += 1
        else:
            with_cost += 1
            total += cost
            if cost != 0:
                nonzero_cost += 1
        record = {
            "analysis_id": int(row["id"]),
            "created_at": created,
            "cost_usd": cost,
            "allowance_usd": allowance,
            "billing_source": row["billing_source"],
            "transport": row["transport"],
            "session_id": row["session_id"],
        }
        per_analysis.append(record)
        if created is None:
            continue
        day = created.strftime("%Y-%m-%d")
        bucket = per_day.setdefault(
            day, {"day": day, "cost_usd": 0.0, "analyses": 0, "allowance_usd": None}
        )
        bucket["analyses"] += 1
        if cost is not None:
            bucket["cost_usd"] += cost
        if allowance is not None and allowance > 0:
            current = bucket["allowance_usd"]
            bucket["allowance_usd"] = allowance if current is None else max(current, allowance)

    day_rows: list[dict[str, Any]] = []
    for day in sorted(per_day):
        bucket = per_day[day]
        day_rows.append(
            {
                "day": day,
                "cost_usd": float(round(bucket["cost_usd"], 6)),
                "analyses": int(bucket["analyses"]),
                "allowance_usd": bucket["allowance_usd"],
            }
        )
    allowances = [
        row["allowance_usd"]
        for row in day_rows
        if row["allowance_usd"] is not None and row["allowance_usd"] > 0
    ]
    if nonzero_cost:
        message = "cost_usd is present"
    else:
        message = (
            "cost_usd is present but every recorded value is zero; "
            "treat it as unpopulated until the integration writes spend"
        )
    return CostReport(
        available=True,
        recorded=True,
        status="recorded",
        message=message,
        total_cost_usd=total,
        mean_cost_per_analysis_usd=total / with_cost if with_cost else None,
        max_daily_allowance_usd=max(allowances) if allowances else None,
        analyses_with_cost=with_cost,
        analyses_without_cost=without_cost,
        nonzero_cost_analyses=nonzero_cost,
        days_with_cost=len(day_rows),
        per_analysis=tuple(per_analysis),
        per_day=tuple(day_rows),
    )


def _reader_value(conn) -> ReaderValueReport:
    tables = sorted(
        name
        for name in table_names(conn)
        if "feedback" in name.casefold()
    )
    if not tables:
        return ReaderValueReport(
            status="not_captured",
            message="not captured in v1 (no feedback table)",
            table=None,
            column=None,
            total=0,
            useful=0,
            not_useful=0,
            already_known=0,
            other=0,
            bad_share_pct=None,
        )

    for table in tables:
        columns = column_names(conn, table)
        column = next((name for name in _FEEDBACK_COLUMNS if name in columns), None)
        if column is None:
            continue
        rows = fetch_all(
            conn,
            f'SELECT LOWER(TRIM(CAST("{column}" AS TEXT))) AS value, COUNT(*) AS n '
            f'FROM "{table}" GROUP BY value ORDER BY value',
        )
        useful = not_useful = already_known = other = 0
        for row in rows:
            value = str(row["value"] or "").strip().casefold()
            count = int(row["n"])
            if value in _USEFUL:
                useful += count
            elif value in _NOT_USEFUL:
                not_useful += count
            elif value in _ALREADY_KNOWN:
                already_known += count
            else:
                other += count
        total = useful + not_useful + already_known + other
        return ReaderValueReport(
            status="captured",
            message=f"feedback captured in {table}.{column}",
            table=table,
            column=column,
            total=total,
            useful=useful,
            not_useful=not_useful,
            already_known=already_known,
            other=other,
            bad_share_pct=percentage(not_useful + already_known, total),
        )

    return ReaderValueReport(
        status="table_present_unreadable",
        message=(
            "a feedback table exists but no rating/verdict/feedback column was found "
            f"({', '.join(tables)})"
        ),
        table=tables[0],
        column=None,
        total=0,
        useful=0,
        not_useful=0,
        already_known=0,
        other=0,
        bad_share_pct=None,
    )


def analyse_quality(
    conn,
    start: datetime | str,
    end: datetime | str,
) -> QualityReport:
    """False triggers, verifier rejections, cost and reader value."""

    from ..timeutil import parse_utc

    window_start = parse_utc(start, field="quality start")
    window_end = parse_utc(end, field="quality end")
    if window_end <= window_start:
        raise ValueError("quality end must be after start")

    false_triggers = _false_triggers(conn, window_start, window_end)
    verifier = _verifier(conn, window_start, window_end)
    cost = _cost(conn, window_start, window_end)
    reader = _reader_value(conn)

    warnings: list[str] = []
    if false_triggers.price_triggers == 0:
        warnings.append("no price triggers in the window (n=0)")
    elif false_triggers.measured == 0:
        warnings.append("no price trigger had a stored context pack (n=0)")
    if verifier.total == 0:
        warnings.append("no analyses in the window (n=0)")
    if not cost.available:
        warnings.append(cost.message)
    elif cost.available and cost.nonzero_cost_analyses == 0:
        warnings.append(cost.message)
    if reader.status == "not_captured":
        warnings.append(reader.message)
    elif reader.status == "table_present_unreadable":
        warnings.append(reader.message)
    elif reader.total == 0:
        warnings.append("feedback table exists but contains no responses (n=0)")

    return QualityReport(
        window_start_utc=window_start,
        window_end_utc=window_end,
        false_triggers=false_triggers,
        verifier=verifier,
        cost=cost,
        reader_value=reader,
        warnings=tuple(warnings),
    )


#: Alias for callers that name the section first.
build_quality_report = analyse_quality


__all__ = [
    "CostReport",
    "FalseTriggerReport",
    "QualityReport",
    "READER_BAD_SHARE_THRESHOLD",
    "ReaderValueReport",
    "VerifierReport",
    "analyse_quality",
    "build_quality_report",
]
