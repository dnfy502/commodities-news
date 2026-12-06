"""Canonical environment-file and secret handling.

This is the *only* module that parses ``KEY=VALUE`` env files, knows which
environment variables this project uses, and decides how a secret is masked in
output.  Both the CLI (``src/commodities/cli.py``) and the Kite auto-login
helper (``scripts/auto_zerodha_login.py``) go through it so precedence and
redaction cannot drift apart.

Precedence (highest first)
--------------------------
1. Variables already set in the process environment.
2. An explicit ``--env-file`` (or ``COMMODITIES_ENV_FILE``).
3. ``~/.config/commodities-news/env`` (unless ``COMMODITIES_NO_USER_ENV=1``).
4. The repository ``.env``.

Values are only ever reported as set/missing.  :meth:`Secrets.redact` replaces
any loaded secret value of four characters or more with ``<REDACTED>``.

Standard library only.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping

ENV_FILE_VAR = "COMMODITIES_ENV_FILE"
NO_USER_ENV_VAR = "COMMODITIES_NO_USER_ENV"
USER_ENV_FILE = Path("~/.config/commodities-news/env").expanduser()
REPO_ENV_FILE = Path(".env")
REDACTED = "<REDACTED>"

_ENV_FILE_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_TRAILING_COMMENT_RE = re.compile(r"\s+#")


class SecretError(RuntimeError):
    """A required secret is absent or an env file cannot be read."""


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SecretSpec:
    """One environment variable the project knows about.

    ``secret`` controls redaction only: a non-secret value such as a database
    path may still be shown by the doctor.  ``required`` marks the variables a
    subsystem validator insists on.
    """

    name: str
    group: str
    description: str = ""
    required: bool = False
    secret: bool = True


SECRET_SPECS: tuple[SecretSpec, ...] = (
    # LLM provider credentials.  OpenCode Go and PAYG share one key.
    SecretSpec("OPENCODE_API_KEY", "llm", "OpenCode API key (Go or PAYG)", required=True),
    SecretSpec("ANTHROPIC_API_KEY", "llm", "Anthropic API key (optional provider)"),
    SecretSpec("OPENAI_COMPAT_API_KEY", "llm", "OpenAI-compatible endpoint key"),
    SecretSpec("OPENAI_COMPAT_BASE_URL", "llm", "OpenAI-compatible base URL", secret=False),
    SecretSpec("OPENCODE_PLAN", "llm", "Override the OpenCode plan (go|payg)", secret=False),
    SecretSpec("COMMODITIES_LLM_MODEL", "llm", "Override the selftest model id", secret=False),
    SecretSpec("COMMODITIES_LLM_PLAN", "llm", "Override the selftest plan", secret=False),
    # Zerodha Kite Connect (prices).
    SecretSpec("KITE_API_KEY", "kite", "Kite Connect API key", required=True),
    SecretSpec("KITE_API_SECRET", "kite", "Kite Connect API secret", required=True),
    SecretSpec("KITE_ACCESS_TOKEN", "kite", "Kite daily access token", required=True),
    # Zerodha Kite web login (auto-login helper only).
    SecretSpec("KITE_USER_ID", "kite_autologin", "Kite user id", required=True),
    SecretSpec("KITE_PASSWORD", "kite_autologin", "Kite password", required=True),
    SecretSpec("KITE_TOTP_KEY", "kite_autologin", "Kite TOTP shared secret", required=True),
    # Gmail SMTP/IMAP plus the visible From/To/Cc headers.
    SecretSpec("GMAIL_USER", "mail", "Gmail SMTP/IMAP login", required=True),
    SecretSpec("GMAIL_APP_PASSWORD", "mail", "Gmail App Password", required=True),
    SecretSpec("MAIL_FROM", "mail", "Override recipients.sender"),
    SecretSpec("MAIL_TO", "mail", "Comma-separated override for recipients.to"),
    SecretSpec("MAIL_CC", "mail", "Comma-separated override for recipients.cc"),
    # Structured-data pollers.
    SecretSpec("EIA_API_KEY", "eia", "EIA open-data API key", required=True),
    SecretSpec("FRED_API_KEY", "fred", "FRED API key", required=True),
    # Runtime location overrides (not secrets).
    SecretSpec("COMMODITIES_DB", "runtime", "SQLite database path override", secret=False),
    SecretSpec("COMMODITIES_CONFIG", "runtime", "Config YAML path override", secret=False),
    SecretSpec(ENV_FILE_VAR, "runtime", "Explicit env file to load", secret=False),
)

SPECS_BY_NAME: dict[str, SecretSpec] = {spec.name: spec for spec in SECRET_SPECS}
KNOWN_ENV_NAMES: frozenset[str] = frozenset(SPECS_BY_NAME)
SECRET_GROUPS: dict[str, tuple[str, ...]] = {}
for _spec in SECRET_SPECS:
    SECRET_GROUPS.setdefault(_spec.group, ())
    SECRET_GROUPS[_spec.group] += (_spec.name,)


# ---------------------------------------------------------------------------
# Env-file parsing and loading
# ---------------------------------------------------------------------------


def parse_env_text(text: str, *, source: str | Path = "<env>") -> dict[str, str]:
    """Parse simple ``KEY=VALUE`` text without touching ``os.environ``.

    Supports full-line comments, blank lines, an optional ``export`` prefix,
    single/double quotes and unquoted trailing ``# comments``.  Interpolation
    and command substitution are deliberately unsupported.
    """

    values: dict[str, str] = {}
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _ENV_FILE_RE.match(line)
        if not match:
            raise SecretError(f"{source}:{lineno}: expected KEY=VALUE")
        key, value = match.group(1), match.group(2).strip()
        if value[:1] in ("'", '"'):
            quote = value[0]
            closing = value.find(quote, 1)
            if closing < 0:
                raise SecretError(f"{source}:{lineno}: unterminated quoted value")
            trailing = value[closing + 1 :].strip()
            if trailing and not trailing.startswith("#"):
                raise SecretError(f"{source}:{lineno}: unexpected text after quoted value")
            value = value[1:closing]
        else:
            comment = _TRAILING_COMMENT_RE.search(value)
            if comment:
                value = value[: comment.start()].rstrip()
        values[key] = value
    return values


def read_env_file(path: str | Path) -> dict[str, str]:
    """Return the parsed values of ``path`` (``{}`` when it does not exist)."""

    env_path = Path(path).expanduser()
    if not env_path.exists():
        return {}
    if not env_path.is_file():
        raise SecretError(f"{env_path}: expected a file")
    try:
        text = env_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SecretError(f"{env_path}: cannot read env file: {exc}") from exc
    return parse_env_text(text, source=env_path)


def load_env_file(
    path: str | Path,
    *,
    override: bool = False,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Load one env file; existing process variables win unless ``override``.

    Returns every parsed value (even one that did not overwrite the process
    environment) so callers can audit the file.
    """

    target = os.environ if environ is None else environ
    values = read_env_file(path)
    for key, value in values.items():
        if override or key not in target:
            try:
                target[key] = value  # type: ignore[index]
            except TypeError as exc:  # a read-only Mapping was supplied
                raise SecretError("env target is read-only") from exc
    return values


def _user_env_allowed() -> bool:
    return os.environ.get(NO_USER_ENV_VAR, "").strip().lower() not in ("1", "true", "yes")


def resolve_env_file(
    explicit: str | Path | None = None,
    *,
    repo_root: str | Path | None = None,
    include_user: bool = True,
) -> Path | None:
    """Resolve the env file to use, honouring the documented precedence."""

    if explicit is not None:
        return Path(explicit).expanduser()
    from_env = os.environ.get(ENV_FILE_VAR, "").strip()
    if from_env:
        return Path(from_env).expanduser()
    if include_user and _user_env_allowed() and USER_ENV_FILE.is_file():
        return USER_ENV_FILE
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    candidate = root / REPO_ENV_FILE
    if candidate.is_file():
        return candidate
    return None


def candidate_env_files(
    explicit: str | Path | None = None,
    *,
    repo_root: str | Path | None = None,
    include_user: bool = True,
) -> list[Path]:
    """Every env file to load, highest precedence first."""

    if explicit is not None:
        return [Path(explicit).expanduser()]
    from_env = os.environ.get(ENV_FILE_VAR, "").strip()
    if from_env:
        return [Path(from_env).expanduser()]
    candidates: list[Path] = []
    if include_user and _user_env_allowed():
        candidates.append(USER_ENV_FILE)
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    candidates.append(root / REPO_ENV_FILE)
    cwd_env = Path.cwd() / REPO_ENV_FILE
    if cwd_env not in candidates:
        candidates.append(cwd_env)
    return candidates


def load_env_files(
    explicit: str | Path | None = None,
    *,
    repo_root: str | Path | None = None,
    include_user: bool = True,
    override: bool = False,
    environ: Mapping[str, str] | None = None,
    require_explicit: bool = True,
) -> dict[str, str]:
    """Load env files in precedence order and return the merged values.

    The first file that defines a key wins because later files never overwrite
    a variable that is already present.  A missing explicit file is an error
    (``require_explicit``); missing fallback files are skipped.
    """

    loaded: dict[str, str] = {}
    for index, path in enumerate(
        candidate_env_files(explicit, repo_root=repo_root, include_user=include_user)
    ):
        is_explicit = explicit is not None or os.environ.get(ENV_FILE_VAR, "").strip()
        if not path.exists():
            if is_explicit and require_explicit:
                raise SecretError(f"env file not found: {path}")
            continue
        values = load_env_file(path, override=override, environ=environ)
        for key, value in values.items():
            loaded.setdefault(key, value)
    return loaded


# ---------------------------------------------------------------------------
# Secrets helper
# ---------------------------------------------------------------------------


class Secrets:
    """A read-only view of known environment variables with masked output."""

    __slots__ = ("_values", "_missing")

    def __init__(
        self,
        values: Mapping[str, str] | None = None,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        source = os.environ if environ is None else environ
        merged: dict[str, str] = {}
        for name in KNOWN_ENV_NAMES:
            value = source.get(name, "")
            if value:
                merged[name] = value
        for name, value in (values or {}).items():
            if value:
                merged[str(name)] = str(value)
        self._values = merged
        self._missing = frozenset(
            spec.name for spec in SECRET_SPECS if spec.required and not merged.get(spec.name)
        )

    # -- presentation ---------------------------------------------------

    def __repr__(self) -> str:
        return (
            f"Secrets(loaded={len(self._values)}, "
            f"missing_required={len(self._missing)})"
        )

    def __str__(self) -> str:
        return self.__repr__()

    # -- access ---------------------------------------------------------

    def get(self, name: str, default: str = "") -> str:
        """Return a value (never log it) or ``default`` when unset/empty."""

        value = self._values.get(name, "")
        return value if value else default

    def has(self, name: str) -> bool:
        return bool(self.get(name).strip())

    def as_dict(self, group: str | Iterable[str] | None = None) -> dict[str, str]:
        names = self._names_for(group)
        return {name: self._values[name] for name in sorted(names) if name in self._values}

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._values))

    # -- validation -----------------------------------------------------

    def _names_for(self, group: str | Iterable[str] | None) -> set[str]:
        if group is None:
            return set(KNOWN_ENV_NAMES)
        groups = (group,) if isinstance(group, str) else tuple(group)
        names: set[str] = set()
        for name in groups:
            if name not in SECRET_GROUPS:
                raise SecretError(
                    f"unknown secret group {name!r}; known: {', '.join(sorted(SECRET_GROUPS))}"
                )
            names.update(SECRET_GROUPS[name])
        return names

    def missing(self, group: str | Iterable[str]) -> tuple[str, ...]:
        """Required variable names in ``group`` that have no value."""

        names = self._names_for(group)
        return tuple(
            sorted(
                spec.name
                for spec in SECRET_SPECS
                if spec.name in names and spec.required and not self._values.get(spec.name)
            )
        )

    def validate(self, group: str | Iterable[str]) -> bool:
        return not self.missing(group)

    def require(self, group: str | Iterable[str]) -> dict[str, str]:
        """Return the group's values or raise naming only the missing keys."""

        missing = self.missing(group)
        if missing:
            groups = (group,) if isinstance(group, str) else tuple(group)
            raise SecretError(
                f"missing required secret(s) for {', '.join(groups)}: " + ", ".join(missing)
            )
        names = self._names_for(group)
        return {name: self._values[name] for name in sorted(names) if name in self._values}

    # -- redaction ------------------------------------------------------

    def redact(self, text: object) -> str:
        """Replace every loaded secret value of >= 4 characters."""

        result = str(text)
        secrets_to_mask = {
            value
            for name, value in self._values.items()
            if SPECS_BY_NAME.get(name, SecretSpec(name, "extra")).secret
            and len(value) >= 4
        }
        for value in sorted(secrets_to_mask, key=len, reverse=True):
            result = result.replace(value, REDACTED)
        return result


def from_environment(environ: Mapping[str, str] | None = None) -> Secrets:
    return Secrets(environ=environ)


def redact(text: object, *, secrets: Secrets | None = None) -> str:
    """Module-level redaction using the process environment by default."""

    return (secrets or from_environment()).redact(text)


# ---------------------------------------------------------------------------
# Env-file audit
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EnvFileAudit:
    """Non-secret facts about one env file and its directory."""

    path: Path
    exists: bool
    file_mode: int | None
    dir_mode: int | None
    keys: tuple[str, ...] = ()
    missing_keys: tuple[str, ...] = ()
    unknown_keys: tuple[str, ...] = ()
    unused_keys: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.problems and not self.missing_keys

    def lines(self) -> tuple[str, ...]:
        return self.problems + tuple(
            f"missing key {name}" for name in self.missing_keys
        ) + tuple(f"unknown/unused key {name}" for name in self.unknown_keys)


def audit_env_file(
    path: str | Path,
    *,
    required: Iterable[str] = (),
    used: Iterable[str] | None = None,
) -> EnvFileAudit:
    """Audit permissions, required keys and unknown/unused keys.

    Never returns or prints a value.  ``used`` is the set of names the current
    configuration actually reads; when given, known keys outside it are
    reported as unused.
    """

    env_path = Path(path).expanduser()
    if not env_path.exists():
        return EnvFileAudit(
            path=env_path,
            exists=False,
            file_mode=None,
            dir_mode=None,
            missing_keys=tuple(sorted(set(required))),
        )

    problems: list[str] = []
    try:
        info = env_path.stat()
    except OSError as exc:
        return EnvFileAudit(
            path=env_path,
            exists=True,
            file_mode=None,
            dir_mode=None,
            problems=(f"cannot stat env file: {exc}",),
        )
    file_mode = stat.S_IMODE(info.st_mode)
    if file_mode & 0o077:
        problems.append(f"env file mode {file_mode:04o} (expected 0600)")

    try:
        dir_info = env_path.parent.stat()
        dir_mode: int | None = stat.S_IMODE(dir_info.st_mode)
    except OSError as exc:
        dir_mode = None
        problems.append(f"cannot stat env directory: {exc}")
    if dir_mode is not None and dir_mode & 0o077:
        problems.append(f"env directory mode {dir_mode:04o} (expected 0700)")

    try:
        values = read_env_file(env_path)
    except SecretError as exc:
        return EnvFileAudit(
            path=env_path,
            exists=True,
            file_mode=file_mode,
            dir_mode=dir_mode,
            problems=tuple(problems) + (str(exc),),
        )

    keys = tuple(sorted(values))
    missing = tuple(sorted(set(required) - set(values)))
    unknown = tuple(sorted(name for name in values if name not in KNOWN_ENV_NAMES))
    unused: tuple[str, ...] = ()
    if used is not None:
        used_set = set(used)
        unused = tuple(
            sorted(
                name
                for name in values
                if name in KNOWN_ENV_NAMES and name not in used_set
            )
        )
    return EnvFileAudit(
        path=env_path,
        exists=True,
        file_mode=file_mode,
        dir_mode=dir_mode,
        keys=keys,
        missing_keys=missing,
        unknown_keys=unknown,
        unused_keys=unused,
        problems=tuple(problems),
    )


__all__ = [
    "ENV_FILE_VAR",
    "EnvFileAudit",
    "KNOWN_ENV_NAMES",
    "NO_USER_ENV_VAR",
    "REDACTED",
    "REPO_ENV_FILE",
    "SECRET_GROUPS",
    "SECRET_SPECS",
    "SPECS_BY_NAME",
    "SecretError",
    "SecretSpec",
    "Secrets",
    "USER_ENV_FILE",
    "audit_env_file",
    "candidate_env_files",
    "from_environment",
    "load_env_file",
    "load_env_files",
    "parse_env_text",
    "read_env_file",
    "redact",
    "resolve_env_file",
]
