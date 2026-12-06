"""Mailer provider surface (implemented in phase 6).

The transport implementations now live in :mod:`commodities.mail.mailer`; this
module keeps the historical import path working for the rest of the pipeline::

    from commodities.providers.mail import NullMailer, SmtpMailer, build_mailer

``NullMailer`` still writes a standards-compliant multipart ``.eml`` under
``paths.outbox_dir`` and never opens a socket.  ``SmtpMailer`` reads credentials
from the environment variable *names* in ``config.mail.smtp`` and retries three
times.
"""

from __future__ import annotations

from ..mail.mailer import (
    DEFAULT_ATTEMPTS,
    DEFAULT_BACKOFF_SECONDS,
    MailResult,
    Mailer,
    MailerError,
    NullMailer,
    SmtpMailer,
    build_mailer,
)

__all__ = [
    "DEFAULT_ATTEMPTS",
    "DEFAULT_BACKOFF_SECONDS",
    "MailResult",
    "Mailer",
    "MailerError",
    "NullMailer",
    "SmtpMailer",
    "build_mailer",
]
