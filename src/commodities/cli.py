"""Command-line entry point.

Commands::

    commodities init-db [--db PATH]
    commodities cycle [--event-only] [--dry-run|--live] [--now ISO]
    commodities pollers --due [--dry-run|--live]
    commodities brief --kind morning|evening [--dry-run|--live]
    commodities heartbeat [--always] [--dry-run|--live]
    commodities replay ANALYSIS_ID [--allow-model-change] [--dry-run|--live]
    commodities backup [--backup-dir PATH] [--keep N]
    commodities kite-login [--print-url-only]
    commodities demo [--db PATH] [--outbox PATH] [--now ISO]
    commodities doctor [--dry-run]
    commodities eval [report|bakeoff]

Global flags work before or after the subcommand: ``--config``, ``--db``,
``--dry-run``, ``--live``, ``--now``, ``--log-level``.  ``--dry-run`` and
``--live`` are mutually exclusive; ``--live`` never silently overrides an
explicit dry run.  ``brief``, ``heartbeat`` and ``replay`` default to dry-run.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import sqlite3
import stat
import sys
import tempfile
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from . import __version__
from .config import AppConfig, ConfigError, config_root, load_config
from .db import (
    SCHEMA_VERSION,
    SchemaError,
    connect,
    get_trigger,
    init_db,
    open_initialized,
    schema_version,
)
from .jobs.cycle import build_alert_message, run_cycle
from .logging_setup import get_logger, setup_logging
from .models import ContextPack, Trigger
from .secrets import (
    ENV_FILE_VAR,
    SecretError,
    Secrets,
    audit_env_file,
    load_env_files,
    redact as redact_secrets,
    resolve_env_file,
)
from .timeutil import TimeParseError, parse_utc, resolve_now

_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

_PHASE2_ENV = ("KITE_API_KEY", "KITE_API_SECRET", "KITE_ACCESS_TOKEN")
_PHASE6_ENV = ("GMAIL_USER", "GMAIL_APP_PASSWORD", "MAIL_FROM", "MAIL_TO", "MAIL_CC")
_PHASE7_ENV = ("EIA_API_KEY", "FRED_API_KEY")

ENV_FILE_PATH = resolve_env_file() or Path("~/.config/commodities-news/env").expanduser()


def _add_common(parser: argparse.ArgumentParser) -> None:
    # SUPPRESS lets a value given before the subcommand survive when the same
    # flag is absent after it (argparse would otherwise overwrite it with None).
    parser.add_argument(
        "--config",
        metavar="PATH",
        default=argparse.SUPPRESS,
        help="config YAML (default: $COMMODITIES_CONFIG or config/config.yaml)",
    )
    parser.add_argument(
        "--db",
        metavar="PATH",
        default=argparse.SUPPRESS,
        help="SQLite database path (overrides paths.db / $COMMODITIES_DB)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=argparse.SUPPRESS,
        help="do everything except send or mutate external state",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        default=argparse.SUPPRESS,
        help="allow sends/network writes (never combined with --dry-run)",
    )
    parser.add_argument(
        "--now",
        metavar="ISO8601",
        default=argparse.SUPPRESS,
        help="pin the job clock, e.g. 2026-11-18T03:19:00Z (reproducible runs)",
    )
    parser.add_argument(
        "--log-level",
        choices=_LOG_LEVELS,
        default=argparse.SUPPRESS,
        help="stderr/file log level (default: INFO)",
    )
    parser.add_argument(
        "--env-file",
        metavar="PATH",
        default=argparse.SUPPRESS,
        help=f"env file with secrets (default: ${ENV_FILE_VAR}, the user env file, then .env)",
    )


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    _add_common(common)

    parser = argparse.ArgumentParser(
        prog="commodities",
        description="Verified explanations for gold, silver, copper and crude moves.",
        parents=[common],
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    init = subparsers.add_parser(
        "init-db",
        parents=[common],
        help="create or migrate the SQLite schema",
        description="Create/migrate the SQLite schema. Idempotent; v1 upgrades in place.",
    )
    init.set_defaults(handler="init-db")

    doctor = subparsers.add_parser(
        "doctor",
        parents=[common],
        help="check config, DB schema, env presence, pollers, outbox, Kite token",
        description=(
            "Diagnose the installation. Reports environment variables as set/missing only; "
            "never prints a value. Exit 0 means no hard failure."
        ),
    )
    doctor.set_defaults(handler="doctor")

    cycle = subparsers.add_parser(
        "cycle",
        parents=[common],
        help="run one full cycle (prices, news, pollers, events, context, LLM, mail)",
        description=(
            "Run every ordered cycle hook once. A dry run reads but writes no price/news/poller "
            "rows and never sends; mail is written as .eml. One run_log row is always written."
        ),
    )
    cycle.add_argument(
        "--event-only",
        action="store_true",
        help="five-minute release path: prices, Fed feeds, event triggers, context, LLM, mail",
    )
    cycle.set_defaults(handler="cycle")

    pollers = subparsers.add_parser(
        "pollers",
        parents=[common],
        help="run due structured-data pollers (EIA, CFTC, FRED, LME, CME)",
        description=(
            "Run every enabled poller whose release window contains --now. "
            "The poller checks its own window, so an off-window run is a cheap no-op."
        ),
    )
    pollers.add_argument("--due", action="store_true", help="run every enabled poller that is due")
    pollers.add_argument(
        "--only",
        metavar="NAME",
        help="with --due, run only this poller (config name or source: eia, cftc, fred, lme, cme)",
    )
    pollers.set_defaults(handler="pollers")

    brief = subparsers.add_parser(
        "brief",
        parents=[common],
        help="render and send/write a morning or evening brief (default dry-run)",
        description="Render the fixed-shape brief from stored facts. No LLM call.",
    )
    brief.add_argument("--kind", choices=("morning", "evening"), default="morning")
    brief.set_defaults(handler="brief")

    heartbeat = subparsers.add_parser(
        "heartbeat",
        parents=[common],
        help="inspect health and send/write a health email (default dry-run)",
        description="Send only when a problem exists unless --always is given.",
    )
    heartbeat.add_argument(
        "--always", action="store_true", help="send the compact health note even on a quiet day"
    )
    heartbeat.set_defaults(handler="heartbeat")

    replay = subparsers.add_parser(
        "replay",
        parents=[common],
        help="re-run an analysis from its stored context pack and write an .eml",
        description=(
            "Rebuild the stored context pack, run the current LLM clients, render the alert "
            "to the outbox and never send it."
        ),
    )
    replay.add_argument("analysis_id", nargs="?", metavar="ANALYSIS_ID", help="analyses.id to replay")
    replay.add_argument(
        "--allow-model-change",
        action="store_true",
        help="replay even when the stored analyst/verifier model differs from the configured one",
    )
    replay.add_argument(
        "--show-requests",
        action="store_true",
        help="print the stored per-attempt request audit (system/user prompts, hashes) and exit",
    )
    replay.set_defaults(handler="replay")

    backup = subparsers.add_parser(
        "backup",
        parents=[common],
        help="take a verified online SQLite backup",
        description="Delegate to scripts/backup_db.py: online copy, integrity check, 0600 mode.",
    )
    backup.add_argument("--backup-dir", metavar="PATH", default=None)
    backup.add_argument("--keep", type=int, default=14, metavar="N")
    backup.set_defaults(handler="backup")

    kite = subparsers.add_parser(
        "kite-login",
        parents=[common],
        help="interactive Kite request_token -> access_token login",
        description=(
            "Print the Kite login URL, listen on 127.0.0.1 for the redirect, exchange the "
            "request token and write only KITE_ACCESS_TOKEN to the 0600 env file."
        ),
    )
    kite.add_argument("--print-url-only", action="store_true", help="print the login URL and exit")
    kite.add_argument("--port", type=int, default=8080, help="local callback port (default 8080)")
    kite.set_defaults(handler="kite-login")

    demo = subparsers.add_parser(
        "demo",
        parents=[common],
        help="offline no-key demo: seed a day, run the cycle, brief and heartbeat",
        description="No network, no keys, no sends. Writes alert/brief/health .eml files.",
    )
    demo.add_argument("--outbox", metavar="PATH", default=None)
    demo.set_defaults(handler="demo")

    evaluation = subparsers.add_parser(
        "eval",
        parents=[common],
        help="read-only evaluation report or feed bake-off (delegates to commodities.eval)",
        description=(
            "Build the phase-9 report or per-feed bake-off from stored rows. "
            "Read-only; never writes or migrates the DB."
        ),
    )
    evaluation.add_argument(
        "mode",
        nargs="?",
        choices=("report", "bakeoff"),
        default="report",
        metavar="MODE",
        help="report (default) or bakeoff",
    )
    evaluation.add_argument("--days", type=int, default=14, metavar="N")
    output = evaluation.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="emit JSON instead of Markdown")
    output.add_argument("--markdown", action="store_true", help="emit Markdown (default)")
    evaluation.add_argument("--out", metavar="FILE", default=None)
    evaluation.set_defaults(handler="eval")

    return parser


def _resolve_options(args: argparse.Namespace) -> tuple[str | None, str | None, bool, bool, str | None, str, str | None]:
    return (
        getattr(args, "config", None),
        getattr(args, "db", None),
        bool(getattr(args, "dry_run", False)),
        bool(getattr(args, "live", False)),
        getattr(args, "now", None),
        getattr(args, "log_level", "INFO"),
        getattr(args, "env_file", None),
    )


def _resolve_mode(args: argparse.Namespace, *, default_dry_run: bool) -> bool:
    dry = bool(getattr(args, "dry_run", False))
    live = bool(getattr(args, "live", False))
    if dry and live:
        raise ValueError("--dry-run and --live are mutually exclusive; choose one")
    if live:
        return False
    if dry:
        return True
    return default_dry_run


def _load_config(config_arg: str | None, env_file: str | None = None) -> AppConfig:
    return load_config(config_arg, env_file=env_file)


def _load_environment(env_file: str | None) -> None:
    """Load secrets before any command that reads the environment directly."""

    load_env_files(env_file, require_explicit=True)


def _setup_logging(config: AppConfig | None, level: str, *, file_logging: bool = True) -> None:
    setup_logging(
        level=level,
        log_dir=config.paths.log_dir if (config is not None and file_logging) else None,
        console=True,
    )


def _db_path(config: AppConfig, override: str | None) -> Path:
    if override:
        if override == ":memory:":
            return Path(":memory:")
        return Path(override).expanduser().resolve()
    return config.paths.db


def _open_job_db(config: AppConfig, db_override: str | None) -> tuple[sqlite3.Connection | None, int]:
    path = _db_path(config, db_override)
    if str(path) == ":memory:":
        print("error: this command needs a file database; :memory: would vanish", file=sys.stderr)
        return None, 2
    if not path.exists():
        print(
            f"error: database not found: {path}. Run: commodities init-db --db {path}",
            file=sys.stderr,
        )
        return None, 2
    try:
        return open_initialized(path), 0
    except (OSError, sqlite3.Error, SchemaError) as exc:
        print(f"error: database could not be opened: {exc}", file=sys.stderr)
        return None, 2


# ---------------------------------------------------------------------------
# init-db
# ---------------------------------------------------------------------------


def _cmd_init_db(config: AppConfig | None, db_override: str | None, dry_run: bool) -> int:
    if config is None and not db_override:
        print("error: no config available and no --db path given", file=sys.stderr)
        return 2
    if config is not None:
        path = _db_path(config, db_override)
    elif db_override == ":memory:":
        path = Path(":memory:")
    else:
        path = Path(db_override).expanduser().resolve()  # type: ignore[arg-type]

    if dry_run:
        print(f"dry-run: would initialize database {path} (schema v{SCHEMA_VERSION}, WAL)")
        return 0

    try:
        connection = init_db(path)
    except (OSError, sqlite3.Error, SchemaError) as exc:
        print(f"error: could not initialize database {path}: {exc}", file=sys.stderr)
        return 1
    try:
        version = schema_version(connection)
        journal = connection.execute("PRAGMA journal_mode").fetchone()[0]
        foreign_keys = connection.execute("PRAGMA foreign_keys").fetchone()[0]
    finally:
        connection.close()
    print(f"initialized database {path} (schema v{version}, journal={journal}, foreign_keys={bool(foreign_keys)})")
    return 0


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Check:
    name: str
    status: str  # ok | warn | fail | note
    detail: str


def _probe_file_writable(path: Path, *, dry_run: bool) -> tuple[bool, str]:
    """Probe a SQLite *file*: dry-run permissions or a real BEGIN IMMEDIATE."""

    if dry_run:
        if path.exists():
            writable = os.access(path, os.W_OK)
            return writable, "writable" if writable else "not writable"
        parent = path.parent
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        writable = os.access(parent, os.W_OK)
        return writable, f"would create under {parent}" if writable else f"{parent} is not writable"

    connection = connect(path, create=False)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.rollback()
    finally:
        connection.close()
    return True, "write probe succeeded"


def _probe_directory_writable(path: Path, *, dry_run: bool) -> tuple[bool, str]:
    """Probe an output *directory* without ever treating it as a database."""

    if dry_run:
        if path.exists():
            if not path.is_dir():
                return False, "not a directory"
            writable = os.access(path, os.W_OK)
            return writable, "writable" if writable else "not writable"
        parent = path.parent
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        writable = os.access(parent, os.W_OK)
        return writable, f"would create under {parent}" if writable else f"{parent} is not writable"

    if not path.exists():
        return False, "directory does not exist"
    if not path.is_dir():
        return False, "not a directory"
    if not os.access(path, os.W_OK):
        return False, "not writable"
    try:
        descriptor, name = tempfile.mkstemp(prefix=".commodities-doctor-", dir=str(path))
        os.close(descriptor)
        os.unlink(name)
    except OSError as exc:
        return False, f"not writable: {exc}"
    return True, "writable (temp file created and removed)"


def _kite_token_check(env_file: str | None = None) -> _Check:
    secrets = Secrets()
    if secrets.get("KITE_ACCESS_TOKEN").strip():
        return _Check("kite token", "ok", "KITE_ACCESS_TOKEN is set (value is never printed)")
    path = resolve_env_file(env_file) or ENV_FILE_PATH
    if not path.exists():
        return _Check(
            "kite token",
            "note",
            f"no KITE_ACCESS_TOKEN in the environment and no file at {path}; run: commodities kite-login",
        )
    try:
        info = path.stat()
    except OSError as exc:
        return _Check("kite token", "warn", f"{path}: {exc}")
    import time

    age_hours = max(0.0, (time.time() - info.st_mtime) / 3600.0)
    mode = stat.S_IMODE(info.st_mode)
    detail = f"{path} present, {age_hours:.1f}h old, mode {mode:04o}"
    if mode & 0o077:
        return _Check("kite token", "warn", detail + " (expected 0600)")
    if age_hours > 30:
        return _Check("kite token", "warn", detail + " (likely expired; Kite tokens die daily)")
    return _Check("kite token", "ok", detail)


def _env_file_checks(config: AppConfig, env_file: str | None) -> list[_Check]:
    """Report env-file permissions and key coverage without printing values."""

    path = resolve_env_file(env_file, repo_root=config_root(config.config_path))
    required = set(config.required_env_names())
    used = set(required)
    used.update(_PHASE2_ENV)
    used.update(_PHASE6_ENV)
    used.update(_PHASE7_ENV)
    used.update({"KITE_USER_ID", "KITE_PASSWORD", "KITE_TOTP_KEY"})
    used.update({"MAIL_FROM", "MAIL_TO", "MAIL_CC"})
    used.update({"COMMODITIES_DB", "COMMODITIES_CONFIG", ENV_FILE_VAR})

    if path is None:
        return [
            _Check(
                "env file",
                "note",
                "none found (env vars may still be exported by the shell or systemd)",
            )
        ]
    audit = audit_env_file(path, required=required, used=used)
    if not audit.exists:
        return [_Check("env file", "note", f"{path} does not exist")]

    mode = f"{audit.file_mode:04o}" if audit.file_mode is not None else "unknown"
    dir_mode = f"{audit.dir_mode:04o}" if audit.dir_mode is not None else "unknown"
    checks = [
        _Check(
            "env file",
            "ok" if not audit.problems else "warn",
            f"{path} (file {mode}, dir {dir_mode}); values are never printed",
        )
    ]
    if audit.problems:
        checks.append(_Check("env file perms", "warn", "; ".join(audit.problems)))
    if audit.unknown_keys:
        checks.append(
            _Check(
                "env file keys",
                "warn",
                "unknown key(s): " + ", ".join(audit.unknown_keys),
            )
        )
    if audit.unused_keys:
        checks.append(
            _Check(
                "env file unused",
                "warn",
                "not used by this configuration: " + ", ".join(audit.unused_keys),
            )
        )
    if audit.missing_keys:
        checks.append(
            _Check(
                "env file missing",
                "warn",
                "required key(s) absent: " + ", ".join(audit.missing_keys),
            )
        )
    return checks


def _cmd_doctor(config: AppConfig, db_override: str | None, dry_run: bool, env_file: str | None = None) -> int:
    checks: list[_Check] = []
    checks.append(_Check("config", "ok", str(config.config_path)))
    checks.append(_Check("timezone", "ok", config.schedule.timezone))

    db_path = _db_path(config, db_override)
    db_version: int | None = None
    if str(db_path) == ":memory:":
        checks.append(_Check("database", "fail", ":memory: is not usable by doctor; pass a file --db"))
    elif not db_path.exists():
        checks.append(
            _Check(
                "database",
                "fail",
                f"{db_path} does not exist; run: commodities init-db --db {db_path}",
            )
        )
    else:
        try:
            ok, detail = _probe_file_writable(db_path, dry_run=dry_run)
            connection = connect(db_path, create=False)
            try:
                db_version = schema_version(connection)
                journal = connection.execute("PRAGMA journal_mode").fetchone()[0]
                foreign_keys = connection.execute("PRAGMA foreign_keys").fetchone()[0]
            finally:
                connection.close()
            if db_version is None:
                checks.append(_Check("database", "fail", f"{db_path}: no schema; run init-db"))
            else:
                state = "ok" if ok and db_version == SCHEMA_VERSION else ("fail" if not ok else "warn")
                checks.append(
                    _Check(
                        "database",
                        state,
                        f"{db_path}: schema v{db_version}, journal={journal}, "
                        f"foreign_keys={bool(foreign_keys)}, {detail}",
                    )
                )
        except (OSError, sqlite3.Error, SchemaError) as exc:
            checks.append(_Check("database", "fail", f"{db_path}: {exc}"))

    if db_version is not None:
        checks.append(
            _Check(
                "schema",
                "ok" if db_version == SCHEMA_VERSION else "warn",
                f"v{db_version} (current v{SCHEMA_VERSION})"
                + ("" if db_version == SCHEMA_VERSION else "; run init-db to migrate"),
            )
        )

    enabled = len(config.enabled_feeds())
    total = len(config.feeds)
    checks.append(
        _Check(
            "feeds",
            "ok" if enabled else "warn",
            f"{enabled} enabled / {total} configured",
        )
    )
    checks.append(_Check("instruments", "ok", ", ".join(config.instruments)))

    provider = config.llm.provider
    verifier_state = "on" if config.llm.verifier_enabled else "off"
    if provider == "stub":
        llm_state = "ok"
        llm_detail = (
            f"stub ({config.llm.model_analyst} / {config.llm.model_verifier}); "
            f"verifier {verifier_state}; no key, no network"
        )
    else:
        present = bool(os.environ.get(config.llm.api_key_env, "").strip())
        llm_state = "ok" if present else "warn"
        llm_detail = (
            f"{provider} {config.llm.model_analyst} / {config.llm.model_verifier}; "
            f"verifier {verifier_state}; "
            f"{config.llm.api_key_env} " + ("set" if present else "MISSING (value is never printed)")
        )
    checks.append(_Check("llm", llm_state, llm_detail))

    mail_provider = config.mail.provider
    mail_state = "ok" if mail_provider == "smtp" or config.mail.configured_provider != "auto" else "note"
    checks.append(
        _Check(
            "mail",
            mail_state,
            f"provider {mail_provider} (configured {config.mail.configured_provider}); "
            f"{len(config.recipients.to)} recipient(s); --dry-run forces null",
        )
    )

    prices = config.prices
    if prices.provider == "csv":
        exists = prices.fixtures_dir.is_dir()
        checks.append(
            _Check(
                "prices",
                "ok" if exists else "warn",
                f"csv fixtures {prices.fixtures_dir}" + ("" if exists else " (missing)"),
            )
        )
    else:
        checks.append(
            _Check(
                "prices",
                "ok",
                f"kite (underlyings: "
                + ", ".join(
                    f"{name}={cfg.kite_underlying or cfg.kite_symbol}"
                    for name, cfg in config.instruments.items()
                )
                + ")",
            )
        )

    enabled_pollers = [poller for poller in config.pollers if poller.enabled]
    names = ", ".join(poller.name for poller in enabled_pollers) or "none"
    checks.append(
        _Check(
            "pollers",
            "ok" if enabled_pollers else "note",
            f"{len(enabled_pollers)}/{len(config.pollers)} enabled: {names}",
        )
    )

    outbox_ok, outbox_detail = _probe_directory_writable(config.paths.outbox_dir, dry_run=dry_run)
    checks.append(
        _Check(
            "outbox",
            "ok" if outbox_ok else "warn",
            f"{config.paths.outbox_dir}: {outbox_detail}",
        )
    )
    checks.append(_kite_token_check(env_file))
    checks.extend(_env_file_checks(config, env_file))

    required = set(config.required_env_names())
    for name in config.required_env_names():
        present = bool(os.environ.get(name))
        checks.append(
            _Check(
                f"env {name}",
                "ok" if present else "warn",
                "set" if present else "MISSING (value is never printed)",
            )
        )
    for name in (*_PHASE2_ENV, *_PHASE6_ENV, *_PHASE7_ENV):
        if name in required:
            continue
        present = bool(os.environ.get(name))
        checks.append(
            _Check(
                f"env {name}",
                "ok" if present else "note",
                ("set" if present else "not set") + " (optional for this configuration)",
            )
        )

    checks.append(
        _Check(
            "network",
            "note",
            "feed reachability depends on this host's DNS/network; "
            "run smoke_test.py here before trusting feed verdicts",
        )
    )
    if dry_run:
        checks.append(_Check("dry-run", "note", "no write probe, no network, no email"))

    width = max(len(check.name) for check in checks)
    print(f"commodities doctor{' (dry-run)' if dry_run else ''}")
    for check in checks:
        print(f"  {check.name:<{width}}  {check.status:<4}  {check.detail}")

    failures = sum(1 for check in checks if check.status == "fail")
    warnings = sum(1 for check in checks if check.status == "warn")
    notes = sum(1 for check in checks if check.status == "note")
    result = "OK" if failures == 0 else "FAILED"
    extras = ", ".join(
        part
        for part in (
            f"{warnings} warning{'s' if warnings != 1 else ''}" if warnings else "",
            f"{notes} note{'s' if notes != 1 else ''}" if notes else "",
        )
        if part
    )
    print(f"result: {result}" + (f" ({extras})" if extras else ""))
    return 0 if failures == 0 else 1


# ---------------------------------------------------------------------------
# pollers
# ---------------------------------------------------------------------------


def _cmd_pollers(
    config: AppConfig,
    db_override: str | None,
    *,
    due: bool,
    dry_run: bool,
    now: str | None,
    only: str | None = None,
) -> int:
    """Run due structured pollers against the configured database.

    Every poller checks its own release window, so the two-minute EIA timer and
    the ten-minute CFTC timer can call this with ``--only``: off-window runs are
    cheap no-ops and write nothing.  ``--only`` never bypasses the window.
    """

    if not due:
        print("error: pollers needs --due (the release-window scheduler)", file=sys.stderr)
        return 2
    from .pollers.runner import find_poller, run_due_pollers

    if only:
        try:
            find_poller(config, only)
        except Exception as exc:  # noqa: BLE001 - a typo is a CLI error
            print(f"error: {exc}", file=sys.stderr)
            return 2

    connection, code = _open_job_db(config, db_override)
    if connection is None:
        return code
    try:
        instant = resolve_now(now, field="pollers --now")
        results = run_due_pollers(
            config,
            connection,
            now=instant,
            dry_run=dry_run,
            logger=get_logger("pollers"),
            only=only,
        )
    except (SchemaError, sqlite3.Error, OSError, ValueError) as exc:
        print(f"error: pollers could not run: {exc}", file=sys.stderr)
        return 2
    finally:
        connection.close()

    failed = 0
    written = 0
    for result in results:
        print(f"{result.name}: {result.status} - {result.detail}")
        failed += 1 if result.status == "failed" else 0
        written += int(result.observations_written) + int(result.events_written)
    scope = f" for {only}" if only else ""
    print(
        f"pollers{scope}: {len(results)} configured, {failed} failed, {written} row(s) written"
        + (" (dry-run)" if dry_run else "")
    )
    return 1 if failed else 0


# ---------------------------------------------------------------------------
# cycle
# ---------------------------------------------------------------------------


def _cmd_cycle(
    config: AppConfig,
    db_override: str | None,
    dry_run: bool,
    now: str | None,
    *,
    event_only: bool = False,
) -> int:
    connection, code = _open_job_db(config, db_override)
    if connection is None:
        return code
    try:
        report = run_cycle(
            config,
            connection,
            dry_run=dry_run,
            now=now,
            logger=get_logger("cycle"),
            event_only=event_only,
        )
    except (SchemaError, sqlite3.Error, OSError, TimeParseError, ValueError) as exc:
        print(f"error: cycle could not run: {exc}", file=sys.stderr)
        return 2
    finally:
        connection.close()

    print(report.summary())
    for step in report.steps:
        suffix = f" - {step.detail}" if step.detail else ""
        print(f"  {step.name:<18} {step.status:<7}{suffix}")
    return 0 if report.ok else 1


# ---------------------------------------------------------------------------
# brief / heartbeat
# ---------------------------------------------------------------------------


def _cmd_brief(config: AppConfig, db_override: str | None, *, kind: str, dry_run: bool, now: str | None) -> int:
    from .jobs.brief import BriefRequest, run_brief

    connection, code = _open_job_db(config, db_override)
    if connection is None:
        return code
    try:
        request = BriefRequest(kind=kind, now=resolve_now(now, field="brief --now"), dry_run=dry_run)
        result = run_brief(config, connection, request, now=request.now)
    except (SchemaError, sqlite3.Error, OSError, ValueError) as exc:
        print(f"error: brief could not run: {exc}", file=sys.stderr)
        return 2
    finally:
        connection.close()
    print(f"brief {kind}: {result.status} - {result.reason}")
    if result.email_id is not None:
        print(f"  email_id={result.email_id} subject={result.subject!r}")
    return 0 if result.status != "failed" else 1


def _cmd_heartbeat(
    config: AppConfig, db_override: str | None, *, dry_run: bool, now: str | None, always: bool
) -> int:
    from .jobs.heartbeat import run_heartbeat

    connection, code = _open_job_db(config, db_override)
    if connection is None:
        return code
    try:
        result = run_heartbeat(
            config,
            connection,
            now=now,
            dry_run=dry_run,
            always=always,
        )
    except (SchemaError, sqlite3.Error, OSError, ValueError) as exc:
        print(f"error: heartbeat could not run: {exc}", file=sys.stderr)
        return 2
    finally:
        connection.close()
    print(f"heartbeat: {result.status} - {result.reason}")
    if result.problems:
        print(f"  problems={len(result.problems)}")
    return 0 if result.status != "failed" else 1


# ---------------------------------------------------------------------------
# replay
# ---------------------------------------------------------------------------


def _synth_trigger(config: AppConfig, pack: ContextPack) -> Trigger:
    cfg = config.instruments.get(pack.trigger.instrument)
    return Trigger(
        instrument=pack.trigger.instrument,
        kind="price",
        window_start_utc=pack.trigger.window_start_utc,
        window_end_utc=pack.trigger.window_end_utc,
        return_pct=pack.trigger.move_pct,
        threshold_used=float(cfg.floor_pct) if cfg is not None else 0.0,
        status="analyzed",
    )


def _cmd_replay(
    config: AppConfig,
    db_override: str | None,
    analysis_id: str | None,
    *,
    now: str | None,
    allow_model_change: bool = False,
    show_requests: bool = False,
) -> int:
    from .llm import new_session_id, run_analysis
    from .llm.transports import plain_model
    from .mail import NullMailer
    from .providers import build_llm_clients

    if not analysis_id:
        print("error: replay needs an ANALYSIS_ID (see: sqlite3 DB 'select id from analyses')", file=sys.stderr)
        return 2
    try:
        target_id = int(analysis_id)
    except ValueError:
        print(f"error: ANALYSIS_ID must be an integer, got {analysis_id!r}", file=sys.stderr)
        return 2

    connection, code = _open_job_db(config, db_override)
    if connection is None:
        return code
    try:
        row = connection.execute(
            "SELECT id, trigger_id, context_json, model_analyst, model_verifier, requests_json "
            "FROM analyses WHERE id = ?",
            (target_id,),
        ).fetchone()
        if row is None:
            print(f"error: analysis {target_id} not found", file=sys.stderr)
            return 2
        if show_requests:
            raw = row["requests_json"]
            if not raw:
                print(
                    f"analysis {target_id}: no request audit stored (pre-v3 row)",
                    file=sys.stderr,
                )
                return 1
            try:
                parsed = json.loads(str(raw))
            except (TypeError, ValueError):
                print(f"analysis {target_id}: stored request audit is not valid JSON", file=sys.stderr)
                return 1
            print(json.dumps(parsed, indent=2, sort_keys=True, ensure_ascii=False))
            return 0
        try:
            pack = ContextPack.from_json(str(row["context_json"]))
        except Exception as exc:  # noqa: BLE001 - an unreadable audit row is an input error
            print(f"error: analysis {target_id} context pack is unusable: {exc}", file=sys.stderr)
            return 2
        trigger = get_trigger(connection, int(row["trigger_id"])) if row["trigger_id"] else None
        trigger = trigger or _synth_trigger(config, pack)

        stored_analyst = str(row["model_analyst"] or "")
        stored_verifier = str(row["model_verifier"] or "")
        configured_analyst = str(config.models.analyst)
        configured_verifier = str(config.models.verifier)
        if (
            plain_model(stored_analyst) != plain_model(configured_analyst)
            or plain_model(stored_verifier) != plain_model(configured_verifier)
        ):
            print(
                "MODEL CHANGED: stored analyst=%r verifier=%r; configured "
                "analyst=%r verifier=%r."
                % (stored_analyst, stored_verifier, configured_analyst, configured_verifier),
                file=sys.stderr,
            )
            if not allow_model_change:
                print(
                    "refusing to replay: the analysis would not match its stored "
                    "models. Pass --allow-model-change to override.",
                    file=sys.stderr,
                )
                return 1

        try:
            clients = build_llm_clients(config)
        except Exception as exc:  # noqa: BLE001
            print(f"error: LLM clients unavailable: {exc}", file=sys.stderr)
            return 2
        analyst, verifier = clients
        try:
            outcome = run_analysis(
                pack,
                config=config,
                analyst_client=analyst,
                verifier_client=verifier,
                session_id=new_session_id(),
            )
        except Exception as exc:  # noqa: BLE001
            print(f"error: replay analysis failed: {exc}", file=sys.stderr)
            return 1
        failure_kind = str(getattr(outcome, "failure_kind", "") or "")
        if not outcome.ok and failure_kind != "verifier_rejected":
            reason = str(getattr(outcome, "failure_reason", "") or "analysis failed")
            print(
                f"error: replay failed ({failure_kind or 'unknown_error'}): {reason}. "
                "No .eml was written.",
                file=sys.stderr,
            )
            return 1
        message = build_alert_message(
            config,
            trigger=trigger,
            pack=pack,
            outcome=outcome,
            analysis_id=target_id,
        )
        instant = resolve_now(now, field="replay --now")
        message.sent_utc = instant
        mailer = NullMailer(
            config.paths.outbox_dir,
            sender=config.recipients.sender,
            cc=config.recipients.cc,
        )
        result = mailer.send(message)
    except (SchemaError, sqlite3.Error, OSError, ValueError) as exc:
        print(f"error: replay could not run: {exc}", file=sys.stderr)
        return 1
    finally:
        connection.close()

    label = (
        " (verifier-rejected fallback, labelled driver: unclear)"
        if bool(getattr(outcome, "fallback_used", False))
        else ""
    )
    print(
        f"replay analysis {target_id}: verdict={outcome.verdict}, "
        f"fallback={bool(outcome.fallback_used)}{label}, wrote {result.path} (not sent)"
    )
    return 0


# ---------------------------------------------------------------------------
# backup
# ---------------------------------------------------------------------------


def _load_backup_module() -> Any:
    root = Path(__file__).resolve().parents[2]
    path = root / "scripts" / "backup_db.py"
    if not path.is_file():
        raise FileNotFoundError(f"backup script not found: {path}")
    spec = importlib.util.spec_from_file_location("commodities_backup_db", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _cmd_backup(
    config: AppConfig | None,
    db_override: str | None,
    *,
    backup_dir: str | None,
    keep: int,
    dry_run: bool,
) -> int:
    if config is not None:
        path = _db_path(config, db_override)
    elif db_override:
        path = Path(db_override).expanduser().resolve()
    else:
        print("error: no config and no --db path for backup", file=sys.stderr)
        return 2
    if str(path) == ":memory:" or not path.exists():
        print(f"error: database not found: {path}", file=sys.stderr)
        return 2
    try:
        module = _load_backup_module()
    except (OSError, ImportError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    destination = Path(backup_dir).expanduser() if backup_dir else path.parent / "backups"
    argv = ["--db", str(path), "--backup-dir", str(destination), "--keep", str(keep)]
    if dry_run:
        argv.append("--dry-run")
    return int(module.main(argv))


# ---------------------------------------------------------------------------
# kite-login
# ---------------------------------------------------------------------------


def _write_env_token(path: Path, token: str) -> None:
    """Update only KITE_ACCESS_TOKEN in a 0600 env file, atomically."""

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    lines: list[str] = []
    if path.exists():
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
    kept = [
        line
        for line in lines
        if line.strip() and not line.lstrip().startswith("KITE_ACCESS_TOKEN=")
    ]
    kept.append(f"KITE_ACCESS_TOKEN={token}")
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text("\n".join(kept) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    os.chmod(path, 0o600)


def _cmd_kite_login(*, print_url_only: bool, port: int, env_file: str | None = None) -> int:
    credentials = Secrets()
    api_key = credentials.get("KITE_API_KEY").strip()
    api_secret = credentials.get("KITE_API_SECRET").strip()
    target_env = resolve_env_file(env_file) or ENV_FILE_PATH
    if not api_key or not api_secret:
        print(
            "error: KITE_API_KEY and KITE_API_SECRET are required for kite-login.\n"
            "  1. Create a Kite Connect app and note the API key/secret.\n"
            f"  2. Add both to {target_env} (chmod 600) or export them.\n"
            "  3. Run: commodities kite-login\n"
            "Values are never printed.",
            file=sys.stderr,
        )
        return 2

    login_url = "https://kite.trade/connect/login?" + urllib.parse.urlencode(
        {"api_key": api_key, "v": "3"}
    )
    print(login_url)
    if print_url_only:
        print("Open the URL, then pass the request_token to your own script or run kite-login without --print-url-only.")
        return 0

    from http.server import BaseHTTPRequestHandler, HTTPServer

    captured: dict[str, str] = {}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
            query = urllib.parse.urlparse(self.path).query
            params = urllib.parse.parse_qs(query)
            token = (params.get("request_token") or [""])[0]
            if token:
                captured["request_token"] = token
                body = b"Kite login complete. You can close this window."
                self.send_response(200)
            else:
                body = b"Missing request_token."
                self.send_response(400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    try:
        server = HTTPServer(("127.0.0.1", int(port)), _Handler)
    except OSError as exc:
        print(f"error: cannot listen on 127.0.0.1:{port}: {exc}", file=sys.stderr)
        return 2
    print(f"waiting for the Kite redirect on http://127.0.0.1:{port}/ ...")
    server.timeout = 300
    try:
        server.handle_request()
    finally:
        server.server_close()

    request_token = captured.get("request_token", "")
    if not request_token:
        print("error: no request_token was received", file=sys.stderr)
        return 1

    checksum = hashlib.sha256((api_key + request_token + api_secret).encode("utf-8")).hexdigest()
    body = urllib.parse.urlencode(
        {"api_key": api_key, "request_token": request_token, "checksum": checksum}
    ).encode("utf-8")
    request = urllib.request.Request(
        "https://api.kite.trade/session/token",
        data=body,
        headers={"X-Kite-Version": "3", "Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - never include credentials in the message
        print(f"error: token exchange failed: {type(exc).__name__}", file=sys.stderr)
        return 1

    token = ""
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict):
            token = str(data.get("access_token") or "")
    if not token:
        print("error: Kite response did not contain an access token", file=sys.stderr)
        return 1

    _write_env_token(target_env, token)
    print(f"Kite access token written to {target_env} (mode 0600; value not printed)")
    return 0


# ---------------------------------------------------------------------------
# demo / eval
# ---------------------------------------------------------------------------


def _cmd_demo(db_override: str | None, outbox: str | None, now: str | None) -> int:
    from .demo import run_demo

    try:
        result = run_demo(db_path=db_override, outbox_dir=outbox, now=now)
    except Exception as exc:  # noqa: BLE001 - demo failures are reported, not tracebacks
        print(f"error: demo failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(result.summary)
    print(f"  config: {result.config_path}")
    for path in result.email_paths:
        print(f"  email:  {path}")
    if not (result.alert_count and result.brief_count and result.health_count):
        print(
            "error: demo did not produce one email of each kind "
            f"(alert={result.alert_count}, brief={result.brief_count}, health={result.health_count})",
            file=sys.stderr,
        )
        return 1
    return 0


def _cmd_eval(
    config: AppConfig,
    db_override: str | None,
    *,
    mode: str,
    days: int,
    as_json: bool,
    markdown: bool,
    out: str | None,
    now: str | None,
) -> int:
    """Delegate to the read-only evaluation harness when it is present."""

    try:
        from .eval.__main__ import main as eval_main
    except Exception:  # noqa: BLE001 - the harness is optional in this build
        print("eval: not built yet. See docs/SPEC.md 'Evaluation and kill criteria'.")
        return 0
    path = _db_path(config, db_override)
    # The eval harness expects the mode first, exactly as
    # ``python -m commodities.eval <mode> ...`` does.
    argv = [mode, "--db", str(path), "--days", str(int(days))]
    if now:
        argv.extend(["--now", now])
    if as_json:
        argv.append("--json")
    elif markdown:
        argv.append("--markdown")
    if out:
        argv.extend(["--out", out])
    return int(eval_main(argv))


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 2

    config_arg, db_override, dry_flag, live_flag, now_arg, level, env_file_arg = _resolve_options(args)
    try:
        _load_environment(env_file_arg)
    except SecretError as exc:
        print(f"error: {redact_secrets(exc)}", file=sys.stderr)
        return 2
    if dry_flag and live_flag:
        print("error: --dry-run and --live are mutually exclusive; choose one", file=sys.stderr)
        return 2
    if now_arg is not None:
        try:
            parse_utc(now_arg, field="--now")
        except TimeParseError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    if args.command == "demo":
        return _cmd_demo(getattr(args, "db", None), getattr(args, "outbox", None), now_arg)
    if args.command == "kite-login":
        return _cmd_kite_login(
            print_url_only=bool(getattr(args, "print_url_only", False)),
            port=int(getattr(args, "port", 8080)),
            env_file=env_file_arg,
        )
    if args.command == "init-db":
        try:
            config = _load_config(config_arg, env_file_arg)
        except ConfigError as exc:
            if db_override:
                print(f"warning: config not loaded ({exc}); using --db only", file=sys.stderr)
                return _cmd_init_db(None, db_override, dry_flag)
            print(f"error: {redact_secrets(exc)}", file=sys.stderr)
            return 2
        _setup_logging(config, level, file_logging=False)
        return _cmd_init_db(config, db_override, dry_flag)

    if args.command == "backup":
        try:
            backup_config = _load_config(config_arg, env_file_arg)
        except ConfigError as exc:
            if not db_override:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            print(f"warning: config not loaded ({exc}); using --db only", file=sys.stderr)
            backup_config = None
        if backup_config is not None:
            _setup_logging(backup_config, level, file_logging=False)
        return _cmd_backup(
            backup_config,
            db_override,
            backup_dir=getattr(args, "backup_dir", None),
            keep=int(getattr(args, "keep", 14)),
            dry_run=dry_flag,
        )

    try:
        config = _load_config(config_arg, env_file_arg)
    except ConfigError as exc:
        print(f"error: {redact_secrets(exc)}", file=sys.stderr)
        return 2
    _setup_logging(config, level, file_logging=True)

    if args.command == "eval":
        return _cmd_eval(
            config,
            db_override,
            mode=str(getattr(args, "mode", "report")),
            days=int(getattr(args, "days", 14)),
            as_json=bool(getattr(args, "json", False)),
            markdown=bool(getattr(args, "markdown", False)),
            out=getattr(args, "out", None),
            now=now_arg,
        )
    if args.command == "doctor":
        return _cmd_doctor(config, db_override, dry_flag, env_file_arg)
    if args.command == "cycle":
        return _cmd_cycle(
            config,
            db_override,
            dry_flag,
            now_arg,
            event_only=bool(getattr(args, "event_only", False)),
        )
    if args.command == "pollers":
        return _cmd_pollers(
            config,
            db_override,
            due=bool(getattr(args, "due", False)),
            dry_run=_resolve_mode(args, default_dry_run=True),
            now=now_arg,
            only=getattr(args, "only", None),
        )
    if args.command == "brief":
        return _cmd_brief(
            config,
            db_override,
            kind=str(getattr(args, "kind", "morning")),
            dry_run=_resolve_mode(args, default_dry_run=True),
            now=now_arg,
        )
    if args.command == "heartbeat":
        return _cmd_heartbeat(
            config,
            db_override,
            dry_run=_resolve_mode(args, default_dry_run=True),
            now=now_arg,
            always=bool(getattr(args, "always", False)),
        )
    if args.command == "replay":
        return _cmd_replay(
            config,
            db_override,
            getattr(args, "analysis_id", None),
            now=now_arg,
            allow_model_change=bool(getattr(args, "allow_model_change", False)),
            show_requests=bool(getattr(args, "show_requests", False)),
        )

    parser.error(f"unknown command {args.command!r}")
    return 2


__all__ = ["build_parser", "main"]
