"""CME/COMEX warehouse stocks — hard-blocked, ship disabled.

The three canonical reports are::

    https://www.cmegroup.com/delivery_reports/Gold_Stocks_Report.xlsx
    https://www.cmegroup.com/delivery_reports/Silver_Stocks_Report.xlsx
    https://www.cmegroup.com/delivery_reports/Copper_Stocks_Report.xlsx

From this project's research host all three returned HTTP 403 with an explicit
anti-scraping notice, as did ``/robots.txt``.  The notice names scripts,
spiders, robots and similar tools and points at a licensed data channel.
That is a publisher decision, not a transient failure.  The poller therefore:

* attempts one URL, politely, once per scheduled run;
* records ``status=blocked`` with the reason and a short evidence excerpt;
* writes no observations;
* refuses to parse even if a different host gets HTTP 200, because the site
  terms still prohibit automated access.

It ships ``enabled: false``.  ``--list`` and a direct ``--poll cme --live``
still report the block, so the heartbeat can say "COMEX blocked" instead of
silently omitting warehouse stocks.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from .base import (
    PollerError,
    PollerResult,
    classify_block,
    default_now,
    load_fixture,
)
from .http import HttpClient, HttpResponse, as_http_client

CME_GOLD_URL = "https://www.cmegroup.com/delivery_reports/Gold_Stocks_Report.xlsx"
CME_REPORT_URLS = (
    CME_GOLD_URL,
    "https://www.cmegroup.com/delivery_reports/Silver_Stocks_Report.xlsx",
    "https://www.cmegroup.com/delivery_reports/Copper_Stocks_Report.xlsx",
)


def run_cme(
    conn: sqlite3.Connection,
    *,
    now: str | datetime | None = None,
    dry_run: bool = False,
    fixture: bytes | str | None = None,
    http: HttpClient | None = None,
    name: str = "cme",
) -> PollerResult:
    """Classify the CME block; never write warehouse observations."""

    instant = default_now(now)
    # The signature keeps ``conn`` so every runner is interchangeable;
    # this source deliberately writes nothing.

    if fixture is not None:
        body = load_fixture(fixture)
        reason = classify_block(403, body)
        if reason is None:
            raise PollerError(
                "CME fixture does not contain a recognisable block notice; refusing to treat it as data. "
                "No observations written."
            )
        return PollerResult(
            name=name,
            status="blocked",
            detail=(
                f"fixture: {reason}; no observations written. CME terms prohibit automated access, "
                "so there is deliberately no XLSX parser."
            ),
            error=reason,
            fetched_at=instant,
        )

    response: HttpResponse = as_http_client(http).get(CME_GOLD_URL, accept="application/vnd.ms-excel")
    reason = classify_block(response.status, response.body)

    if reason is not None:
        return PollerResult(
            name=name,
            status="blocked",
            detail=(
                f"{reason}; no observations written. Ask CME for a licensed feed (gcc@cmegroup.com) "
                "or use the subscriber email channel; do not bypass the block."
            ),
            error=reason,
            fetched_at=response.fetched_at,
        )

    if response.ok:
        raise PollerError(
            "CME returned HTTP 200 from this host. The site terms still prohibit scripts, so the "
            "poller refuses to parse the file. No observations written; treat COMEX as unavailable "
            "until a licensed channel exists."
        )
    raise PollerError(
        f"CME request failed with HTTP {response.status}; no observations written. "
        "This source is disabled by default."
    )


__all__ = ["CME_GOLD_URL", "CME_REPORT_URLS", "run_cme"]
