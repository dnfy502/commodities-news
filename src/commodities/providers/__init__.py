"""Provider factories: config in, concrete adapter out.

The cycle and CLI use only these functions so the choice of network provider
is a config change.  The legacy singular names (``build_llm_client``) and the
old ``build_mailer`` error behaviour are kept for the foundation-phase tests;
new code should use the plural/auto-resolving functions.
"""

from __future__ import annotations

from ..config import AppConfig, config_root
from ..mail.mailer import build_mailer as _mail_build_mailer
from .llm import LLMClient, LLMRequest, LLMResponse, StubLLM
from .mail import Mailer, MailResult, MailerError, NullMailer
from .news import FeedPollResult, NewsProvider, RssNewsProvider
from .prices import CsvReplayProvider, KiteProvider, PriceProvider, PriceProviderError


# ---------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------


def build_llm_clients(config: AppConfig) -> tuple[LLMClient, LLMClient]:
    """Return ``(analyst_client, verifier_client)`` from ``config.llm``.

    Delegates to :func:`commodities.llm.build_llm_clients`, which implements
    OpenCode Go/PAYG, Anthropic, OpenAI-compatible and the stub.  Construction
    never reads a key and never opens a socket.
    """

    from ..llm.transports import build_llm_clients as _build

    return _build(config)


def build_llm_client(config: AppConfig) -> LLMClient:
    """Legacy single-client helper (stub only).

    Kept because the foundation tests import it.  New code must call
    :func:`build_llm_clients` so the verifier can use a different model.
    """

    if config.llm.provider == "stub":
        return StubLLM(model=config.llm.model_analyst)
    raise NotImplementedError(
        f"llm.provider={config.llm.provider!r} is implemented in phase 5. "
        "Set llm.provider: stub in config.yaml for an offline run."
    )


# ---------------------------------------------------------------------------
# Prices
# ---------------------------------------------------------------------------


def build_price_provider(config: AppConfig):
    """Build the configured price provider.

    ``kite`` needs KITE_API_KEY and KITE_ACCESS_TOKEN and raises
    :class:`KiteAuthError` when they are absent.  ``csv`` reads the synthetic
    fixtures and needs no network.
    """

    section = getattr(config, "prices", None)
    provider = getattr(section, "provider", "kite") if section is not None else "kite"
    if provider == "csv":
        fixtures = getattr(section, "fixtures_dir", None)
        if fixtures is None:
            raise PriceProviderError("prices.fixtures_dir is required for provider csv")
        return CsvReplayProvider(fixtures)
    if provider == "kite":
        return KiteProvider.from_config(config)
    raise PriceProviderError(f"unknown prices.provider {provider!r}; expected kite or csv")


# ---------------------------------------------------------------------------
# News
# ---------------------------------------------------------------------------


def build_news_provider(config: AppConfig) -> NewsProvider:
    """Return the RSS provider with its robots cache under the project."""

    cache = config_root(config.config_path) / "var" / "cache" / "robots"
    return RssNewsProvider(cache_dir=cache)


# ---------------------------------------------------------------------------
# Mail
# ---------------------------------------------------------------------------


def build_mailer(config: AppConfig, dry_run: bool = True) -> Mailer:
    """Build the configured mailer.

    ``dry_run`` or ``mail.provider: null`` always yields the disk-only
    :class:`NullMailer`.  Live SMTP uses :func:`commodities.mail.build_mailer`
    and therefore the real Gmail transport when credentials are present.  The
    legacy foundation test expects ``NotImplementedError`` when SMTP is chosen
    without credentials; the config already resolves ``auto`` to ``null`` in
    that case, so this path is explicit ``provider: smtp`` only.
    """

    if dry_run or config.mail.provider == "null":
        return NullMailer(
            config.paths.outbox_dir,
            sender=config.recipients.sender,
            cc=config.recipients.cc,
        )
    if config.mail.provider == "smtp":
        try:
            return _mail_build_mailer(config, dry_run=False)
        except MailerError as exc:
            raise NotImplementedError(
                f"mail.provider=smtp is not usable: {exc}"
            ) from exc
    raise NotImplementedError(f"unknown mail provider {config.mail.provider!r}")


__all__ = [
    "CsvReplayProvider",
    "FeedPollResult",
    "KiteProvider",
    "LLMClient",
    "LLMRequest",
    "LLMResponse",
    "MailResult",
    "Mailer",
    "MailerError",
    "NewsProvider",
    "NullMailer",
    "PriceProvider",
    "PriceProviderError",
    "RssNewsProvider",
    "StubLLM",
    "build_llm_client",
    "build_llm_clients",
    "build_mailer",
    "build_news_provider",
    "build_price_provider",
]
