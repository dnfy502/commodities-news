"""Poller registry, enablement/status view and the due-scheduler.

The five sources have different schedules and legal status, but one interface:

    PollerResult = execute_poller(...)
    results = run_due_pollers(config, conn, now=..., dry_run=...)

``run_due_pollers`` reads ``config.pollers`` in order.  A disabled poller is
reported as skipped; an enabled poller is fetched only inside its schedule
window; one source's failure becomes a failed result and never stops the rest.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Mapping

from ..config import AppConfig, PollerConfig
from ..db import get_meta, set_meta
from ..logging_setup import get_logger
from ..timeutil import parse_utc, to_utc_iso
from .base import (
    MissingCredential,
    PollerBlocked,
    PollerError,
    PollerResult,
    PollerSkipped,
    Runner,
    default_now,
)
from .cme import run_cme
from .cftc import run_cftc
from .eia import EIA_API_KEY_ENV, run_eia
from .fred import FRED_API_KEY_ENV, FRED_NOTICE, run_fred_calendar
from .http import HttpClient
from .lme import LME_FALLBACK_ENV, run_lme
from .schedules import Schedule, ScheduleError, parse_schedule_text


@dataclass(frozen=True, slots=True)
class PollerDefinition:
    source: str
    default_name: str
    title: str
    schedule: Schedule
    allow_config_schedule: bool
    requires_env: str
    pass_api_key_env: bool
    series: tuple[str, ...]
    fixture: str
    runner: Runner
    static_status: str
    block_reason: str = ""
    notes: str = ""


@dataclass(frozen=True, slots=True)
class PollerInfo:
    name: str
    source: str
    enabled: bool
    schedule: Schedule
    configured_schedule: str
    schedule_note: str
    status: str
    requires_env: str
    series: tuple[str, ...]
    block_reason: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "source": self.source,
            "enabled": self.enabled,
            "schedule": self.schedule.describe(),
            "configured_schedule": self.configured_schedule,
            "schedule_note": self.schedule_note,
            "status": self.status,
            "requires_env": self.requires_env,
            "series": list(self.series),
            "block_reason": self.block_reason,
        }


POLLER_DEFINITIONS: dict[str, PollerDefinition] = {
    "eia": PollerDefinition(
        source="eia",
        default_name="eia_weekly_petroleum",
        title="EIA weekly US crude stocks (WCESTUS1)",
        schedule=Schedule.weekly(
            2,
            "10:30",
            "America/New_York",
            duration_minutes=90,
            interval_minutes=2,
            holiday_shift="eia",
            label="Wednesday release window",
        ),
        allow_config_schedule=False,
        requires_env=EIA_API_KEY_ENV,
        pass_api_key_env=True,
        series=("weekly_us_crude_stocks",),
        fixture="eia_wstk_WCESTUS1_2026-11-06.json",
        runner=run_eia,
        static_status="ready (free EIA key required)",
        notes="Published values and revisions only; EIA has no consensus or release timestamp.",
    ),
    "cftc": PollerDefinition(
        source="cftc",
        default_name="cftc_cot",
        title="CFTC Commitments of Traders (legacy, futures only)",
        schedule=Schedule.weekly(
            4,
            "15:30",
            "America/New_York",
            duration_minutes=90,
            interval_minutes=10,
            label="Friday COT release window",
        ),
        allow_config_schedule=False,
        requires_env="",
        pass_api_key_env=False,
        series=(
            "cot_gold_net",
            "cot_silver_net",
            "cot_copper_net",
            "cot_crude_net",
            "cot_gold_open_interest",
            "cot_silver_open_interest",
            "cot_copper_open_interest",
            "cot_crude_open_interest",
        ),
        fixture="cftc_cot_2026-11-10.json",
        runner=run_cftc,
        static_status="ready (no auth; public Socrata API)",
        notes="Keyed on contract codes 088691/084691/085692/067651; names drift.",
    ),
    "fred": PollerDefinition(
        source="fred",
        default_name="fred_release_calendar",
        title="FRED release calendar (dates only)",
        schedule=Schedule.daily("06:30", "Asia/Kolkata", duration_minutes=60),
        allow_config_schedule=True,
        requires_env=FRED_API_KEY_ENV,
        pass_api_key_env=True,
        series=("fred_release_calendar",),
        fixture="fred_release_dates_bundle_2026-11-18.json",
        runner=run_fred_calendar,
        static_status="ready (free FRED key required; dates only, no values)",
        notes=FRED_NOTICE,
    ),
    "lme": PollerDefinition(
        source="lme",
        default_name="lme_stocks",
        title="LME copper stocks (official blocked; Westmetall probationary)",
        schedule=Schedule.daily("09:15", "Europe/London", duration_minutes=60),
        allow_config_schedule=True,
        requires_env="",
        pass_api_key_env=False,
        series=("lme_copper_stocks_t", "lme_aluminium_stocks_t"),
        fixture="westmetall_2026-11-16.html",
        runner=run_lme,
        static_status="blocked: official LME Cloudflare 403; Westmetall fallback disabled (probationary)",
        block_reason="LME official site is behind a Cloudflare bot challenge",
        notes="Never bypass Cloudflare. Fallback opt-in: LME_WESTMETALL_FALLBACK=1.",
    ),
    "cme": PollerDefinition(
        source="cme",
        default_name="comex_registered_stocks",
        title="CME/COMEX warehouse stocks (hard-blocked)",
        schedule=Schedule.daily("18:30", "America/New_York", duration_minutes=60),
        allow_config_schedule=True,
        requires_env="",
        pass_api_key_env=False,
        series=("comex_gold_registered_oz", "comex_silver_registered_oz", "comex_copper_registered_t"),
        fixture="cmegroup_403.json",
        runner=run_cme,
        static_status="blocked: CME HTTP 403 anti-scraping notice; disabled by default",
        block_reason="CME returns HTTP 403 with an explicit anti-scraping notice",
        notes="No parser by design. A 200 would still be refused because the terms prohibit scripts.",
    ),
}

POLLER_ORDER = ("eia", "cftc", "fred", "lme", "cme")

#: ``schema_meta`` key holding the last *actual* attempt for a poller.  A
#: skipped, disabled or not-due call does not write it.
POLLER_LAST_PREFIX = "poller_last:"


def _poller_last_attempt(conn: sqlite3.Connection, name: str) -> datetime | None:
    raw = get_meta(conn, f"{POLLER_LAST_PREFIX}{name}")
    if not raw:
        return None
    try:
        return parse_utc(raw, field=f"schema_meta.{POLLER_LAST_PREFIX}{name}")
    except (TypeError, ValueError):
        # A corrupt operational marker must not stop the scheduler; treat it
        # as absent and let the next attempt rewrite it.
        return None


def _record_poller_attempt(conn: sqlite3.Connection, name: str, now: datetime) -> None:
    set_meta(conn, f"{POLLER_LAST_PREFIX}{name}", to_utc_iso(now), now=now)


def _first_config_poller(config: AppConfig, source: str) -> PollerConfig | None:
    for poller in config.pollers:
        if poller.source == source:
            return poller
    return None


def _synthetic_poller(definition: PollerDefinition) -> PollerConfig:
    return PollerConfig(
        name=definition.default_name,
        source=definition.source,
        schedule="",
        enabled=False,
        series=definition.series,
        api_key_env=definition.requires_env,
        notes=definition.notes,
    )


def effective_schedule(
    poller: PollerConfig,
    definition: PollerDefinition,
) -> tuple[Schedule, str]:
    """Return the schedule used for due checks plus a human note.

    Release-window sources (EIA, CFTC) own their windows in code because a
    stale free-text config string must not truncate the 90-minute release
    window.  The other three honour a parseable config schedule.
    """

    canonical = definition.schedule
    if not poller.schedule.strip():
        return canonical, "source not configured; using the code-owned schedule"
    try:
        parsed = parse_schedule_text(poller.schedule)
    except ScheduleError:
        return canonical, "config schedule text not understood; using the code-owned schedule"

    if definition.allow_config_schedule:
        note = "" if parsed.same_window(canonical) else "using config schedule"
        return parsed, note

    if parsed.same_window(canonical):
        return canonical, ""
    return (
        canonical,
        "config schedule differs from the code-owned release window; canonical window used "
        "(update config.yaml recommended; not applied)",
    )


def _static_status(definition: PollerDefinition, env: Mapping[str, str], requires_env: str) -> str:
    if definition.source == "lme" and _env_truthy(env, LME_FALLBACK_ENV):
        return (
            "blocked: official LME Cloudflare 403; Westmetall fallback ENABLED "
            "(probationary, permission unverified)"
        )
    if requires_env and not (env.get(requires_env) or "").strip():
        return f"not ready: key missing ({requires_env})"
    if requires_env:
        return "ready (key present; live check not performed)"
    return definition.static_status


def _env_truthy(env: Mapping[str, str], name: str) -> bool:
    return str(env.get(name, "")).strip().lower() in ("1", "true", "yes", "on")


def poller_info(config: AppConfig, poller: PollerConfig, *, env: Mapping[str, str] | None = None) -> PollerInfo:
    source_env = os.environ if env is None else env
    definition = POLLER_DEFINITIONS.get(poller.source)
    if definition is None:
        return PollerInfo(
            name=poller.name,
            source=poller.source,
            enabled=poller.enabled,
            schedule=Schedule.daily("00:00", "UTC", duration_minutes=1),
            configured_schedule=poller.schedule,
            schedule_note="unknown source; no schedule",
            status=f"failed: unknown source {poller.source!r}",
            requires_env=poller.api_key_env,
            series=poller.series,
        )
    schedule, note = effective_schedule(poller, definition)
    requires_env = poller.api_key_env or definition.requires_env
    return PollerInfo(
        name=poller.name,
        source=poller.source,
        enabled=poller.enabled,
        schedule=schedule,
        configured_schedule=poller.schedule,
        schedule_note=note,
        status=_static_status(definition, source_env, requires_env),
        requires_env=requires_env,
        series=definition.series,
        block_reason=definition.block_reason,
    )


def poller_infos(config: AppConfig, *, env: Mapping[str, str] | None = None) -> list[PollerInfo]:
    """Every registry source plus any unknown configured poller, stable order."""

    infos: list[PollerInfo] = []
    for source in POLLER_ORDER:
        definition = POLLER_DEFINITIONS[source]
        configured = _first_config_poller(config, source)
        infos.append(poller_info(config, configured or _synthetic_poller(definition), env=env))
    known = set(POLLER_DEFINITIONS)
    for poller in config.pollers:
        if poller.source not in known:
            infos.append(poller_info(config, poller, env=env))
    return infos


def _result_from_exception(name: str, exc: BaseException, *, fetched_at: datetime) -> PollerResult:
    if isinstance(exc, PollerBlocked):
        return PollerResult(
            name=name,
            status="blocked",
            detail=f"{exc.reason}; no observations written",
            error=exc.reason,
            fetched_at=fetched_at,
        )
    if isinstance(exc, MissingCredential):
        return PollerResult(name=name, status="skipped", detail=str(exc), error=str(exc), fetched_at=fetched_at)
    if isinstance(exc, PollerSkipped):
        return PollerResult(name=name, status="skipped", detail=str(exc), error=str(exc), fetched_at=fetched_at)
    if isinstance(exc, PollerError):
        return PollerResult(
            name=name,
            status="failed",
            detail="poller failed; no observations written for this source",
            error=str(exc),
            fetched_at=fetched_at,
        )
    return PollerResult(
        name=name,
        status="failed",
        detail="unexpected poller failure; no observations written for this source",
        error=f"{type(exc).__name__}: {exc}",
        fetched_at=fetched_at,
    )


def execute_poller(
    config: AppConfig,
    poller: PollerConfig,
    conn: sqlite3.Connection,
    *,
    now: str | datetime | None = None,
    dry_run: bool = False,
    fixture: bytes | str | None = None,
    http: HttpClient | None = None,
    name: str | None = None,
) -> PollerResult:
    """Run one configured poller, converting any source error to a result.

    This is the explicit ``--poll NAME`` path and the body of
    :func:`run_due_pollers`.  It never raises for a source-level problem.
    """

    instant = default_now(now)
    label = name or poller.name
    definition = POLLER_DEFINITIONS.get(poller.source)
    if definition is None:
        return PollerResult(
            name=label,
            status="failed",
            detail="unknown poller source; nothing was fetched",
            error=f"unknown source {poller.source!r}; configured sources: {', '.join(POLLER_ORDER)}",
            fetched_at=instant,
        )

    kwargs: dict[str, object] = {
        "now": instant,
        "dry_run": dry_run,
        "fixture": fixture,
        "http": http,
        "name": label,
    }
    if definition.pass_api_key_env:
        kwargs["api_key_env"] = poller.api_key_env or definition.requires_env
    try:
        result = definition.runner(conn, **kwargs)  # type: ignore[arg-type]
        if not isinstance(result, PollerResult):
            raise TypeError(
                f"{definition.source} runner returned {type(result).__name__}, expected PollerResult"
            )
        return result
    except Exception as exc:  # noqa: BLE001 - one source must not stop the others
        return _result_from_exception(label, exc, fetched_at=instant)


def run_due_pollers(
    config: AppConfig,
    conn: sqlite3.Connection,
    *,
    now: str | datetime | None = None,
    dry_run: bool = False,
    logger: object | None = None,
    http: HttpClient | None = None,
    only: str | None = None,
) -> list[PollerResult]:
    """Run every enabled poller whose schedule window contains ``now``.

    ``only`` restricts the run to one configured poller name or source (for
    example ``eia`` or ``cftc``); it never bypasses the schedule window, so a
    short timer cannot make a source exceed its configured cadence.

    Two gates apply to every caller (the 30-minute cycle and the dedicated
    timers): the release window must contain ``now`` **and** at least
    ``Schedule.minimum_interval_minutes`` must have elapsed since the last
    actual attempt.  The last attempt is persisted in ``schema_meta`` under
    ``poller_last:<name>`` on every real attempt, including one that finds no
    new row.  A skipped, disabled or not-due run leaves the marker untouched,
    so a dry run does not consume the interval either.  Returns the results
    for the selected pollers, including skipped ones, so a heartbeat or CLI
    can explain why a source produced nothing.  A failure is recorded and the
    loop continues.
    """

    instant = default_now(now)
    log = logger or get_logger("pollers")
    results: list[PollerResult] = []
    target = str(only).strip().casefold() if only else ""

    for poller in config.pollers:
        if target and target not in {poller.name.casefold(), poller.source.casefold()}:
            continue
        definition = POLLER_DEFINITIONS.get(poller.source)
        if definition is None:
            results.append(execute_poller(config, poller, conn, now=instant, dry_run=dry_run, http=http))
            continue

        if not poller.enabled:
            results.append(
                PollerResult(
                    name=poller.name,
                    status="skipped",
                    detail=(
                        "disabled in config; nothing fetched. "
                        f"Enable only after a live fetch test passes. {definition.static_status}"
                    ),
                    fetched_at=instant,
                )
            )
            continue

        schedule, _note = effective_schedule(poller, definition)
        if not schedule.is_due(instant):
            try:
                upcoming = schedule.describe(instant)
            except ScheduleError:
                upcoming = "schedule unavailable"
            results.append(
                PollerResult(
                    name=poller.name,
                    status="skipped",
                    detail=f"not due; next window: {upcoming}",
                    fetched_at=instant,
                )
            )
            continue

        minimum = schedule.minimum_interval_minutes
        last_attempt = _poller_last_attempt(conn, poller.name)
        if last_attempt is not None:
            elapsed = instant - last_attempt
            if elapsed < timedelta(minutes=minimum):
                elapsed_minutes = max(0, int(elapsed.total_seconds() // 60))
                results.append(
                    PollerResult(
                        name=poller.name,
                        status="skipped",
                        detail=(
                            f"not due; last attempt {to_utc_iso(last_attempt)} "
                            f"({elapsed_minutes}m ago), minimum interval {minimum}m"
                        ),
                        fetched_at=instant,
                    )
                )
                continue

        log.info("poll due name=%s source=%s now=%s", poller.name, poller.source, to_utc_iso(instant))
        # Record before the fetch: this is an actual attempt even when the
        # source returns no new rows or fails.  A dry run is a preview and
        # must not consume the real interval.
        if not dry_run:
            _record_poller_attempt(conn, poller.name, instant)
        result = execute_poller(
            config,
            poller,
            conn,
            now=instant,
            dry_run=dry_run,
            http=http,
        )
        results.append(result)
        log.info(
            "poll done name=%s status=%s observations=%s events=%s",
            result.name,
            result.status,
            result.observations_written,
            result.events_written,
        )

    return results


def find_poller(config: AppConfig, target: str) -> tuple[PollerConfig, PollerDefinition]:
    """Resolve ``--poll`` by config name or by source short name."""

    for poller in config.pollers:
        if poller.name == target:
            definition = POLLER_DEFINITIONS.get(poller.source)
            if definition is None:
                raise PollerError(f"poller {target!r} has unknown source {poller.source!r}")
            return poller, definition

    if target in POLLER_DEFINITIONS:
        definition = POLLER_DEFINITIONS[target]
        configured = _first_config_poller(config, target)
        return configured or _synthetic_poller(definition), definition

    known = ", ".join(poller.name for poller in config.pollers) or "(none configured)"
    raise PollerError(f"unknown poller {target!r}; configured: {known}; sources: {', '.join(POLLER_ORDER)}")


__all__ = [
    "POLLER_DEFINITIONS",
    "POLLER_ORDER",
    "PollerDefinition",
    "PollerInfo",
    "effective_schedule",
    "execute_poller",
    "find_poller",
    "poller_info",
    "poller_infos",
    "run_due_pollers",
]
