"""Durable, dated fundamental memory for the analyst and verifier.

The memory is a *curated, revisable* view over the append-only news items.
``memory_facts`` rows can be confirmed, superseded, marked stale or expired;
the raw ``items`` table is never touched.

Public API
----------
* :func:`commodities.memory.store.sweep_memory_facts` — zero-LLM TTL sweep.
* :func:`commodities.memory.store.get_active_facts` — active/stale facts in
  pack order.
* :func:`commodities.memory.store.apply_memory_ops` — validate and apply the
  memory-updater's ADD/CONFIRM/SUPERSEDE/EXPIRE operations.
* :func:`commodities.memory.render.render_memory_markdown` — deterministic
  operator-readable snapshot.
* :func:`commodities.memory.updater.run_memory_updater` — incremental,
  budget-aware update from unprocessed relevant news items.
"""

from .render import render_memory_markdown
from .store import (
    FACT_HORIZONS,
    FACT_SCOPES,
    FACT_SENTIMENTS,
    apply_memory_ops,
    get_active_facts,
    get_last_processed_item_id,
    set_last_processed_item_id,
    sweep_memory_facts,
)
from .updater import MemoryUpdateResult, run_memory_updater

__all__ = [
    "FACT_HORIZONS",
    "FACT_SCOPES",
    "FACT_SENTIMENTS",
    "MemoryUpdateResult",
    "apply_memory_ops",
    "get_active_facts",
    "get_last_processed_item_id",
    "render_memory_markdown",
    "run_memory_updater",
    "set_last_processed_item_id",
    "sweep_memory_facts",
]
