"""Mailer package: templates, rendering, policy and transports.

Typical call sites::

    from commodities.mail import AlertInput, render_alert
    from commodities.mail import EmailPolicy
    from commodities.mail import build_mailer

    message = render_alert(payload)
    decision = EmailPolicy.from_config(config, conn).check("alert", "gold")
    result = build_mailer(config, dry_run=True).send(message)

Rendering is pure (no clock, no network).  Policy reads only existing tables.
Transports never import the templates.
"""

from .limits import (
    CAP_NOTICE_MARKER,
    CAP_NOTICE_SUBJECT,
    DEFAULT_COOLDOWN_MINUTES,
    DEFAULT_EMAILS_PER_DAY,
    EmailPolicy,
    PolicyDecision,
    ist_day_bounds,
)
from .mailer import (
    MailResult,
    Mailer,
    MailerError,
    NullMailer,
    SmtpMailer,
    build_mailer,
)
from .render import render, render_alert, render_brief, render_health
from .html import render_alert_html, render_brief_html, render_health_html
from .templates import (
    FOOTER,
    MAX_WIDTH,
    VERIFIED_WITHHELD_LINE,
    AlertInput,
    BriefInput,
    DataPoint,
    DriverBullet,
    EventRow,
    HealthInput,
    MoveRow,
    SourceRef,
    TemplateError,
    build_alert_subject,
    build_brief_subject,
    format_pct,
    format_source_ref,
    format_window,
    qualitative_bullet_problem,
)

__all__ = [
    "AlertInput",
    "BriefInput",
    "CAP_NOTICE_MARKER",
    "CAP_NOTICE_SUBJECT",
    "DEFAULT_COOLDOWN_MINUTES",
    "DEFAULT_EMAILS_PER_DAY",
    "DataPoint",
    "DriverBullet",
    "EmailPolicy",
    "EventRow",
    "FOOTER",
    "HealthInput",
    "MAX_WIDTH",
    "MailResult",
    "Mailer",
    "MailerError",
    "MoveRow",
    "NullMailer",
    "PolicyDecision",
    "SmtpMailer",
    "SourceRef",
    "TemplateError",
    "VERIFIED_WITHHELD_LINE",
    "build_alert_subject",
    "build_brief_subject",
    "build_mailer",
    "format_pct",
    "format_source_ref",
    "format_window",
    "ist_day_bounds",
    "render",
    "render_alert",
    "render_alert_html",
    "render_brief",
    "render_brief_html",
    "render_health",
    "render_health_html",
    "qualitative_bullet_problem",
]
