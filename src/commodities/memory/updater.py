"""Incremental, budget-aware memory updater.

The updater is deliberately a normal cycle step, not a new CLI command:

1. sweep expired/stale facts (no LLM);
2. pick the next unprocessed, relevant news items (or bootstrap the most recent
   two weeks on a brand-new install);
3. ask the configured analyst model to emit ADD/CONFIRM/SUPERSEDE/EXPIRE ops;
4. validate and apply them, advance the cursor and re-render ``memory.md``.

A zero-item run makes no LLM call.  A run with the daily budget exhausted makes
no call and leaves the cursor untouched so the next day processes the backlog.
Every model invocation is recorded in ``agent_traces`` and the JSONL stream.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ..llm.traces import record_agent_trace
from ..models import ContractError, parse_json_object
from ..providers.llm import LLMRequest
from ..timeutil import parse_utc, resolve_now, to_utc_iso
from .render import render_memory_markdown
from .store import (
    FACT_SCOPES,
    apply_memory_ops,
    get_active_facts,
    get_last_processed_item_id,
    set_last_processed_item_id,
    sweep_memory_facts,
)

BATCH_SIZE = 20
#: Backdrop budget for the updater.  It must see the whole canonical memory,
#: not a short slice, or it cannot recognise existing facts and keeps ADDing
#: duplicates.  0 means unlimited.
DEFAULT_FACT_TOKEN_CAP = 20000
_RELEVANT_SQL = """
    SELECT i.id, i.title, i.description, i.pub_utc, i.first_seen_utc,
           i.commodities, i.themes, f.name AS feed_name
    FROM items i
    JOIN feeds f ON f.id = i.feed_id
    WHERE i.is_backlog = 0
      AND (i.commodities != '[]' OR i.themes != '[]')
    ORDER BY i.id ASC
"""

MEMORY_UPDATER_SYSTEM_PROMPT = """You maintain the dated fundamental memory for a commodity-market analyst.
Your facts are background context, not breaking news. Keep them concise and durable.

Rules:
- Return strict JSON only: {"ops": [...]}. No prose, no Markdown.
- Read EXISTING FACTS first; they are the canonical record. Never ADD a fact that paraphrases, restates or duplicates an existing active/stale fact, in the same scope or any other scope.
- One canonical fact per ongoing story. If a theme already exists (Fed stance, Strait of Hormuz tanker attacks, IEA crude surplus, USD strength), emit CONFIRM when it is unchanged or SUPERSEDE when the new item updates it. SUPERSEDE must replace the old fact with one tighter, merged summary; never ADD a parallel version.
- NO price-action recaps and NO price targets: never store an item that only describes a price move, percentage change, drawdown, weekly gain/loss, bear market, record high/low, or an analyst/bank price target. If an article contains a price move AND a real underlying cause, store ONLY the underlying causal fundamental.
- NO off-topic fluff: skip general equity/stock/media news, routine meetings with no policy decision, junior-miner early drill results, single pre-development studies, minor corporate/tenant deals, and domestic politics with no direct commodity supply, demand or policy impact.
- Resolve contradictions: when newer news reverses an existing fact (for example a central bank shifting from hold to hike, or a dollar rally stalling after a high), SUPERSEDE or EXPIRE the outdated fact so contradictory states never sit active side by side.
- Strict horizon criteria:
  * "structural": durable macro/supply/demand regimes likely still true 90+ days from now (central-bank policy stances, multi-year supply deficits or output declines, OPEC+ quota frameworks, tariffs/sanctions regimes, smelting/refining capacity ceilings).
  * "episodic": active dated incidents/disruptions lasting days to a few weeks (tanker attacks, port/shipping disruptions, strikes, weather outages, a single-week EIA build, active military escalations).
  * "transient": unconfirmed rumours or short-lived 1-3 day blips.
- Every ADD/SUPERSEDE summary must be a concise, self-contained sentence; source_item_id must be an id from this batch.
- Never invent a fact, number, date or id.
- scope must be one of MACRO, gold, silver, copper, crude.
- sentiment must be bullish, bearish, neutral or mixed.

Operations:
ADD        {"op": "ADD", "scope": "gold", "horizon": "structural", "sentiment": "bullish", "summary": "...", "source_item_id": 12}
CONFIRM    {"op": "CONFIRM", "id": 4}
SUPERSEDE  {"op": "SUPERSEDE", "id": 4, "scope": "crude", "horizon": "episodic", "sentiment": "bearish", "summary": "...", "source_item_id": 15}
EXPIRE     {"op": "EXPIRE", "id": 7}"""


@dataclass(frozen=True, slots=True)
class MemoryUpdateResult:
    """Outcome of one updater run, used by the cycle's ``StepResult``."""

    status: str
    items_processed: int = 0
    items_selected: int = 0
    batches: int = 0
    llm_calls: int = 0
    ops_applied: int = 0
    ops_skipped: int = 0
    facts_added: int = 0
    facts_confirmed: int = 0
    facts_superseded: int = 0
    facts_expired: int = 0
    swept: int = 0
    cursor: int | None = None
    markdown_path: Path | None = None
    markdown_written: bool = False
    budget_remaining_usd: float | None = None
    error: str = ""

    def counts(self) -> dict[str, int]:
        return {
            "items_selected": self.items_selected,
            "items_processed": self.items_processed,
            "batches": self.batches,
            "llm_calls": self.llm_calls,
            "ops_applied": self.ops_applied,
            "ops_skipped": self.ops_skipped,
            "facts_added": self.facts_added,
            "facts_confirmed": self.facts_confirmed,
            "facts_superseded": self.facts_superseded,
            "facts_expired": self.facts_expired,
            "swept": self.swept,
            "markdown_written": 1 if self.markdown_written else 0,
        }


def _memory_config(config: Any) -> Any:
    if config is None:
        raise ValueError("memory updater needs a config")
    memory = getattr(config, "memory", None)
    if memory is not None:
        return memory
    # Defensive for SimpleNamespace test configs built before the memory block.
    from ..config import MemoryConfig

    return MemoryConfig()


def _model(config: Any) -> str:
    llm = getattr(config, "llm", None)
    model = getattr(llm, "model_analyst", None) or getattr(llm, "analyst_model", None)
    if model:
        return str(model)
    models = getattr(config, "models", None)
    model = getattr(models, "analyst", None)
    return str(model) if model else "unknown-memory-model"


def _temperature(config: Any) -> float:
    llm = getattr(config, "llm", None)
    try:
        return float(getattr(llm, "temperature", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _max_tokens(config: Any) -> int:
    llm = getattr(config, "llm", None)
    try:
        return int(getattr(llm, "max_tokens", 4096) or 4096)
    except (TypeError, ValueError):
        return 4096


def _effective_utc(row: Mapping[str, Any]) -> datetime:
    for key in ("pub_utc", "first_seen_utc"):
        raw = row.get(key)
        if raw:
            try:
                return parse_utc(str(raw), field=f"items.{key}")
            except ValueError:
                continue
    return datetime.min.replace(tzinfo=timezone.utc)


def _relevant_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(_RELEVANT_SQL).fetchall()
    return [{key: row[key] for key in row.keys()} for row in rows]


def _select_items(
    conn: sqlite3.Connection,
    *,
    now: datetime,
    cursor: int | None,
    bootstrap: bool,
    bootstrap_days: int,
    bootstrap_max_items: int,
    max_items_per_cycle: int,
) -> list[dict[str, Any]]:
    rows = _relevant_rows(conn)
    if bootstrap:
        if bootstrap_max_items <= 0:
            return []
        start = now - timedelta(days=max(0, int(bootstrap_days)))
        window = [row for row in rows if start <= _effective_utc(row) <= now]
        # Most recent N by effective time, then chronological id order.
        window.sort(key=lambda row: (_effective_utc(row), int(row["id"])), reverse=True)
        chosen = window[:bootstrap_max_items]
        chosen.sort(key=lambda row: int(row["id"]))
        return chosen

    if cursor is None:
        return rows[: max(0, int(max_items_per_cycle))]
    selected = [row for row in rows if int(row["id"]) > cursor]
    return selected[: max(0, int(max_items_per_cycle))]


def _latest_item_id(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT MAX(id) AS latest FROM items").fetchone()
    if row is None or row["latest"] is None:
        return None
    return int(row["latest"])


def _facts_snapshot(
    conn: sqlite3.Connection,
    *,
    token_cap: int = DEFAULT_FACT_TOKEN_CAP,
    priority_scopes: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Return every active/stale fact, bounded only by the token budget.

    Never applies the old hard-coded ``limit=60``: that hid commodity facts
    behind a wall of MACRO/gold rows and made the updater ADD duplicates.
    When the budget is reached, scopes are consumed round-robin (batch scopes
    and MACRO first) so one scope cannot evict the others.
    """

    facts = get_active_facts(conn)
    records = [
        {
            "ref": f"M{int(fact['id'])}",
            "id": int(fact["id"]),
            "scope": fact["scope"],
            "horizon": fact["horizon"],
            "sentiment": fact["sentiment"],
            "status": fact["status"],
            "summary": fact["summary"],
            "last_confirmed_utc": fact["last_confirmed_utc"],
        }
        for fact in facts
    ]
    if token_cap <= 0:
        return records

    def cost(record: Mapping[str, Any]) -> int:
        return int(
            math.ceil(
                len(json.dumps(record, ensure_ascii=False, sort_keys=True))
                / 3.5
            )
        )

    total = sum(cost(record) for record in records)
    if total <= token_cap:
        return records

    groups: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        groups.setdefault(str(record["scope"]), []).append(record)
    order: list[str] = []
    for scope in (*priority_scopes, "MACRO", *FACT_SCOPES, *groups):
        if scope in groups and scope not in order:
            order.append(scope)

    selected: list[dict[str, Any]] = []
    spent = 0
    while True:
        progressed = False
        for scope in order:
            queue = groups.get(scope) or []
            if not queue:
                continue
            candidate = queue.pop(0)
            progressed = True
            candidate_cost = cost(candidate)
            if spent + candidate_cost > token_cap:
                continue
            selected.append(candidate)
            spent += candidate_cost
        if not progressed:
            break
    return selected


def _json_list(raw: Any) -> list[str]:
    """Decode a JSON list column defensively (legacy comma strings too)."""

    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set, frozenset)):
        values: Iterable[Any] = raw
    else:
        text = str(raw).strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = [part.strip() for part in text.split(",")]
        values = parsed if isinstance(parsed, (list, tuple)) else (parsed,)
    return [str(value).strip() for value in values if str(value).strip()]


def _batch_scopes(items: Sequence[Mapping[str, Any]]) -> list[str]:
    """Scopes touched by the current batch, MACRO included."""

    scopes: list[str] = []
    for item in items:
        for value in _json_list(item.get("commodities")):
            scope = "MACRO" if value.upper() == "MACRO" else value.lower()
            if scope in FACT_SCOPES and scope not in scopes:
                scopes.append(scope)
    if "MACRO" not in scopes:
        scopes.append("MACRO")
    return scopes


def build_memory_messages(
    conn: sqlite3.Connection,
    items: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
    token_cap: int = DEFAULT_FACT_TOKEN_CAP,
) -> tuple[str, str]:
    """Render the updater's system/user pair (deterministic for a batch)."""

    facts = _facts_snapshot(
        conn,
        token_cap=token_cap,
        priority_scopes=_batch_scopes(items),
    )
    item_payload = [
        {
            "id": int(item["id"]),
            "feed": str(item.get("feed_name") or ""),
            "pub_utc": item.get("pub_utc"),
            "first_seen_utc": item.get("first_seen_utc"),
            "commodities": item.get("commodities"),
            "themes": item.get("themes"),
            "title": str(item.get("title") or ""),
            "description": " ".join(str(item.get("description") or "").split())[:600],
        }
        for item in items
    ]
    user = (
        "MEMORY UPDATER — item batch\n"
        f"NOW: {to_utc_iso(now)}\n\n"
        "EXISTING FACTS (JSON):\n"
        + json.dumps(facts, ensure_ascii=False, sort_keys=True)
        + "\n\nITEMS TO PROCESS (JSON):\n"
        + json.dumps(item_payload, ensure_ascii=False, sort_keys=True)
        + "\n\nReturn {\"ops\": [...]} and nothing else."
    )
    return MEMORY_UPDATER_SYSTEM_PROMPT, user


def _prompt_record(system: str, user: str) -> dict[str, Any]:
    return {
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
    }


def _response_cost(response: Any) -> float:
    total = getattr(response, "total_cost_usd", None)
    if total is not None:
        try:
            return float(total)
        except (TypeError, ValueError):
            return 0.0
    try:
        return float(getattr(response, "cost_usd", 0.0) or 0.0) + float(
            getattr(response, "allowance_usd", 0.0) or 0.0
        )
    except (TypeError, ValueError):
        return 0.0


def _parse_ops(text: str) -> list[Any]:
    payload = parse_json_object(text, field_name="memory updater response")
    ops = payload.get("ops")
    if not isinstance(ops, list):
        raise ContractError("memory updater response must contain an 'ops' array")
    return ops


def _chunks(items: Sequence[Mapping[str, Any]], size: int) -> Iterable[Sequence[Mapping[str, Any]]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def run_memory_updater(
    conn: sqlite3.Connection,
    config: Any,
    transport: Any,
    now_utc: datetime | str,
    cycle_run_id: int | None = None,
    log_dir: str | Path | None = None,
    budget_remaining_usd: float | None = None,
    dry_run: bool = False,
) -> MemoryUpdateResult:
    """Sweep, process unprocessed relevant items and re-render the snapshot.

    ``transport`` is any object with ``complete_json(LLMRequest)`` — the real
    OpenCode client, the deterministic :class:`~commodities.providers.llm.StubLLM`
    or a test double.  The updater owns no HTTP code and no CLI surface.
    """

    now = resolve_now(now_utc, field="memory updater now")
    memory = _memory_config(config)
    model = _model(config)
    budget = None if budget_remaining_usd is None else float(budget_remaining_usd)
    markdown_path = Path(getattr(memory, "markdown_path", "var/state/memory.md")).expanduser()

    swept = sweep_memory_facts(
        conn,
        now,
        structural_stale_days=int(getattr(memory, "structural_stale_days", 45)),
    )

    cursor = get_last_processed_item_id(conn)
    fact_count = int(conn.execute("SELECT COUNT(*) AS n FROM memory_facts").fetchone()["n"])
    bootstrap = cursor is None and fact_count == 0

    selected = _select_items(
        conn,
        now=now,
        cursor=cursor,
        bootstrap=bootstrap,
        bootstrap_days=int(getattr(memory, "bootstrap_days", 14)),
        bootstrap_max_items=int(getattr(memory, "bootstrap_max_items", 60)),
        max_items_per_cycle=int(getattr(memory, "max_items_per_cycle", 40)),
    )

    def render_if_needed(force: bool = False) -> bool:
        if dry_run:
            return False
        if not force and not swept and markdown_path.is_file():
            return False
        render_memory_markdown(conn, now, markdown_path)
        return True

    if not selected:
        latest = _latest_item_id(conn)
        if latest is not None:
            set_last_processed_item_id(conn, latest, now)
            cursor = latest
        written = render_if_needed()
        return MemoryUpdateResult(
            status="skipped",
            swept=swept,
            cursor=cursor,
            markdown_path=markdown_path if written else markdown_path,
            markdown_written=written,
            budget_remaining_usd=budget,
        )

    if budget is not None and budget <= 0:
        written = render_if_needed()
        return MemoryUpdateResult(
            status="skipped",
            items_selected=len(selected),
            swept=swept,
            cursor=cursor,
            markdown_path=markdown_path,
            markdown_written=written,
            budget_remaining_usd=budget,
            error="",
        )

    totals = {
        "applied": 0,
        "skipped": 0,
        "added": 0,
        "confirmed": 0,
        "superseded": 0,
        "expired": 0,
    }
    processed = 0
    batches = 0
    llm_calls = 0
    written = False
    error = ""

    try:
        for batch in _chunks(selected, BATCH_SIZE):
            if budget is not None and budget <= 0:
                break

            system, user = build_memory_messages(
                conn,
                batch,
                now=now,
                token_cap=int(getattr(memory, "token_cap", DEFAULT_FACT_TOKEN_CAP)),
            )
            request = LLMRequest(
                system=system,
                user=user,
                model=model,
                temperature=_temperature(config),
                max_tokens=_max_tokens(config),
            )
            started = time.monotonic()
            try:
                response = transport.complete_json(request)
            except Exception as exc:  # noqa: BLE001 - record and stop safely
                latency_ms = int(round((time.monotonic() - started) * 1000))
                error = f"{type(exc).__name__}: {exc}"
                record_agent_trace(
                    conn,
                    agent_role="memory_updater",
                    model=model,
                    prompt=_prompt_record(system, user),
                    attempt=1,
                    response_text=None,
                    parsed=None,
                    verdict_or_ops="provider_error",
                    cost_usd=0.0,
                    latency_ms=latency_ms,
                    ok=False,
                    error=error,
                    cycle_run_id=cycle_run_id,
                    log_dir=log_dir,
                    now=now,
                )
                break

            latency_ms = int(round((time.monotonic() - started) * 1000))
            response_text = str(getattr(response, "text", "") or "")
            response_model = str(getattr(response, "model", "") or model)
            cost = _response_cost(response)
            if budget is not None:
                budget = max(0.0, budget - cost)
            llm_calls += 1

            try:
                ops = _parse_ops(response_text)
            except ContractError as exc:
                error = str(exc)
                record_agent_trace(
                    conn,
                    agent_role="memory_updater",
                    model=response_model,
                    prompt=_prompt_record(system, user),
                    attempt=1,
                    response_text=response_text,
                    parsed=None,
                    verdict_or_ops="parse_error",
                    input_tokens=int(getattr(response, "tokens_in", 0) or 0),
                    output_tokens=int(getattr(response, "tokens_out", 0) or 0),
                    cost_usd=cost,
                    latency_ms=latency_ms,
                    ok=False,
                    error=error,
                    cycle_run_id=cycle_run_id,
                    log_dir=log_dir,
                    now=now,
                )
                break

            parsed_payload = {"ops": ops}
            if dry_run:
                summary = {
                    "total": len(ops),
                    "applied": 0,
                    "skipped": len(ops),
                    "dry_run": 1,
                }
            else:
                item_pub_map = {
                    int(item["id"]): item.get("pub_utc") or item.get("first_seen_utc")
                    for item in batch
                }
                summary = apply_memory_ops(
                    conn,
                    ops,
                    valid_item_ids=[int(item["id"]) for item in batch],
                    item_pub_map=item_pub_map,
                    now_utc=now,
                    episodic_ttl_days=int(getattr(memory, "episodic_ttl_days", 14)),
                    transient_ttl_days=int(getattr(memory, "transient_ttl_days", 3)),
                )

            record_agent_trace(
                conn,
                agent_role="memory_updater",
                model=response_model,
                prompt=_prompt_record(system, user),
                attempt=1,
                response_text=response_text or None,
                parsed=parsed_payload,
                verdict_or_ops=summary,
                input_tokens=int(getattr(response, "tokens_in", 0) or 0),
                output_tokens=int(getattr(response, "tokens_out", 0) or 0),
                reasoning_tokens=int(getattr(response, "reasoning_tokens", 0) or 0),
                cost_usd=cost,
                latency_ms=latency_ms,
                ok=True,
                error=None,
                cycle_run_id=cycle_run_id,
                log_dir=log_dir,
                now=now,
            )

            batches += 1
            processed += len(batch)
            for key in totals:
                totals[key] += int(summary.get(key, 0) or 0)
            if not dry_run:
                highest = max(int(item["id"]) for item in batch)
                set_last_processed_item_id(conn, highest, now)
                cursor = highest
                written = render_if_needed(force=True) or written
    except Exception as exc:  # noqa: BLE001 - a broken batch must not crash the cycle
        error = f"{type(exc).__name__}: {exc}"

    status = "failed" if error else "ok"
    if error and batches == 0:
        status = "failed"
    if not error:
        written = render_if_needed() or written
    return MemoryUpdateResult(
        status=status,
        items_processed=processed,
        items_selected=len(selected),
        batches=batches,
        llm_calls=llm_calls,
        ops_applied=totals["applied"],
        ops_skipped=totals["skipped"],
        facts_added=totals["added"],
        facts_confirmed=totals["confirmed"],
        facts_superseded=totals["superseded"],
        facts_expired=totals["expired"],
        swept=swept,
        cursor=cursor,
        markdown_path=markdown_path,
        markdown_written=written,
        budget_remaining_usd=budget,
        error=error,
    )


__all__ = [
    "BATCH_SIZE",
    "DEFAULT_FACT_TOKEN_CAP",
    "MEMORY_UPDATER_SYSTEM_PROMPT",
    "MemoryUpdateResult",
    "build_memory_messages",
    "run_memory_updater",
]
