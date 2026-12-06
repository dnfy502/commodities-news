"""Logging setup: rotating file plus stderr, UTC, with secret redaction.

Log lines are structured-ish (``timestamp level logger message key=value``).
Nothing in this project should ever log an environment variable's value; the
redaction filter is a second line of defence for accidental ``token=...`` text.
"""

from __future__ import annotations

import logging
import re
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOGGER_NAME = "commodities"
DEFAULT_FORMAT = "%(asctime)sZ %(levelname)s %(name)s %(message)s"
_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(api[_-]?key|token|password|secret)\b\s*[=:]\s*([^\s,;]+)"),
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]+"),
)


class RedactSecretsFilter(logging.Filter):
    """Best-effort scrub of credential-shaped values from log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        redacted = message
        redacted = _SECRET_PATTERNS[0].sub(lambda match: f"{match.group(1)}=<redacted>", redacted)
        redacted = _SECRET_PATTERNS[1].sub(lambda match: f"{match.group(1)} <redacted>", redacted)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


def _already_configured(logger: logging.Logger) -> bool:
    return any(getattr(handler, "_commodities_handler", False) for handler in logger.handlers)


def setup_logging(
    *,
    level: str | int = "INFO",
    log_dir: str | Path | None = None,
    log_file: str = "commodities.log",
    console: bool = True,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 5,
) -> logging.Logger:
    """Configure the ``commodities`` logger and return it.

    A missing or unwritable log directory is not fatal: the CLI must still be
    able to explain a config error.  In that case only stderr is configured.
    Existing handlers created by this function are reused, so repeated CLI
    invocations in one process do not duplicate lines.
    """

    logger = logging.getLogger(LOGGER_NAME)
    if _already_configured(logger):
        if isinstance(level, str):
            logger.setLevel(getattr(logging, level.upper(), logging.INFO))
        return logger

    logger.setLevel(getattr(logging, level.upper(), logging.INFO) if isinstance(level, str) else level)
    logger.propagate = False
    formatter = logging.Formatter(DEFAULT_FORMAT, datefmt="%Y-%m-%dT%H:%M:%S")
    formatter.converter = time.gmtime
    redactor = RedactSecretsFilter()

    if console:
        stream = logging.StreamHandler(stream=sys.stderr)
        stream.setFormatter(formatter)
        stream.addFilter(redactor)
        stream._commodities_handler = True  # type: ignore[attr-defined]
        logger.addHandler(stream)

    if log_dir is not None:
        try:
            directory = Path(log_dir).expanduser()
            directory.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                directory / log_file,
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding="utf-8",
            )
            file_handler.setFormatter(formatter)
            file_handler.addFilter(redactor)
            file_handler._commodities_handler = True  # type: ignore[attr-defined]
            logger.addHandler(file_handler)
        except OSError as exc:
            logger.warning("file logging disabled: %s", exc)

    return logger


def get_logger(name: str | None = None) -> logging.Logger:
    """Return a child of the configured root logger."""

    if not name or name == LOGGER_NAME:
        return logging.getLogger(LOGGER_NAME)
    return logging.getLogger(f"{LOGGER_NAME}.{name}")


def reset_logging() -> None:
    """Remove handlers installed by this module (used by tests)."""

    logger = logging.getLogger(LOGGER_NAME)
    for handler in list(logger.handlers):
        if getattr(handler, "_commodities_handler", False):
            logger.removeHandler(handler)
            handler.close()


__all__ = [
    "DEFAULT_FORMAT",
    "LOGGER_NAME",
    "RedactSecretsFilter",
    "get_logger",
    "reset_logging",
    "setup_logging",
]
