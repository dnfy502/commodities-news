"""Preview and test-send commands for the mail templates.

Commands::

    python -m commodities.mail --preview alert --fixture
    python -m commodities.mail --preview brief --fixture
    python -m commodities.mail --preview health --fixture
    python -m commodities.mail --send-test --to you@example.com

A preview renders the fixture under ``fixtures/mail/<kind>.json``, writes one
``.eml`` through :class:`~commodities.mail.mailer.NullMailer`, and prints the
plain-text body.  It never opens a socket, even when ``mail.provider: smtp``.

``--send-test`` always prints the target host, sender, recipients and the
*names* of the credential variables, never their values.  It refuses unless
``--confirm`` is passed and both SMTP variables are present.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..config import AppConfig, ConfigError, load_config
from ..models import EmailMessage, Trigger
from ..timeutil import format_ist, parse_utc, resolve_now, utc_now
from .mailer import MailerError, NullMailer, SmtpMailer
from .render import render
from .templates import (
    AlertInput,
    BriefInput,
    DataPoint,
    DriverBullet,
    EventRow,
    HealthInput,
    MoveRow,
    SourceRef,
    TemplateError,
)

PREVIEW_KINDS = ("alert", "brief", "health")


def _parse_datetime(value: Any, *, field: str) -> datetime:
    if isinstance(value, datetime):
        return parse_utc(value, field=field)
    if not isinstance(value, str):
        raise TemplateError(f"{field} must be an ISO 8601 string")
    return parse_utc(value, field=field)


def _optional_datetime(value: Any, *, field: str) -> datetime | None:
    if value is None:
        return None
    return _parse_datetime(value, field=field)


def _load_json(path: Path) -> Mapping[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise TemplateError(f"could not read fixture {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise TemplateError(f"fixture {path} is not valid JSON: {exc}") from exc
    if not isinstance(data, Mapping):
        raise TemplateError(f"fixture {path} must contain a JSON object")
    return data


def _moves(raw: Any, *, field: str = "moves") -> tuple[MoveRow, ...]:
    if not isinstance(raw, list):
        raise TemplateError(f"{field} must be an array")
    rows: list[MoveRow] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise TemplateError(f"{field}[{index}] must be an object")
        rows.append(
            MoveRow(
                instrument=str(entry.get("instrument", "")),
                display_name=str(entry.get("display_name", "")),
                move_pct=entry.get("move_pct"),  # validated by MoveRow
                window_minutes=entry.get("window_minutes"),
            )
        )
    return tuple(rows)


def _source_refs(raw: Any, *, field: str) -> tuple[SourceRef, ...]:
    if not isinstance(raw, list):
        raise TemplateError(f"{field} must be an array")
    refs: list[SourceRef] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise TemplateError(f"{field}[{index}] must be an object")
        refs.append(
            SourceRef(
                id=str(entry.get("id", "")),
                label=str(entry.get("label", "")),
                published_utc=_optional_datetime(entry.get("published_utc"), field=f"{field}[{index}].published_utc"),
                seen_utc=_optional_datetime(entry.get("seen_utc"), field=f"{field}[{index}].seen_utc"),
                time_utc=_optional_datetime(entry.get("time_utc"), field=f"{field}[{index}].time_utc"),
                headline_only=bool(entry.get("headline_only", False)),
                kind=entry.get("kind", "item"),
            )
        )
    return tuple(refs)


def _bullets(raw: Any, *, field: str = "bullets") -> tuple[DriverBullet, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise TemplateError(f"{field} must be an array")
    bullets: list[DriverBullet] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise TemplateError(f"{field}[{index}] must be an object")
        bullets.append(
            DriverBullet(
                text=str(entry.get("text", "")),
                citations=_source_refs(entry.get("citations"), field=f"{field}[{index}].citations"),
                timing=entry.get("timing"),
            )
        )
    return tuple(bullets)


def _data(raw: Any, *, field: str = "background") -> tuple[DataPoint, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise TemplateError(f"{field} must be an array")
    points: list[DataPoint] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise TemplateError(f"{field}[{index}] must be an object")
        points.append(
            DataPoint(
                series=str(entry.get("series", "")),
                value=entry.get("value"),
                as_of_utc=_parse_datetime(entry.get("as_of_utc"), field=f"{field}[{index}].as_of_utc"),
                unit=str(entry.get("unit", "")),
                source=str(entry.get("source", "")),
                change=entry.get("change"),
            )
        )
    return tuple(points)


def _events(raw: Any, *, field: str = "events") -> tuple[EventRow, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise TemplateError(f"{field} must be an array")
    events: list[EventRow] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise TemplateError(f"{field}[{index}] must be an object")
        events.append(
            EventRow(
                name=str(entry.get("name", "")),
                time_utc=_parse_datetime(entry.get("time_utc"), field=f"{field}[{index}].time_utc"),
                id=str(entry.get("id", "")),
                note=str(entry.get("note", "")),
            )
        )
    return tuple(events)


def _strings(raw: Any, *, field: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise TemplateError(f"{field} must be an array")
    return tuple(str(value) for value in raw)


def _alert_input(data: Mapping[str, Any], *, config: AppConfig) -> AlertInput:
    trigger_raw = data.get("trigger")
    if not isinstance(trigger_raw, Mapping):
        raise TemplateError("fixture.trigger must be an object")
    trigger = Trigger(
        instrument=str(trigger_raw.get("instrument", "")),
        kind=trigger_raw.get("kind", "price"),
        window_start_utc=_parse_datetime(trigger_raw.get("window_start_utc"), field="trigger.window_start_utc"),
        window_end_utc=_parse_datetime(trigger_raw.get("window_end_utc"), field="trigger.window_end_utc"),
        return_pct=trigger_raw.get("return_pct"),
        threshold_used=trigger_raw.get("threshold_used"),
        status=str(trigger_raw.get("status", "pending")),
    )
    return AlertInput(
        trigger=trigger,
        recipients=config.recipients.to,
        sender=config.recipients.sender,
        moves=_moves(data.get("moves", [])),
        bullets=_bullets(data.get("bullets")),
        background=_data(data.get("background")),
        unknowns=_strings(data.get("unknowns"), field="unknowns"),
        headlines=_strings(data.get("headlines"), field="headlines"),
        no_clear_driver=bool(data.get("no_clear_driver", False)),
        driver_label=str(data.get("driver_label", "")),
        analysis_id=data.get("analysis_id"),
    )


def _brief_input(data: Mapping[str, Any], *, config: AppConfig, now_utc: datetime | None) -> BriefInput:
    fixture_now = _optional_datetime(data.get("now_utc"), field="brief.now_utc")
    return BriefInput(
        kind=data.get("kind", "morning"),
        now_utc=now_utc or fixture_now or utc_now(),
        period_start_utc=_optional_datetime(
            data.get("period_start_utc"), field="brief.period_start_utc"
        ),
        moves=_moves(data.get("moves", [])),
        recipients=config.recipients.to,
        sender=config.recipients.sender,
        drivers=_bullets(data.get("drivers"), field="drivers"),
        events=_events(data.get("events")),
        data=_data(data.get("data"), field="data"),
        summary=str(data.get("summary", "")),
    )


def _health_input(data: Mapping[str, Any], *, config: AppConfig, now_utc: datetime | None) -> HealthInput:
    fixture_now = _optional_datetime(data.get("now_utc"), field="health.now_utc")
    return HealthInput(
        now_utc=now_utc or fixture_now or utc_now(),
        recipients=config.recipients.to,
        sender=config.recipients.sender,
        stale_feeds=_strings(data.get("stale_feeds"), field="stale_feeds"),
        prices_stopped=_strings(data.get("prices_stopped"), field="prices_stopped"),
        send_failures=_strings(data.get("send_failures"), field="send_failures"),
        notes=_strings(data.get("notes"), field="notes"),
    )


def _fixture_path(config: AppConfig, kind: str) -> Path:
    return config.paths.fixtures_dir / "mail" / f"{kind}.json"


def _preview_dir(config: AppConfig) -> Path:
    """Default preview directory: ``var/preview`` beside the SQLite file."""

    db_path = Path(config.paths.db).expanduser()
    if db_path.name == ":memory:":
        return Path("var/preview")
    return db_path.parent / "preview"


def _preview(
    kind: str,
    config: AppConfig,
    *,
    outbox: Path | None,
    html_out: Path | None,
    now_utc: datetime | None,
) -> int:
    fixture = _fixture_path(config, kind)
    if not fixture.exists():
        print(f"error: fixture not found: {fixture}", file=sys.stderr)
        return 2
    data = _load_json(fixture)
    if kind == "alert":
        payload = _alert_input(data, config=config)
    elif kind == "brief":
        payload = _brief_input(data, config=config, now_utc=now_utc)
    elif kind == "health":
        payload = _health_input(data, config=config, now_utc=now_utc)
    else:  # argparse prevents this
        print(f"error: unknown preview kind {kind!r}", file=sys.stderr)
        return 2

    message = render(kind, payload)
    sent_utc = now_utc or utc_now()
    message.sent_utc = sent_utc
    preview_dir = _preview_dir(config)
    target = outbox or preview_dir
    try:
        result = NullMailer(
            target, sender=config.recipients.sender, cc=config.recipients.cc
        ).send(message)
    except MailerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(message.body, end="")
    print(f"wrote {result.path}", file=sys.stderr)

    if message.html_body:
        html_path = html_out or (target / f"{kind}.html")
        try:
            html_path.parent.mkdir(parents=True, exist_ok=True)
            html_path.write_text(message.html_body, encoding="utf-8")
        except OSError as exc:
            print(f"error: could not write HTML preview {html_path}: {exc}", file=sys.stderr)
            return 2
        print(f"wrote {html_path}", file=sys.stderr)
    return 0


def _send_test(
    config: AppConfig,
    *,
    recipients: Sequence[str],
    confirm: bool,
    now_utc: datetime | None,
) -> int:
    if not recipients:
        print("error: --send-test needs --to ADDRESS", file=sys.stderr)
        return 2
    bad = [address for address in recipients if "@" not in address or any(ch in address for ch in "\r\n,;<>")]
    if bad:
        print(f"error: invalid recipient(s): {', '.join(bad)}", file=sys.stderr)
        return 2

    smtp = config.mail.smtp
    user_name = smtp.user_env or "(not configured)"
    password_name = smtp.password_env or "(not configured)"
    user_set = "set" if smtp.user_env and resolve_env(smtp.user_env) else "missing"
    password_set = "set" if smtp.password_env and resolve_env(smtp.password_env) else "missing"

    print("send-test plan (no password is ever printed):")
    print(f"  smtp host: {smtp.host}:{smtp.port} (STARTTLS={smtp.starttls})")
    print(f"  from: {config.recipients.sender}")
    print(f"  to: {', '.join(recipients)}")
    print(f"  auth: {user_name}={user_set}, {password_name}={password_set}")

    if not confirm:
        print("error: refusing to send without --confirm", file=sys.stderr)
        return 2
    missing = []
    if not smtp.user_env or not resolve_env(smtp.user_env):
        missing.append(smtp.user_env or "mail.smtp.user_env")
    if not smtp.password_env or not resolve_env(smtp.password_env):
        missing.append(smtp.password_env or "mail.smtp.password_env")
    if missing:
        print("error: SMTP environment is not configured: " + ", ".join(missing), file=sys.stderr)
        return 2

    now = now_utc or utc_now()
    message = EmailMessage(
        kind="health",
        subject="[Mail] SMTP test",
        body=(
            "SMTP test from commodities-news.\n\n"
            f"Sent {format_ist(now, with_date=True, with_utc=True)}.\n\n"
            "If this arrived, STARTTLS and authentication work. No pipeline data was included.\n"
        ),
        recipients=tuple(recipients),
        sender=config.recipients.sender,
        status="draft",
    )
    try:
        mailer = SmtpMailer.from_config(config)
        result = mailer.send(message)
    except MailerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"status: {result.status}")
    if result.message_id:
        print(f"message-id: {result.message_id}")
    if result.error:
        print(f"error: {result.error}", file=sys.stderr)
    return 0 if result.ok else 1


def resolve_env(name: str) -> str:
    """Read one environment variable by name (never print the value)."""

    return os.environ.get(name, "")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m commodities.mail",
        description=(
            "Preview the plain-text alert/brief/health templates or test SMTP. "
            "Previews write a .eml under paths.outbox_dir; they never open a socket."
        ),
    )
    parser.add_argument("--config", metavar="PATH", help="config YAML (default: config/config.yaml or $COMMODITIES_CONFIG)")
    parser.add_argument("--outbox", metavar="PATH", help="override the preview .eml directory")
    parser.add_argument("--html-out", metavar="PATH", help="write the standalone HTML preview to this file")
    parser.add_argument("--now", metavar="ISO8601", help="pin the clock, e.g. 2026-11-17T16:05:00Z")
    parser.add_argument("--preview", choices=PREVIEW_KINDS, help="render a fixture and write one .eml")
    parser.add_argument("--fixture", action="store_true", help="use fixtures/mail/<kind>.json (required with --preview)")
    parser.add_argument("--send-test", action="store_true", help="send one SMTP test message")
    parser.add_argument("--to", metavar="ADDRESS", action="append", default=[], help="test recipient; repeatable")
    parser.add_argument("--confirm", action="store_true", help="required for --send-test")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.preview and not args.send_test:
        parser.print_help()
        return 2

    try:
        now_utc = resolve_now(args.now, field="--now") if args.now else None
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.send_test:
        return _send_test(config, recipients=args.to, confirm=args.confirm, now_utc=now_utc)

    if not args.fixture:
        print("error: --preview needs --fixture (deterministic fixtures/mail/<kind>.json)", file=sys.stderr)
        return 2
    outbox = Path(args.outbox).expanduser() if args.outbox else None
    html_out = Path(args.html_out).expanduser() if args.html_out else None
    try:
        return _preview(
            args.preview,
            config,
            outbox=outbox,
            html_out=html_out,
            now_utc=now_utc,
        )
    except (TemplateError, ValueError, MailerError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
