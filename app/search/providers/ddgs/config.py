"""DDGS provider configuration.

Configuration lives in the ``search`` section of the YAML config file, in
the provider block::

    search:
      providers:
        ddgs:
          enabled: true
          timeout_seconds: 10
          proxy: ${SCRAPER_DDGS_PROXY}       # secret, never logged
          default_region: us-en
          default_backend: auto
          max_results: 25
          verify: true
          max_concurrent_searches: 4

Following the project's configuration conventions, every value can be
overridden at runtime with ``SCRAPER_SEARCH_DDGS_``-prefixed environment
variables (e.g. ``SCRAPER_SEARCH_DDGS_DEFAULT_REGION``); environment
variables take priority over YAML values, which take priority over
defaults.  YAML string values additionally support ``${VAR}`` expansion
(handled by :class:`app.core.config.Settings` before this module sees
them).

The provider is **disabled by default**: DDGS is a best-effort metasearch
scraper subject to engine rate limiting and IP blocks, so it must be
opt-in. Install the optional dependency (``pip install .[search-ddgs]``)
and self-limit requests; rely on the generic SearchCache.

``proxy`` is a secret: it is excluded from every ``model_dump()``, masked
in ``repr()``, and never appears in logs, errors, or diagnostics.
"""

from __future__ import annotations

import os
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.config import ENV_VAR_PATTERN, Settings
from app.search.providers.ddgs.mapping import AUTO_BACKEND, NAME

# Environment-variable prefix for DDGS configuration overrides.
ENV_PREFIX = "SCRAPER_SEARCH_DDGS_"

# DDGS regions are "<country>-<language>" pairs, e.g. "us-en", "uk-en".
_REGION_PATTERN = re.compile(r"^[a-z]{2}-[a-z]{2}$")

# Config keys in the order they appear in the YAML block (documented order).
_CONFIG_KEYS = (
    "enabled",
    "timeout_seconds",
    "proxy",
    "default_region",
    "default_backend",
    "max_results",
    "verify",
    "max_concurrent_searches",
)


class DdgsConfig(BaseModel):
    """Validated configuration for the DDGS search provider."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=False,
        description=(
            "Enable the DDGS provider. Disabled by default (best-effort "
            "metasearch scraping; install the optional 'search-ddgs' extra)."
        ),
    )
    timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        le=120,
        description=(
            "Per-request timeout in seconds handed to the DDGS client and "
            "used as the hard ceiling for the synchronous search call."
        ),
    )
    proxy: str | None = Field(
        default=None,
        exclude=True,
        repr=False,
        description=(
            "Optional proxy URL for outbound engine requests (e.g. a "
            "residential or rotating proxy). Secret: never logged, "
            "serialized, or returned in errors/diagnostics."
        ),
    )
    default_region: str = Field(
        default="us-en",
        description=(
            "Default DDGS region (``<country>-<language>`` pair, e.g. "
            "``us-en``, ``uk-en``, ``es-es``) used when a request does not "
            "map to one via its language."
        ),
    )
    default_backend: str = Field(
        default=AUTO_BACKEND,
        max_length=200,
        description=(
            "Default DDGS backend selection: ``auto`` (library picks the "
            "engines) or a comma-delimited engine list (e.g. ``duckduckgo,"
            "brave``). A request ``sources`` list overrides this and is "
            "validated against the known backends per vertical."
        ),
    )
    max_results: int = Field(
        default=25,
        ge=1,
        le=100,
        description=(
            "Hard cap on results per search request. Request limits above "
            "this cap are clamped (advertised via capabilities)."
        ),
    )
    verify: bool = Field(
        default=True,
        description=(
            "TLS certificate verification for outbound engine requests. "
            "Disabling it weakens transport security; keep it enabled."
        ),
    )
    max_concurrent_searches: int = Field(
        default=4,
        ge=1,
        le=32,
        description=(
            "Maximum number of DDGS searches running concurrently. DDGS "
            "scrapes search engines and hammering them with unbounded "
            "concurrency invites rate limiting and IP blocks."
        ),
    )

    @field_validator("proxy", mode="before")
    @classmethod
    def _validate_proxy(cls, v: Any) -> str | None:
        if v is None:
            return None
        v = str(v).strip()
        if not v:
            return None
        if ENV_VAR_PATTERN.fullmatch(v):
            # Unexpanded ${VAR} placeholder — treat as unset, never send it.
            return None
        return v

    @field_validator("default_region")
    @classmethod
    def _validate_region(cls, v: str) -> str:
        v = v.strip().lower()
        if not _REGION_PATTERN.match(v):
            raise ValueError(
                f"default_region must be a DDGS region like 'us-en' (country-language), got {v!r}"
            )
        return v

    @field_validator("default_backend")
    @classmethod
    def _validate_backend(cls, v: str) -> str:
        v = v.strip().lower()
        if not v:
            return AUTO_BACKEND
        return v

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return (
            f"DdgsConfig(enabled={self.enabled!r}, timeout_seconds={self.timeout_seconds!r}, "
            f"proxy={'*' * 8 if self.proxy else None!r}, default_region={self.default_region!r}, "
            f"default_backend={self.default_backend!r}, max_results={self.max_results!r}, "
            f"verify={self.verify!r}, "
            f"max_concurrent_searches={self.max_concurrent_searches!r})"
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> DdgsConfig:
        """Build a :class:`DdgsConfig` from application settings.

        Priority (highest to lowest):
          1. ``SCRAPER_SEARCH_DDGS_*`` environment variables
          2. The ``search.providers.ddgs`` YAML block
          3. Hard-coded defaults
        """
        raw_search: dict[str, Any] | None = getattr(settings, "raw_yaml_search", None)
        providers = raw_search.get("providers") if isinstance(raw_search, dict) else None
        block = providers.get(NAME) if isinstance(providers, dict) else None
        if block is None:
            block = {}
        if not isinstance(block, dict):
            raise ValueError(f"search.providers.{NAME} must be a mapping of configuration values")

        values: dict[str, Any] = {}
        for key in _CONFIG_KEYS:
            env_value = os.environ.get(ENV_PREFIX + key.upper())
            yaml_value = block.get(key)
            if env_value is not None:
                values[key] = env_value
            elif yaml_value is not None:
                values[key] = yaml_value
        return cls(**values)
