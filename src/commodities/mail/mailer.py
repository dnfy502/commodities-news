"""Mail transports: a socket-free dry-run writer and the Gmail SMTP sender.

Both transports accept a rendered :class:`~commodities.models.EmailMessage`.
Rendering itself lives in :mod:`commodities.mail.render`; this module only
turns it into MIME and either writes one ``.eml`` file or delivers it over
SMTP.  When ``html_body`` is present the message is ``multipart/alternative``
with a complete plain-text part first and the HTML part second.

Safety rules
------------
* ``NullMailer`` never opens a socket.  It writes exactly one deterministic
  filename per send under the configured outbox directory.
* ``SmtpMailer`` retries three times with backoff, returns a structured
  :class:`MailResult` instead of raising on delivery failure, and never puts
  the password in a log line or an error string.
* Every header is scrubbed of CR/LF before MIME construction, so a subject or
  address cannot inject a ``Bcc`` or a second header.
"""

from __future__ import annotations

import logging
import os
import re
import smtplib
import time
import hashlib
from dataclasses import dataclass
from datetime import datetime
from email import policy
from email.message import EmailMessage as MimeEmailMessage
from email.utils import format_datetime, make_msgid, parseaddr
from pathlib import Path
from typing import Callable, Protocol, runtime_checkable

from ..config import AppConfig
from ..models import EmailMessage
from ..secrets import from_environment as _secrets_from_environment
from ..timeutil import ensure_utc, resolve_now

DEFAULT_ATTEMPTS = 3
DEFAULT_BACKOFF_SECONDS: tuple[float, ...] = (1.0, 2.0)
DEFAULT_TIMEOUT_SECONDS = 30.0

_ADDRESS_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
_HEADER_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WHITESPACE_RE = re.compile(r"\s+")

logger = logging.getLogger("commodities.mail.smtp")
logger.addHandler(logging.NullHandler())
_LOGGER = logger


class MailerError(RuntimeError):
    """The mailer could not render, address or configure a message."""


@dataclass(frozen=True, slots=True)
class MailResult:
    """Outcome of one send attempt set."""

    status: str
    sent_utc: datetime
    path: Path | None = None
    message_id: str | None = None
    error: str = ""
    attempts: int = 0

    @property
    def ok(self) -> bool:
        return self.status in ("sent", "dry_run")


@runtime_checkable
class Mailer(Protocol):
    """Renders and delivers one :class:`~commodities.models.EmailMessage`.

    A transport does one delivery attempt set only.  Callers apply
    :class:`~commodities.mail.limits.EmailPolicy` first, then record the
    outcome in ``emails`` so the next cycle sees it.
    """

    name: str

    def send(self, message: EmailMessage) -> MailResult:
        ...


def _clean_header(value: str, *, field: str, required: bool = True) -> str:
    if not isinstance(value, str):
        raise MailerError(f"{field} must be a string")
    text = _HEADER_CONTROL_RE.sub(" ", value)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if required and not text:
        raise MailerError(f"{field} must not be empty")
    return text


def _address(value: str, *, field: str) -> str:
    text = _clean_header(value, field=field)
    name, address = parseaddr(text)
    if not address or address != text or not _ADDRESS_RE.match(address):
        raise MailerError(f"{field} is not a bare email address: {text!r}")
    if name:  # parseaddr would only return a name for "Name <addr>" input.
        raise MailerError(f"{field} must not include a display name: {text!r}")
    return address


def _recipients(values: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise MailerError("recipients must be a sequence of addresses")
    addresses = tuple(_address(value, field="recipient") for value in values)
    if not addresses:
        raise MailerError("at least one recipient is required")
    return addresses


def _cc_addresses(values: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise MailerError("cc must be a sequence of addresses")
    return tuple(_address(value, field="cc") for value in values)


def _message_id_domain(sender: str) -> str:
    domain = sender.rsplit("@", 1)[-1].lower()
    domain = re.sub(r"[^a-z0-9.-]", "", domain).strip(".-")
    return domain or "commodities.local"


def _slug(value: str, *, limit: int = 40) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
    return (cleaned[:limit].rstrip("-") or "message") + "-" + digest


def _build_mime(
    message: EmailMessage,
    *,
    sender: str,
    sent_utc: datetime,
    message_id: str | None = None,
    dry_run: bool,
    cc: tuple[str, ...] | list[str] = (),
) -> MimeEmailMessage:
    from_address = _address(message.sender or sender, field="From")
    recipients = _recipients(tuple(message.recipients))
    cc_addresses = _cc_addresses(tuple(cc) + tuple(message.cc))
    subject = _clean_header(message.subject, field="Subject")
    sent = ensure_utc(sent_utc, field="sent_utc")

    mime = MimeEmailMessage(policy=policy.SMTP)
    mime["From"] = from_address
    mime["To"] = ", ".join(recipients)
    if cc_addresses:
        mime["Cc"] = ", ".join(cc_addresses)
    mime["Subject"] = subject
    mime["Date"] = format_datetime(sent, usegmt=True)
    mime["Message-ID"] = message_id or make_msgid(domain=_message_id_domain(from_address))
    mime["X-Commodities-Kind"] = message.kind
    mime["X-Commodities-Dry-Run"] = "true" if dry_run else "false"
    if message.analysis_id is not None:
        mime["X-Commodities-Analysis-Id"] = str(message.analysis_id)
    mime.set_content(message.body, subtype="plain", charset="utf-8")
    if message.html_body:
        # text/plain first, text/html second: the client picks the best part,
        # and every reader still gets the complete fallback.
        mime.add_alternative(message.html_body, subtype="html", charset="utf-8")
    return mime


class NullMailer:
    """Write the message to ``outbox_dir`` and report ``dry_run``; never send."""

    name = "null"

    def __init__(
        self,
        outbox_dir: str | Path,
        *,
        sender: str = "",
        cc: tuple[str, ...] | list[str] = (),
        message_id_factory: Callable[[str], str] | None = None,
    ) -> None:
        self.outbox_dir = Path(outbox_dir).expanduser()
        self.sender = sender
        self.cc = tuple(cc)
        self._message_id_factory = message_id_factory

    def build_mime(self, message: EmailMessage, *, sent_utc: datetime) -> MimeEmailMessage:
        from_address = message.sender or self.sender
        if not from_address:
            raise MailerError("no sender address configured for the email")
        message_id = None
        if self._message_id_factory is not None:
            message_id = self._message_id_factory(_message_id_domain(from_address))
        return _build_mime(
            message,
            sender=from_address,
            sent_utc=sent_utc,
            message_id=message_id,
            dry_run=True,
            cc=self.cc,
        )

    def render(self, message: EmailMessage, *, sent_utc: datetime) -> MimeEmailMessage:
        """Backward-compatible alias for :meth:`build_mime`."""

        return self.build_mime(message, sent_utc=sent_utc)

    def send(self, message: EmailMessage) -> MailResult:
        sent_utc = resolve_now(message.sent_utc)
        mime = self.build_mime(message, sent_utc=sent_utc)
        try:
            self.outbox_dir.mkdir(parents=True, exist_ok=True)
            stamp = sent_utc.strftime("%Y%m%dT%H%M%SZ")
            base = f"{stamp}-{message.kind}-{_slug(message.subject)}"
            path = self.outbox_dir / f"{base}.eml"
            counter = 1
            while path.exists():  # one send = one file; never overwrite another
                path = self.outbox_dir / f"{base}-{counter}.eml"
                counter += 1
            path.write_bytes(mime.as_bytes())
        except OSError as exc:
            raise MailerError(f"could not write dry-run email under {self.outbox_dir}: {exc}") from exc

        message.status = "dry_run"
        message.sent_utc = sent_utc
        return MailResult(
            status="dry_run",
            sent_utc=sent_utc,
            path=path,
            message_id=mime.get("Message-ID"),
            attempts=1,
        )


class SmtpMailer:
    """Deliver over SMTP with STARTTLS, retries and redacted errors.

    ``smtp_factory`` and ``sleep`` are injectable so tests never touch the
    network and never wait for real backoff.
    """

    name = "smtp"

    def __init__(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
        sender: str,
        *,
        cc: tuple[str, ...] | list[str] = (),
        starttls: bool = True,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        attempts: int = DEFAULT_ATTEMPTS,
        backoff_seconds: tuple[float, ...] = DEFAULT_BACKOFF_SECONDS,
        smtp_factory: Callable[..., object] | None = None,
        sleep: Callable[[float], None] | None = None,
        logger: logging.Logger | None = None,
        message_id_factory: Callable[[str], str] | None = None,
    ) -> None:
        if not host:
            raise MailerError("SMTP host is required")
        if port < 1:
            raise MailerError("SMTP port must be positive")
        if attempts < 1:
            raise MailerError("SMTP attempts must be at least 1")
        if timeout <= 0:
            raise MailerError("SMTP timeout must be positive")
        if any(delay < 0 for delay in backoff_seconds):
            raise MailerError("SMTP backoff must not be negative")
        self.host = host
        self.port = int(port)
        self.user = user
        self._password = password
        self.sender = sender
        self.cc = tuple(cc)
        self.starttls = bool(starttls)
        self.timeout = float(timeout)
        self.attempts = int(attempts)
        self.backoff_seconds = tuple(float(delay) for delay in backoff_seconds)
        self._smtp_factory = smtp_factory
        self._sleep = sleep or time.sleep
        self.logger = logger or _LOGGER
        self._message_id_factory = message_id_factory

    def __repr__(self) -> str:
        return (
            f"SmtpMailer(host={self.host!r}, port={self.port!r}, user={self.user!r}, "
            f"sender={self.sender!r}, starttls={self.starttls!r})"
        )

    @classmethod
    def from_config(
        cls,
        config: AppConfig,
        *,
        smtp_factory: Callable[..., object] | None = None,
        sleep: Callable[[float], None] | None = None,
        logger: logging.Logger | None = None,
        env: dict[str, str] | None = None,
    ) -> "SmtpMailer":
        """Build from ``config.mail.smtp``; only variable *names* live in YAML."""

        smtp = config.mail.smtp
        source = os.environ if env is None else env
        secret_view = _secrets_from_environment() if env is None else _secrets_from_environment(source)
        values = {name: (secret_view.get(name) or str(source.get(name, ""))) for name in (smtp.user_env, smtp.password_env)}
        missing: list[str] = []
        if not smtp.user_env:
            missing.append("mail.smtp.user_env")
        elif not values[smtp.user_env]:
            missing.append(smtp.user_env)
        if not smtp.password_env:
            missing.append("mail.smtp.password_env")
        elif not values[smtp.password_env]:
            missing.append(smtp.password_env)
        if missing:
            raise MailerError(
                "SMTP is not configured; missing environment variable(s): " + ", ".join(missing)
            )
        return cls(
            host=smtp.host,
            port=smtp.port,
            user=values[smtp.user_env],
            password=values[smtp.password_env],
            sender=config.recipients.sender,
            cc=config.recipients.cc,
            starttls=smtp.starttls,
            smtp_factory=smtp_factory,
            sleep=sleep,
            logger=logger,
        )

    # -- rendering ------------------------------------------------------

    def build_mime(self, message: EmailMessage, *, sent_utc: datetime) -> MimeEmailMessage:
        from_address = message.sender or self.sender
        if not from_address:
            raise MailerError("no sender address configured for the email")
        message_id = None
        if self._message_id_factory is not None:
            message_id = self._message_id_factory(_message_id_domain(from_address))
        return _build_mime(
            message,
            sender=from_address,
            sent_utc=sent_utc,
            message_id=message_id,
            dry_run=False,
            cc=self.cc,
        )

    def render(self, message: EmailMessage, *, sent_utc: datetime) -> MimeEmailMessage:
        return self.build_mime(message, sent_utc=sent_utc)

    # -- delivery -------------------------------------------------------

    def send(self, message: EmailMessage) -> MailResult:
        sent_utc = resolve_now(message.sent_utc)
        mime = self.build_mime(message, sent_utc=sent_utc)  # header errors surface here
        last_error = ""
        attempt = 0
        for attempt in range(1, self.attempts + 1):
            try:
                self._deliver(mime)
            except Exception as exc:  # noqa: BLE001 - delivery failures are data, not crashes
                last_error = self._redact(exc)
                self.logger.warning(
                    "smtp send attempt %d/%d to %d recipient(s) failed: %s",
                    attempt,
                    self.attempts,
                    len(message.recipients),
                    last_error,
                )
                if attempt < self.attempts:
                    self._sleep(self._backoff(attempt))
            else:
                message.status = "sent"
                message.sent_utc = sent_utc
                message.error = None
                self.logger.info(
                    "smtp sent %s to %d recipient(s) on attempt %d",
                    message.kind,
                    len(message.recipients),
                    attempt,
                )
                return MailResult(
                    status="sent",
                    sent_utc=sent_utc,
                    message_id=mime.get("Message-ID"),
                    attempts=attempt,
                )

        message.status = "failed"
        message.error = last_error
        return MailResult(
            status="failed",
            sent_utc=sent_utc,
            message_id=mime.get("Message-ID"),
            error=last_error,
            attempts=attempt,
        )

    def _deliver(self, mime: MimeEmailMessage) -> None:
        factory = self._smtp_factory or smtplib.SMTP
        try:
            smtp = factory(self.host, self.port, timeout=self.timeout)
        except TypeError:  # tiny test doubles sometimes omit the timeout kwarg
            smtp = factory(self.host, self.port)
        try:
            smtp.ehlo()  # type: ignore[attr-defined]
            if self.starttls:
                smtp.starttls()  # type: ignore[attr-defined]
                smtp.ehlo()  # type: ignore[attr-defined]
            if self.user:
                smtp.login(self.user, self._password)  # type: ignore[attr-defined]
            smtp.send_message(mime)  # type: ignore[attr-defined]
        finally:
            try:
                smtp.quit()  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001 - a failed quit must not mask the send result
                try:
                    smtp.close()  # type: ignore[attr-defined]
                except Exception:  # noqa: BLE001
                    pass

    def _backoff(self, attempt: int) -> float:
        if not self.backoff_seconds:
            return 0.0
        index = min(max(attempt - 1, 0), len(self.backoff_seconds) - 1)
        return self.backoff_seconds[index]

    def _redact(self, value: object) -> str:
        text = str(value)
        if self._password:
            text = text.replace(self._password, "***")
        # Common "password=..." / "passwd: ..." shapes, in case an exception
        # formats credentials differently from the literal configured value.
        text = re.sub(r"(?i)\b(password|passwd|pwd)\s*[=:]\s*\S+", r"\1=***", text)
        text = _secrets_from_environment().redact(text)
        text = text.replace("\r", " ").replace("\n", " ")
        return text[:500]


def build_mailer(config: AppConfig, dry_run: bool = True) -> Mailer:
    """Choose the transport: dry-run or ``mail.provider: null`` means disk only."""

    if dry_run or config.mail.provider == "null":
        return NullMailer(
            config.paths.outbox_dir,
            sender=config.recipients.sender,
            cc=config.recipients.cc,
        )
    if config.mail.provider == "smtp":
        return SmtpMailer.from_config(config)
    raise MailerError(f"unknown mail provider {config.mail.provider!r}")


__all__ = [
    "DEFAULT_ATTEMPTS",
    "DEFAULT_BACKOFF_SECONDS",
    "DEFAULT_TIMEOUT_SECONDS",
    "MailResult",
    "Mailer",
    "MailerError",
    "NullMailer",
    "SmtpMailer",
    "build_mailer",
]
