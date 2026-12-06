"""Read-only evaluation harness (phase 9).

The package answers the spec's evaluation questions from the SQLite store and
never writes to it::

    from commodities.eval import build_report
    report = build_report(conn, days=14, now="2026-11-18T18:00:00Z")
    print(report.decision)
    print(report.to_markdown())

Sections are independently importable for a targeted inspection::

    from commodities.eval.moves import analyse_moves
    from commodities.eval.timing import analyse_timing
    from commodities.eval.lateness import analyse_lateness
    from commodities.eval.quality import analyse_quality
    from commodities.eval.bakeoff import run_bakeoff
"""

from __future__ import annotations

from ._util import EvalError
from .bakeoff import BakeoffReport, FeedBakeoff, run_bakeoff
from .lateness import FeedLateness, LatenessReport, analyse_lateness
from .moves import Move, MovesReport, analyse_moves, find_largest_moves
from .quality import (
    CostReport,
    FalseTriggerReport,
    QualityReport,
    ReaderValueReport,
    VerifierReport,
    analyse_quality,
)
from .report import EvaluationReport, KillCriterion, build_report, evaluate
from .timing import AnalysisTiming, DriverTiming, SourceCheck, TimingReport, analyse_timing

__all__ = [
    "AnalysisTiming",
    "BakeoffReport",
    "CostReport",
    "DriverTiming",
    "EvalError",
    "EvaluationReport",
    "FalseTriggerReport",
    "FeedBakeoff",
    "FeedLateness",
    "KillCriterion",
    "LatenessReport",
    "Move",
    "MovesReport",
    "QualityReport",
    "ReaderValueReport",
    "SourceCheck",
    "TimingReport",
    "VerifierReport",
    "analyse_lateness",
    "analyse_moves",
    "analyse_quality",
    "analyse_timing",
    "build_report",
    "evaluate",
    "find_largest_moves",
    "run_bakeoff",
]
