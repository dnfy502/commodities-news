"""Context assembler (build order step 4).

The assembler reads only from SQLite and produces one bounded, citable
:class:`~commodities.models.ContextPack` per trigger.  It never calls an LLM,
never opens a socket and never writes to the database.
"""

from __future__ import annotations

from .assembler import (
    AssembledContext,
    TokenFit,
    build_context_pack,
    estimate_pack_tokens,
    estimate_tokens,
    fit_to_token_cap,
)
from .data import DataPoint, select_data_points, series_instruments
from .events import SelectedEvent, classify_event_time, select_events
from .prices import InstrumentMove, compute_other_moves
from .ranking import HeadlineCandidate, HeadlineSelection, select_headlines

__all__ = [
    "AssembledContext",
    "DataPoint",
    "HeadlineCandidate",
    "HeadlineSelection",
    "InstrumentMove",
    "SelectedEvent",
    "TokenFit",
    "build_context_pack",
    "classify_event_time",
    "compute_other_moves",
    "estimate_pack_tokens",
    "estimate_tokens",
    "fit_to_token_cap",
    "select_data_points",
    "select_events",
    "select_headlines",
    "series_instruments",
]
