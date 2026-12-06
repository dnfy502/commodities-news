"""Configuration loading and validation.

Design rules
------------
* One YAML file owns everything except secrets.
* Secrets are referenced by environment-variable *name* (``*_env`` keys).  The
  loader never expands those fields, so a secret value never enters the config
  object or a log line.
* ``${VAR}`` and ``${VAR:-default}`` expansion is supported in ordinary string
  values; a missing variable without a default is a hard error.
* Unknown keys, missing keys, wrong types and invalid values produce an error
  naming the dotted path and, where possible, a spelling suggestion.
* Env files are parsed by :mod:`commodities.secrets`, the single loader shared
  with the Kite auto-login helper.  Existing environment variables always win.
"""

from __future__ import annotations

import difflib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

import yaml

from .secrets import SecretError, load_env_file, load_env_files
from .timeutil import TimeParseError, parse_hhmm, validate_timezone
from .timeutil import UTC_ISO_FORMAT  # re-exported for convenience in tests/tools

CONFIG_ENV_VAR = "COMMODITIES_CONFIG"
DB_ENV_VAR = "COMMODITIES_DB"
#: Every role runs the same model: the lock is deliberate until evaluation
#: proves a different verifier is worth the extra spend.
DEFAULT_LLM_MODEL = "deepseek-v4.1-flash"
DEFAULT_DAILY_LLM_BUDGET_USD = 1.0

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_ENV_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


class ConfigError(ValueError):
    """Configuration is missing, malformed or internally inconsistent."""


# ---------------------------------------------------------------------------
# .env support (stdlib only)
# ---------------------------------------------------------------------------


def load_dotenv(path: str | Path | None = None, *, override: bool = False) -> dict[str, str]:
    """Backward-compatible wrapper around :func:`commodities.secrets.load_env_file`.

    Existing environment variables win unless ``override`` is true.
    """

    if path is None:
        path = Path(".env")
    try:
        return load_env_file(path, override=override)
    except SecretError as exc:
        raise ConfigError(str(exc)) from exc


def _load_env(config_path: Path, env_file: str | Path | None) -> None:
    """Load env files through the canonical secrets loader."""

    try:
        load_env_files(
            env_file,
            repo_root=config_root(config_path),
            require_explicit=True,
        )
    except SecretError as exc:
        raise ConfigError(str(exc)) from exc


def config_root(config_path: str | Path) -> Path:
    """Directory relative paths in config are resolved against.

    A config at ``<root>/config/config.yaml`` uses ``<root>`` so ``var/...``
    lands beside ``config/``.  A config stored directly in a directory uses
    that directory.  This keeps test fixtures and the real repo consistent.
    """

    path = Path(config_path).expanduser().resolve()
    if path.parent.name == "config":
        return path.parent.parent
    return path.parent


def find_config_path(explicit: str | Path | None = None) -> Path:
    """Resolve the config file from the argument, env var, or repo layout."""

    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    env_value = os.environ.get(CONFIG_ENV_VAR)
    if env_value:
        return Path(env_value).expanduser().resolve()
    start = Path.cwd().resolve()
    for directory in (start, *start.parents):
        candidate = directory / "config" / "config.yaml"
        if candidate.is_file():
            return candidate
    return (start / "config" / "config.yaml").resolve()


# ---------------------------------------------------------------------------
# Typed configuration objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SessionConfig:
    start: str
    end: str
    timezone: str


@dataclass(frozen=True, slots=True)
class InstrumentConfig:
    name: str
    kite_symbol: str
    floor_pct: float
    cooldown_minutes: int
    session: SessionConfig
    display_name: str
    enabled: bool = True
    aliases: tuple[str, ...] = ()
    #: Kite's ``name`` column for the underlying (``GOLD``, ``CRUDEOIL``...).
    #: Empty means "fall back to the documented mapping from kite_symbol".
    kite_underlying: str = ""


@dataclass(frozen=True, slots=True)
class FeedConfig:
    name: str
    url: str
    role: str
    enabled: bool
    reason: str = ""
    commodities: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PollerConfig:
    name: str
    source: str
    schedule: str
    enabled: bool = False
    series: tuple[str, ...] = ()
    api_key_env: str = ""
    notes: str = ""


@dataclass(frozen=True, slots=True)
class ScheduleConfig:
    timezone: str
    morning_brief: str
    evening_brief: str
    heartbeat: str
    #: Deprecated and unused: cron/systemd own the cycle cadence.  Kept so an
    #: older YAML file still loads; it is no longer written by the seed config.
    cycle_minutes: int = 30


@dataclass(frozen=True, slots=True)
class LimitsConfig:
    context_token_cap: int
    emails_per_day: int
    #: Canonical name is ``daily_llm_budget_usd`` in YAML.  The attribute keeps
    #: the historical name so existing callers need no change.
    llm_spend_cap_usd_per_day: float
    news_lookback_hours: float = 3.0
    context_lookahead_minutes: int = 30
    max_headlines: int = 25
    backlog_max_age_hours: float = 3.0
    stale_tick_minutes: int = 15
    trigger_sigma_multiplier: float = 3.0
    sigma_lookback_days: int = 20
    feed_stale_alert_hours: int = 24

    @property
    def daily_llm_budget_usd(self) -> float:
        """Alias for the YAML spelling used by newer configs."""

        return self.llm_spend_cap_usd_per_day


@dataclass(frozen=True, slots=True)
class RecipientsConfig:
    sender: str
    to: tuple[str, ...]
    cc: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ModelsConfig:
    analyst: str
    verifier: str


@dataclass(frozen=True, slots=True)
class LLMConfig:
    provider: str
    base_url: str
    model_analyst: str
    model_verifier: str
    temperature: float
    max_tokens: int
    timeout_seconds: float
    #: Legacy YAML key, accepted but no longer used for transport retries.
    max_retries: int
    api_key_env: str
    #: Transport retries (0 or 1); separate from the single content retry.
    transport_retries: int = 1
    #: Agent 3 (the verifier) can be measured and later toggled off.
    verifier_enabled: bool = True


@dataclass(frozen=True, slots=True)
class SMTPConfig:
    host: str
    port: int
    starttls: bool
    user_env: str
    password_env: str


@dataclass(frozen=True, slots=True)
class IMAPConfig:
    host: str
    port: int
    ssl: bool
    user_env: str
    password_env: str


@dataclass(frozen=True, slots=True)
class MailConfig:
    #: Resolved transport: ``null`` or ``smtp``.  ``configured_provider`` keeps
    #: the literal YAML value so ``auto`` remains auditable after resolution.
    provider: str
    smtp: SMTPConfig
    imap: IMAPConfig
    configured_provider: str = "null"


@dataclass(frozen=True, slots=True)
class PricesConfig:
    provider: str = "kite"
    fixtures_dir: Path = Path("fixtures/prices")
    initial_lookback_days: int = 30
    overlap_minutes: int = 60


@dataclass(frozen=True, slots=True)
class PathsConfig:
    db: Path
    log_dir: Path
    outbox_dir: Path
    fixtures_dir: Path


@dataclass(frozen=True, slots=True)
class MemoryConfig:
    """Durable agent memory (``memory_facts``) lifecycle and pack budget.

    The defaults are deliberately conservative and identical to the documented
    seed values, so a config without a ``memory:`` block behaves exactly like
    one that spells every key out.
    """

    enabled: bool = True
    episodic_ttl_days: int = 14
    transient_ttl_days: int = 3
    structural_stale_days: int = 45
    #: 0 means "no arbitrary count cap": select every fact that fits
    #: ``token_cap``.  A positive value is still honoured when explicitly set.
    max_pack_facts: int = 0
    #: Approximate token ceiling for the backdrop; 0 means unlimited.
    token_cap: int = 20000
    bootstrap_days: int = 14
    bootstrap_max_items: int = 60
    max_items_per_cycle: int = 40
    markdown_path: Path = Path("var/state/memory.md")


@dataclass(frozen=True, slots=True)
class AppConfig:
    config_path: Path
    instruments: dict[str, InstrumentConfig]
    feeds: tuple[FeedConfig, ...]
    pollers: tuple[PollerConfig, ...]
    schedule: ScheduleConfig
    limits: LimitsConfig
    recipients: RecipientsConfig
    models: ModelsConfig
    llm: LLMConfig
    mail: MailConfig
    prices: PricesConfig
    paths: PathsConfig
    memory: MemoryConfig = MemoryConfig()

    def instrument(self, name: str) -> InstrumentConfig:
        try:
            return self.instruments[name]
        except KeyError as exc:
            raise ConfigError(f"unknown instrument {name!r}; configured: {', '.join(self.instruments)}") from exc

    def enabled_feeds(self) -> tuple[FeedConfig, ...]:
        return tuple(feed for feed in self.feeds if feed.enabled)

    def feed(self, name: str) -> FeedConfig:
        for feed in self.feeds:
            if feed.name == name:
                return feed
        raise ConfigError(f"unknown feed {name!r}")

    def required_env_names(self) -> tuple[str, ...]:
        """Environment variable names needed to run with the configured providers.

        Presence is all the doctor checks; values are never read into output.
        """

        names: set[str] = set()
        if self.llm.provider != "stub" and self.llm.api_key_env:
            names.add(self.llm.api_key_env)
        if self.mail.provider == "smtp" or self.mail.configured_provider == "smtp":
            names.update(
                {
                    self.mail.smtp.user_env,
                    self.mail.smtp.password_env,
                    self.mail.imap.user_env,
                    self.mail.imap.password_env,
                }
            )
        for poller in self.pollers:
            if poller.enabled and poller.api_key_env:
                names.add(poller.api_key_env)
        if self.prices.provider == "kite":
            names.update({"KITE_API_KEY", "KITE_ACCESS_TOKEN"})
        return tuple(sorted(names))


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


class _Parser:
    def __init__(self, source: Path) -> None:
        self.source = source

    def fail(self, path: str, message: str) -> None:
        raise ConfigError(f"{self.source}: {path}: {message}")

    def mapping(self, value: Any, path: str) -> Mapping[str, Any]:
        if not isinstance(value, Mapping):
            self.fail(path, f"expected a mapping, got {type(value).__name__}")
        for key in value:
            if not isinstance(key, str):
                self.fail(path, f"keys must be strings, got {key!r}")
        return value

    def sequence(self, value: Any, path: str) -> Sequence[Any]:
        if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
            self.fail(path, f"expected a list, got {type(value).__name__}")
        return value

    def check_keys(self, mapping: Mapping[str, Any], allowed: Iterable[str], path: str) -> None:
        allowed_set = set(allowed)
        unknown = sorted(set(mapping) - allowed_set)
        if not unknown:
            return
        details = []
        for key in unknown:
            suggestion = difflib.get_close_matches(key, allowed_set, n=1)
            details.append(f"{key!r}" + (f" (did you mean {suggestion[0]!r}?)" if suggestion else ""))
        self.fail(path, "unknown key(s): " + ", ".join(details))

    def required(self, mapping: Mapping[str, Any], key: str, path: str) -> Any:
        if key not in mapping:
            self.fail(path, f"missing required key {key!r}")
        return mapping[key]

    def string(
        self,
        mapping: Mapping[str, Any],
        key: str,
        path: str,
        *,
        default: str | None = None,
        allow_empty: bool = False,
        required: bool = False,
    ) -> str:
        if key not in mapping:
            if required:
                self.fail(path, f"missing required key {key!r}")
            if default is None:
                self.fail(path, f"missing required key {key!r}")
            return default
        value = mapping[key]
        if not isinstance(value, str):
            self.fail(f"{path}.{key}", f"expected a string, got {type(value).__name__}")
        if not allow_empty and not value.strip():
            self.fail(f"{path}.{key}", "must not be empty")
        return value

    def boolean(
        self, mapping: Mapping[str, Any], key: str, path: str, *, default: bool | None = None, required: bool = False
    ) -> bool:
        if key not in mapping:
            if required or default is None:
                self.fail(path, f"missing required key {key!r}")
            return default
        value = mapping[key]
        if not isinstance(value, bool):
            self.fail(f"{path}.{key}", f"expected true or false, got {value!r}")
        return value

    def integer(
        self,
        mapping: Mapping[str, Any],
        key: str,
        path: str,
        *,
        default: int | None = None,
        minimum: int | None = None,
        maximum: int | None = None,
        required: bool = False,
    ) -> int:
        if key not in mapping:
            if required or default is None:
                self.fail(path, f"missing required key {key!r}")
            return default
        value = mapping[key]
        if not isinstance(value, int) or isinstance(value, bool):
            self.fail(f"{path}.{key}", f"expected an integer, got {value!r}")
        if minimum is not None and value < minimum:
            self.fail(f"{path}.{key}", f"must be >= {minimum}, got {value}")
        if maximum is not None and value > maximum:
            self.fail(f"{path}.{key}", f"must be <= {maximum}, got {value}")
        return value

    def number(
        self,
        mapping: Mapping[str, Any],
        key: str,
        path: str,
        *,
        default: float | None = None,
        minimum: float | None = None,
        maximum: float | None = None,
        required: bool = False,
    ) -> float:
        if key not in mapping:
            if required or default is None:
                self.fail(path, f"missing required key {key!r}")
            return default
        value = mapping[key]
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            self.fail(f"{path}.{key}", f"expected a number, got {value!r}")
        number = float(value)
        if minimum is not None and number < minimum:
            self.fail(f"{path}.{key}", f"must be >= {minimum}, got {number}")
        if maximum is not None and number > maximum:
            self.fail(f"{path}.{key}", f"must be <= {maximum}, got {number}")
        return number

    def strings(self, mapping: Mapping[str, Any], key: str, path: str) -> tuple[str, ...]:
        if key not in mapping:
            return ()
        raw = self.sequence(mapping[key], f"{path}.{key}")
        values: list[str] = []
        for index, item in enumerate(raw):
            if not isinstance(item, str) or not item.strip():
                self.fail(f"{path}.{key}[{index}]", "must be a non-empty string")
            values.append(item.strip())
        return tuple(values)

    def env_name(self, mapping: Mapping[str, Any], key: str, path: str, *, default: str = "") -> str:
        value = self.string(mapping, key, path, default=default, allow_empty=True)
        if value and not _ENV_NAME_RE.match(value):
            self.fail(
                f"{path}.{key}",
                f"{value!r} is not an environment variable name; use upper-case A-Z, digits and underscores "
                "(the value belongs in the environment, not this file)",
            )
        return value

    def email(self, value: str, path: str) -> str:
        if not _EMAIL_RE.match(value):
            self.fail(path, f"{value!r} is not a valid email address")
        return value


def _expand_env(value: Any, path: str, parser: _Parser, *, key: str = "") -> Any:
    if isinstance(value, Mapping):
        return {
            item_key: _expand_env(item_value, f"{path}.{item_key}" if path else str(item_key), parser, key=str(item_key))
            for item_key, item_value in value.items()
        }
    if isinstance(value, list):
        return [_expand_env(item, f"{path}[{index}]", parser, key=key) for index, item in enumerate(value)]
    if not isinstance(value, str):
        return value
    # Secret *references* are names, not templates. Never expand them.
    if key.endswith("_env"):
        return value

    def replace(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        current = os.environ.get(name)
        if current is not None and current != "":
            return current
        if default is not None:
            return default
        parser.fail(path, f"environment variable {name} is required by ${{{name}}} but is not set")

    previous = None
    expanded = value
    for _ in range(10):
        if expanded == previous:
            return expanded
        previous = expanded
        expanded = _ENV_REF_RE.sub(replace, expanded)
    parser.fail(path, "environment expansion nested more than 10 levels deep")
    return expanded


# ---------------------------------------------------------------------------
# Section parsers
# ---------------------------------------------------------------------------


def _parse_session(parser: _Parser, raw: Any, path: str) -> SessionConfig:
    mapping = parser.mapping(raw, path)
    parser.check_keys(mapping, ("start", "end", "timezone"), path)
    start = parser.string(mapping, "start", path, required=True)
    end = parser.string(mapping, "end", path, required=True)
    timezone = parser.string(mapping, "timezone", path, default="Asia/Kolkata")
    try:
        parse_hhmm(start, field=f"{path}.start")
        parse_hhmm(end, field=f"{path}.end")
        validate_timezone(timezone, field=f"{path}.timezone")
    except TimeParseError as exc:
        parser.fail(path, str(exc))
    return SessionConfig(start=start, end=end, timezone=timezone)


def _parse_instruments(parser: _Parser, raw: Any) -> dict[str, InstrumentConfig]:
    mapping = parser.mapping(raw, "instruments")
    if not mapping:
        parser.fail("instruments", "at least one instrument is required")
    instruments: dict[str, InstrumentConfig] = {}
    for name, item in mapping.items():
        path = f"instruments.{name}"
        if not _NAME_RE.match(name):
            parser.fail(path, "instrument names must be lower-case slugs (a-z, 0-9, _)")
        data = parser.mapping(item, path)
        parser.check_keys(
            data,
            (
                "kite_symbol",
                "kite_underlying",
                "floor_pct",
                "cooldown_minutes",
                "session",
                "display_name",
                "enabled",
                "aliases",
            ),
            path,
        )
        kite_symbol = parser.string(data, "kite_symbol", path, required=True)
        kite_underlying = parser.string(
            data, "kite_underlying", path, default="", allow_empty=True
        ).strip()
        floor_pct = parser.number(data, "floor_pct", path, required=True, minimum=0.0001, maximum=50.0)
        cooldown = parser.integer(data, "cooldown_minutes", path, required=True, minimum=0)
        session = _parse_session(parser, parser.required(data, "session", path), f"{path}.session")
        display_name = parser.string(data, "display_name", path, default=name.replace("_", " ").title())
        enabled = parser.boolean(data, "enabled", path, default=True)
        aliases = parser.strings(data, "aliases", path)
        instruments[name] = InstrumentConfig(
            name=name,
            kite_symbol=kite_symbol,
            floor_pct=floor_pct,
            cooldown_minutes=cooldown,
            session=session,
            display_name=display_name,
            enabled=enabled,
            aliases=aliases,
            kite_underlying=kite_underlying,
        )
    return instruments


def _parse_feeds(parser: _Parser, raw: Any, instruments: Mapping[str, InstrumentConfig]) -> tuple[FeedConfig, ...]:
    items = parser.sequence(raw, "feeds")
    feeds: list[FeedConfig] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        path = f"feeds[{index}]"
        data = parser.mapping(item, path)
        parser.check_keys(data, ("name", "url", "role", "enabled", "reason", "commodities"), path)
        name = parser.string(data, "name", path, required=True)
        if not _NAME_RE.match(name):
            parser.fail(f"{path}.name", "feed names must be lower-case slugs (a-z, 0-9, _)")
        if name in seen:
            parser.fail(f"{path}.name", f"duplicate feed name {name!r}")
        seen.add(name)
        url = parser.string(data, "url", path, required=True)
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            parser.fail(f"{path}.url", f"{url!r} is not an http(s) URL")
        role = parser.string(data, "role", path, required=True)
        if role not in ("wire", "official", "context"):
            parser.fail(f"{path}.role", f"must be wire, official or context, got {role!r}")
        enabled = parser.boolean(data, "enabled", path, required=True)
        reason = parser.string(data, "reason", path, default="", allow_empty=True)
        commodities = parser.strings(data, "commodities", path)
        for commodity in commodities:
            if commodity not in instruments:
                parser.fail(f"{path}.commodities", f"unknown instrument {commodity!r}")
        feeds.append(
            FeedConfig(
                name=name,
                url=url,
                role=role,
                enabled=enabled,
                reason=reason.strip(),
                commodities=commodities,
            )
        )
    return tuple(feeds)


def _parse_pollers(parser: _Parser, raw: Any) -> tuple[PollerConfig, ...]:
    items = parser.sequence(raw, "pollers")
    pollers: list[PollerConfig] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        path = f"pollers[{index}]"
        data = parser.mapping(item, path)
        parser.check_keys(data, ("name", "source", "schedule", "enabled", "series", "api_key_env", "notes"), path)
        name = parser.string(data, "name", path, required=True)
        if name in seen:
            parser.fail(f"{path}.name", f"duplicate poller name {name!r}")
        seen.add(name)
        pollers.append(
            PollerConfig(
                name=name,
                source=parser.string(data, "source", path, required=True),
                schedule=parser.string(data, "schedule", path, required=True),
                enabled=parser.boolean(data, "enabled", path, default=False),
                series=parser.strings(data, "series", path),
                api_key_env=parser.env_name(data, "api_key_env", path),
                notes=parser.string(data, "notes", path, default="", allow_empty=True),
            )
        )
    return tuple(pollers)


def _parse_schedule(parser: _Parser, raw: Any) -> ScheduleConfig:
    data = parser.mapping(raw, "schedule")
    parser.check_keys(
        data, ("timezone", "morning_brief", "evening_brief", "heartbeat", "cycle_minutes"), "schedule"
    )
    timezone = parser.string(data, "timezone", "schedule", default="Asia/Kolkata")
    morning = parser.string(data, "morning_brief", "schedule", required=True)
    evening = parser.string(data, "evening_brief", "schedule", required=True)
    heartbeat = parser.string(data, "heartbeat", "schedule", required=True)
    # Deprecated: accepted for old configs, never used.  Cron/systemd own the
    # cycle cadence (deploy/cron.example).
    cycle_minutes = parser.integer(data, "cycle_minutes", "schedule", default=30, minimum=1)
    try:
        validate_timezone(timezone, field="schedule.timezone")
        for field_name, value in (
            ("morning_brief", morning),
            ("evening_brief", evening),
            ("heartbeat", heartbeat),
        ):
            parse_hhmm(value, field=f"schedule.{field_name}")
    except TimeParseError as exc:
        parser.fail("schedule", str(exc))
    return ScheduleConfig(
        timezone=timezone,
        morning_brief=morning,
        evening_brief=evening,
        heartbeat=heartbeat,
        cycle_minutes=cycle_minutes,
    )


def _parse_limits(parser: _Parser, raw: Any) -> LimitsConfig:
    data = parser.mapping(raw, "limits")
    parser.check_keys(
        data,
        (
            "context_token_cap",
            "emails_per_day",
            "daily_llm_budget_usd",
            "llm_spend_cap_usd_per_day",
            "news_lookback_hours",
            "context_lookahead_minutes",
            "max_headlines",
            "backlog_max_age_hours",
            "stale_tick_minutes",
            "trigger_sigma_multiplier",
            "sigma_lookback_days",
            "feed_stale_alert_hours",
        ),
        "limits",
    )
    if "daily_llm_budget_usd" in data and "llm_spend_cap_usd_per_day" in data:
        parser.fail(
            "limits",
            "set only one of 'daily_llm_budget_usd' and 'llm_spend_cap_usd_per_day' "
            "(they are the same setting)",
        )
    budget_key = (
        "daily_llm_budget_usd" if "daily_llm_budget_usd" in data else "llm_spend_cap_usd_per_day"
    )
    return LimitsConfig(
        context_token_cap=parser.integer(data, "context_token_cap", "limits", required=True, minimum=1),
        emails_per_day=parser.integer(data, "emails_per_day", "limits", required=True, minimum=1),
        llm_spend_cap_usd_per_day=parser.number(
            data, budget_key, "limits", default=DEFAULT_DAILY_LLM_BUDGET_USD, minimum=0
        ),
        news_lookback_hours=parser.number(data, "news_lookback_hours", "limits", default=3.0, minimum=0.1),
        context_lookahead_minutes=parser.integer(
            data, "context_lookahead_minutes", "limits", default=30, minimum=0
        ),
        max_headlines=parser.integer(data, "max_headlines", "limits", default=25, minimum=1),
        backlog_max_age_hours=parser.number(data, "backlog_max_age_hours", "limits", default=3.0, minimum=0),
        stale_tick_minutes=parser.integer(data, "stale_tick_minutes", "limits", default=15, minimum=1),
        trigger_sigma_multiplier=parser.number(
            data, "trigger_sigma_multiplier", "limits", default=3.0, minimum=0
        ),
        sigma_lookback_days=parser.integer(data, "sigma_lookback_days", "limits", default=20, minimum=1),
        feed_stale_alert_hours=parser.integer(data, "feed_stale_alert_hours", "limits", default=24, minimum=1),
    )


def _env_address_list(name: str) -> tuple[str, ...] | None:
    """Read a comma-separated address list; ``None`` means "not configured"."""

    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _parse_recipients(parser: _Parser, raw: Any) -> RecipientsConfig:
    data = parser.mapping(raw, "recipients")
    parser.check_keys(data, ("sender", "to", "cc"), "recipients")
    sender = parser.string(data, "sender", "recipients", required=True)
    to = parser.strings(data, "to", "recipients")
    cc = parser.strings(data, "cc", "recipients")

    # Environment overrides keep personal addresses out of the tracked YAML.
    # Only a non-empty value overrides, so an unset variable leaves YAML intact.
    env_sender = os.environ.get("MAIL_FROM", "").strip()
    if env_sender:
        sender = env_sender
    env_to = _env_address_list("MAIL_TO")
    if env_to is not None:
        to = env_to
    env_cc = _env_address_list("MAIL_CC")
    if env_cc is not None:
        cc = env_cc

    parser.email(sender, "recipients.sender")
    if not to:
        parser.fail("recipients.to", "at least one recipient is required")
    for index, address in enumerate(to):
        parser.email(address, f"recipients.to[{index}]")
    for index, address in enumerate(cc):
        parser.email(address, f"recipients.cc[{index}]")
    return RecipientsConfig(sender=sender, to=to, cc=cc)


def _parse_models(parser: _Parser, raw: Any) -> ModelsConfig:
    data = parser.mapping(raw, "models") if raw is not None else {}
    parser.check_keys(data, ("analyst", "verifier"), "models")
    return ModelsConfig(
        analyst=parser.string(data, "analyst", "models", default=DEFAULT_LLM_MODEL),
        verifier=parser.string(data, "verifier", "models", default=DEFAULT_LLM_MODEL),
    )


_DEFAULT_BASE_URLS = {
    "opencode_go": "https://opencode.ai/inference/go",
    "opencode_payg": "https://opencode.ai/inference",
    "anthropic": "https://api.anthropic.com",
    "openai_compatible": "",
    "stub": "http://localhost",
}
_DEFAULT_KEY_ENVS = {
    "opencode_go": "OPENCODE_API_KEY",
    "opencode_payg": "OPENCODE_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "openai_compatible": "OPENAI_COMPAT_API_KEY",
    "stub": "",
}
_LLM_PROVIDERS = tuple(_DEFAULT_BASE_URLS)


def _parse_llm(parser: _Parser, raw: Any, models: ModelsConfig) -> LLMConfig:
    data = parser.mapping(raw, "llm")
    parser.check_keys(
        data,
        (
            "provider",
            "base_url",
            "model_analyst",
            "model_verifier",
            "temperature",
            "max_tokens",
            "timeout_seconds",
            "max_retries",
            "transport_retries",
            "verifier_enabled",
            "api_key_env",
        ),
        "llm",
    )
    provider = parser.string(data, "provider", "llm", default="opencode_go")
    if provider not in _LLM_PROVIDERS:
        parser.fail(
            "llm.provider",
            "must be opencode_go, opencode_payg, anthropic, openai_compatible or stub, "
            f"got {provider!r}",
        )
    base_url = parser.string(
        data, "base_url", "llm", default=_DEFAULT_BASE_URLS[provider], allow_empty=provider == "stub"
    )
    if provider != "stub" and not base_url:
        parser.fail("llm.base_url", "is required for this provider")
    if base_url:
        parsed = urlsplit(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            parser.fail("llm.base_url", f"{base_url!r} is not an http(s) URL")

    model_analyst = parser.string(data, "model_analyst", "llm", default=models.analyst)
    model_verifier = parser.string(data, "model_verifier", "llm", default=models.verifier)
    if model_analyst != models.analyst or model_verifier != models.verifier:
        parser.fail(
            "llm.model_analyst/model_verifier",
            f"disagrees with models.analyst/models.verifier ({models.analyst!r}, {models.verifier!r}); "
            "keep one source of truth",
        )

    temperature = parser.number(data, "temperature", "llm", default=0.0, minimum=0.0, maximum=2.0)
    max_tokens = parser.integer(data, "max_tokens", "llm", default=1500, minimum=1)
    timeout_seconds = parser.number(data, "timeout_seconds", "llm", default=60.0, minimum=1.0)
    # Legacy knob: accepted for old configs but superseded by transport_retries.
    max_retries = parser.integer(data, "max_retries", "llm", default=1, minimum=0)
    transport_retries = parser.integer(
        data, "transport_retries", "llm", default=1, minimum=0, maximum=1
    )
    verifier_enabled = parser.boolean(data, "verifier_enabled", "llm", default=True)
    api_key_env = parser.env_name(data, "api_key_env", "llm", default=_DEFAULT_KEY_ENVS[provider])
    if provider != "stub" and not api_key_env:
        parser.fail("llm.api_key_env", "is required for this provider")
    return LLMConfig(
        provider=provider,
        base_url=base_url,
        model_analyst=model_analyst,
        model_verifier=model_verifier,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout_seconds=timeout_seconds,
        max_retries=max_retries,
        api_key_env=api_key_env,
        transport_retries=transport_retries,
        verifier_enabled=verifier_enabled,
    )


def _parse_mail(parser: _Parser, raw: Any, recipients: RecipientsConfig) -> MailConfig:
    data = parser.mapping(raw, "mail")
    parser.check_keys(data, ("provider", "smtp", "imap"), "mail")
    raw_provider = data.get("provider", "null")
    if raw_provider is None:  # YAML `provider: null` means the null mailer.
        configured = "null"
    else:
        configured = parser.string(data, "provider", "mail", default="null")
    if configured not in ("null", "smtp", "auto"):
        parser.fail("mail.provider", f"must be null, smtp or auto, got {configured!r}")

    # ``auto`` is resolved once, at load time, using presence only.  Secrets are
    # never read into the config object; the mail transport reads the values
    # from the environment at send time.
    provider = configured
    if configured == "auto":
        has_user = bool(os.environ.get("GMAIL_USER", "").strip())
        has_password = bool(os.environ.get("GMAIL_APP_PASSWORD", "").strip())
        provider = "smtp" if (has_user and has_password and recipients.to) else "null"

    smtp_data = parser.mapping(data.get("smtp", {}), "mail.smtp")
    parser.check_keys(smtp_data, ("host", "port", "starttls", "user_env", "password_env"), "mail.smtp")
    smtp = SMTPConfig(
        host=parser.string(smtp_data, "host", "mail.smtp", default="smtp.gmail.com"),
        port=parser.integer(smtp_data, "port", "mail.smtp", default=587, minimum=1),
        starttls=parser.boolean(smtp_data, "starttls", "mail.smtp", default=True),
        user_env=parser.env_name(smtp_data, "user_env", "mail.smtp", default="GMAIL_USER"),
        password_env=parser.env_name(
            smtp_data, "password_env", "mail.smtp", default="GMAIL_APP_PASSWORD"
        ),
    )

    imap_data = parser.mapping(data.get("imap", {}), "mail.imap")
    parser.check_keys(imap_data, ("host", "port", "ssl", "user_env", "password_env"), "mail.imap")
    imap = IMAPConfig(
        host=parser.string(imap_data, "host", "mail.imap", default="imap.gmail.com"),
        port=parser.integer(imap_data, "port", "mail.imap", default=993, minimum=1),
        ssl=parser.boolean(imap_data, "ssl", "mail.imap", default=True),
        user_env=parser.env_name(imap_data, "user_env", "mail.imap", default="GMAIL_USER"),
        password_env=parser.env_name(
            imap_data, "password_env", "mail.imap", default="GMAIL_APP_PASSWORD"
        ),
    )
    return MailConfig(
        provider=provider,
        smtp=smtp,
        imap=imap,
        configured_provider=configured,
    )


def _parse_prices(parser: _Parser, raw: Any, root: Path, default_fixtures_dir: Path) -> PricesConfig:
    if raw is None:
        data: Mapping[str, Any] = {}
    else:
        data = parser.mapping(raw, "prices")
    parser.check_keys(
        data,
        ("provider", "fixtures_dir", "initial_lookback_days", "overlap_minutes"),
        "prices",
    )
    provider = parser.string(data, "provider", "prices", default="kite")
    if provider not in ("kite", "csv"):
        parser.fail("prices.provider", f"must be kite or csv, got {provider!r}")
    raw_fixtures = parser.string(
        data, "fixtures_dir", "prices", default=str(default_fixtures_dir), allow_empty=True
    )
    fixtures = Path(raw_fixtures).expanduser()
    if not fixtures.is_absolute():
        fixtures = (root / fixtures).resolve()
    return PricesConfig(
        provider=provider,
        fixtures_dir=fixtures,
        initial_lookback_days=parser.integer(
            data, "initial_lookback_days", "prices", default=30, minimum=1
        ),
        overlap_minutes=parser.integer(
            data, "overlap_minutes", "prices", default=60, minimum=0
        ),
    )


def _parse_paths(parser: _Parser, raw: Any, root: Path) -> PathsConfig:
    data = parser.mapping(raw, "paths")
    parser.check_keys(data, ("db", "log_dir", "outbox_dir", "fixtures_dir"), "paths")
    db = parser.string(data, "db", "paths", required=True)
    log_dir = parser.string(data, "log_dir", "paths", default="var/log")
    outbox_dir = parser.string(data, "outbox_dir", "paths", default="var/outbox")
    fixtures_dir = parser.string(data, "fixtures_dir", "paths", default="fixtures")

    def resolve(value: str) -> Path:
        if value == ":memory:":
            return Path(":memory:")
        path = Path(value).expanduser()
        return path if path.is_absolute() else (root / path)

    return PathsConfig(
        db=resolve(db),
        log_dir=resolve(log_dir),
        outbox_dir=resolve(outbox_dir),
        fixtures_dir=resolve(fixtures_dir),
    )


def _parse_memory(parser: _Parser, raw: Any, root: Path) -> MemoryConfig:
    """Parse the optional ``memory:`` block.

    Omitting the block yields :class:`MemoryConfig`'s defaults, so every
    existing config and test fixture keeps loading unchanged.
    """

    if raw is None:
        data: Mapping[str, Any] = {}
    else:
        data = parser.mapping(raw, "memory")
    parser.check_keys(
        data,
        (
            "enabled",
            "episodic_ttl_days",
            "transient_ttl_days",
            "structural_stale_days",
            "max_pack_facts",
            "token_cap",
            "bootstrap_days",
            "bootstrap_max_items",
            "max_items_per_cycle",
            "markdown_path",
        ),
        "memory",
    )
    defaults = MemoryConfig()
    raw_path = parser.string(
        data, "markdown_path", "memory", default=str(defaults.markdown_path)
    )
    markdown_path = Path(raw_path).expanduser()
    if not markdown_path.is_absolute():
        markdown_path = (root / markdown_path).resolve()
    return MemoryConfig(
        enabled=parser.boolean(data, "enabled", "memory", default=defaults.enabled),
        episodic_ttl_days=parser.integer(
            data, "episodic_ttl_days", "memory", default=defaults.episodic_ttl_days, minimum=1
        ),
        transient_ttl_days=parser.integer(
            data, "transient_ttl_days", "memory", default=defaults.transient_ttl_days, minimum=1
        ),
        structural_stale_days=parser.integer(
            data, "structural_stale_days", "memory", default=defaults.structural_stale_days, minimum=1
        ),
        max_pack_facts=parser.integer(
            data, "max_pack_facts", "memory", default=defaults.max_pack_facts, minimum=0
        ),
        token_cap=parser.integer(
            data, "token_cap", "memory", default=defaults.token_cap, minimum=0
        ),
        bootstrap_days=parser.integer(
            data, "bootstrap_days", "memory", default=defaults.bootstrap_days, minimum=0
        ),
        bootstrap_max_items=parser.integer(
            data,
            "bootstrap_max_items",
            "memory",
            default=defaults.bootstrap_max_items,
            minimum=0,
        ),
        max_items_per_cycle=parser.integer(
            data,
            "max_items_per_cycle",
            "memory",
            default=defaults.max_items_per_cycle,
            minimum=1,
        ),
        markdown_path=markdown_path,
    )


# ---------------------------------------------------------------------------
# Public loader
# ---------------------------------------------------------------------------


def load_config(
    config_path: str | Path | None = None,
    *,
    env_file: str | Path | None = None,
    load_env: bool = True,
) -> AppConfig:
    """Load, expand and validate the YAML config.

    Relative paths resolve against :func:`config_root`.  ``COMMODITIES_DB``, if
    set, overrides ``paths.db`` (relative values resolve against the current
    working directory, as normal env-var behaviour).  Secret values are never
    read by this function: only ``*_env`` names are stored.
    """

    path = find_config_path(config_path)
    if not path.exists():
        raise ConfigError(
            f"config file not found: {path}. Pass --config PATH or set {CONFIG_ENV_VAR}. "
            "Copy config/config.yaml into place."
        )
    if not path.is_file():
        raise ConfigError(f"config path is not a file: {path}")

    if env_file is not None:
        _load_env(path, env_file)
    elif load_env:
        _load_env(path, None)

    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        raise ConfigError(f"{path}: invalid YAML{location}: {getattr(exc, 'problem', str(exc))}") from exc
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read config: {exc}") from exc

    if document is None:
        raise ConfigError(f"{path}: config is empty")
    if not isinstance(document, Mapping):
        raise ConfigError(f"{path}: top level must be a mapping, got {type(document).__name__}")

    parser = _Parser(path)
    parser.check_keys(
        document,
        (
            "instruments",
            "feeds",
            "pollers",
            "schedule",
            "limits",
            "recipients",
            "models",
            "llm",
            "mail",
            "prices",
            "paths",
            "memory",
        ),
        "(top level)",
    )
    expanded = _expand_env(document, "", parser)
    assert isinstance(expanded, Mapping)

    instruments = _parse_instruments(parser, parser.required(expanded, "instruments", "(top level)"))
    feeds = _parse_feeds(parser, parser.required(expanded, "feeds", "(top level)"), instruments)
    pollers = _parse_pollers(parser, parser.required(expanded, "pollers", "(top level)"))
    schedule = _parse_schedule(parser, parser.required(expanded, "schedule", "(top level)"))
    limits = _parse_limits(parser, parser.required(expanded, "limits", "(top level)"))
    recipients = _parse_recipients(parser, parser.required(expanded, "recipients", "(top level)"))
    models = _parse_models(parser, expanded.get("models"))
    llm = _parse_llm(parser, parser.required(expanded, "llm", "(top level)"), models)
    mail = _parse_mail(parser, parser.required(expanded, "mail", "(top level)"), recipients)
    root = config_root(path)
    paths = _parse_paths(parser, parser.required(expanded, "paths", "(top level)"), root)
    prices = _parse_prices(
        parser,
        expanded.get("prices"),
        root,
        paths.fixtures_dir / "prices",
    )
    memory = _parse_memory(parser, expanded.get("memory"), root)

    db_override = os.environ.get(DB_ENV_VAR)
    if db_override:
        override_path = Path(db_override).expanduser()
        if override_path != Path(":memory:") and not override_path.is_absolute():
            override_path = (Path.cwd() / override_path).resolve()
        paths = PathsConfig(
            db=override_path,
            log_dir=paths.log_dir,
            outbox_dir=paths.outbox_dir,
            fixtures_dir=paths.fixtures_dir,
        )

    return AppConfig(
        config_path=path,
        instruments=instruments,
        feeds=feeds,
        pollers=pollers,
        schedule=schedule,
        limits=limits,
        recipients=recipients,
        models=models,
        llm=llm,
        mail=mail,
        prices=prices,
        paths=paths,
        memory=memory,
    )


__all__ = [
    "AppConfig",
    "CONFIG_ENV_VAR",
    "ConfigError",
    "DB_ENV_VAR",
    "DEFAULT_DAILY_LLM_BUDGET_USD",
    "DEFAULT_LLM_MODEL",
    "FeedConfig",
    "IMAPConfig",
    "InstrumentConfig",
    "LLMConfig",
    "LimitsConfig",
    "MailConfig",
    "MemoryConfig",
    "ModelsConfig",
    "PathsConfig",
    "PollerConfig",
    "PricesConfig",
    "RecipientsConfig",
    "SMTPConfig",
    "ScheduleConfig",
    "SessionConfig",
    "UTC_ISO_FORMAT",
    "config_root",
    "find_config_path",
    "load_config",
    "load_dotenv",
]
