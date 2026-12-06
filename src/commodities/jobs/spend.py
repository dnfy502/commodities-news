"""Daily LLM spend, shared by the cycle budget and the heartbeat readout.

Spend is one number for one IST calendar day:

* every ``analyses`` row contributes ``cost_usd + allowance_usd`` — the
  charged dollars plus the OpenCode Go allowance consumed;
* every ``agent_traces`` row with ``agent_role = 'memory_updater'`` contributes
  its ``cost_usd`` because the memory updater has no ``analyses`` row.

Analyst and verifier trace rows mirror the ``analyses`` rows and are
deliberately *not* added again, which would double-count them.  Both readers
must use this helper so the heartbeat can never disagree with the cap check.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from ..mail.limits import ist_day_bounds
from ..timeutil import to_utc_iso


def daily_llm_spend(conn: sqlite3.Connection, now: datetime) -> float:
    """Return the IST-day LLM spend in USD for ``now``.

    Missing optional columns degrade to zero, mirroring the legacy-schema
    handling in the cycle; a missing ``agent_traces`` table simply adds
    nothing.  A failure to read ``analyses`` itself is left to the caller,
    which can report it as an incomplete readout.
    """

    columns = {
        str(row["name"]).casefold()
        for row in conn.execute("PRAGMA table_info(analyses)").fetchall()
    }
    cost_expr = "COALESCE(cost_usd, 0)" if "cost_usd" in columns else "0"
    allowance_expr = "COALESCE(allowance_usd, 0)" if "allowance_usd" in columns else "0"
    start, end = ist_day_bounds(now)
    row = conn.execute(
        f"""
        SELECT COALESCE(SUM({cost_expr} + {allowance_expr}), 0) AS total
        FROM analyses
        WHERE created_at >= ? AND created_at < ?
        """,
        (to_utc_iso(start), to_utc_iso(end)),
    ).fetchone()
    total = float(row["total"] or 0.0) if row is not None else 0.0

    has_traces = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'agent_traces'"
    ).fetchone()
    if has_traces:
        try:
            trace_row = conn.execute(
                """
                SELECT COALESCE(SUM(cost_usd), 0) AS total
                FROM agent_traces
                WHERE agent_role = 'memory_updater'
                  AND ts_utc >= ? AND ts_utc < ?
                """,
                (to_utc_iso(start), to_utc_iso(end)),
            ).fetchone()
        except sqlite3.Error:
            trace_row = None
        if trace_row is not None:
            total += float(trace_row["total"] or 0.0)
    return total


__all__ = ["daily_llm_spend"]
