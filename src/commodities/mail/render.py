"""Render the three emails into :class:`EmailMessage` objects.

Each message carries a complete plain-text ``body`` and a self-contained
``html_body`` built from the same validated input.  All formatting rules and
input validation live in :mod:`commodities.mail.templates` and
:mod:`commodities.mail.html`, so a test can render a body without a transport
and a caller can render a message without knowing the layout.  Output is
deterministic for a given input; no clock is read here.
"""

from __future__ import annotations

from ..models import EmailMessage
from .html import render_alert_html, render_brief_html, render_health_html
from .templates import (
    AlertInput,
    BriefInput,
    HealthInput,
    TemplateError,
    build_alert_subject,
    build_brief_subject,
    render_alert_body,
    render_brief_body,
    render_health_body,
    trigger_window_minutes,
)


def render_alert(data: AlertInput) -> EmailMessage:
    """Build the move-alert message, including its code-generated subject."""

    trigger = data.trigger
    subject = build_alert_subject(
        data.trigger_display_name(),
        trigger.return_pct,
        trigger_window_minutes(trigger),
        data.driver_label,
        no_clear_driver=data.no_clear_driver,
        driver_withheld=data.driver_withheld,
    )
    return EmailMessage(
        kind="alert",
        subject=subject,
        body=render_alert_body(data),
        html_body=render_alert_html(data),
        recipients=data.recipients,
        sender=data.sender,
        analysis_id=data.analysis_id,
        status="draft",
    )


def render_brief(data: BriefInput) -> EmailMessage:
    """Build a morning or evening brief."""

    return EmailMessage(
        kind="brief",
        subject=build_brief_subject(data.kind, data.now_utc),
        body=render_brief_body(data),
        html_body=render_brief_html(data),
        recipients=data.recipients,
        sender=data.sender,
        status="draft",
    )


def render_health(data: HealthInput) -> EmailMessage:
    """Build an operational health email (fixed ``[Health]`` subject)."""

    return EmailMessage(
        kind="health",
        subject="[Health]",
        body=render_health_body(data),
        html_body=render_health_html(data),
        recipients=data.recipients,
        sender=data.sender,
        status="draft",
    )


_RENDERERS = {"alert": render_alert, "brief": render_brief, "health": render_health}


def render(kind: str, data: AlertInput | BriefInput | HealthInput) -> EmailMessage:
    """Dispatch by kind; used by the preview command and future jobs."""

    try:
        renderer = _RENDERERS[kind]
    except KeyError as exc:
        raise TemplateError(f"unknown email kind {kind!r}") from exc
    return renderer(data)  # type: ignore[arg-type]


__all__ = ["render", "render_alert", "render_brief", "render_health"]
