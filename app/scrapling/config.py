"""Scrapling MCP client configuration.

Scrapling is an **external** service: the official ``pyd4vinci/scrapling``
(or ``ghcr.io/d4vinci/scrapling``) image running its MCP server over the
Streamable HTTP transport (``scrapling mcp --http --host 0.0.0.0``).  It is
never embedded in or launched by this application — the client only talks to
it over HTTP.

Configuration lives on :class:`app.core.config.Settings` (flat fields,
``SCRAPER_`` env prefix), so the effective environment variables are:

* ``SCRAPER_SCRAPLING_ENABLED``
* ``SCRAPER_SCRAPLING_BASE_URL`` — e.g. ``http://scrapling:8000``
* ``SCRAPER_SCRAPLING_AUTH_TOKEN`` — the bearer token the server enforces
  (``SCRAPLING_MCP_AUTH_TOKEN`` on the Scrapling side).  The MCP HTTP
  transport *refuses to start* without a token, so this is required whenever
  the client is enabled.
* ``SCRAPER_SCRAPLING_TIMEOUT_SECONDS`` — per-request client timeout
* ``SCRAPER_SCRAPLING_PAGE_TIMEOUT_MS`` — default browser timeout handed to
  the ``browser_fetch_once`` tool
* ``SCRAPER_SCRAPLING_SOLVE_CLOUDFLARE`` — default Cloudflare challenge
  solving behaviour
* ``SCRAPER_SCRAPLING_MAX_CONCURRENCY`` — connection cap for the client

Secrets (``auth_token``) are excluded from ``model_dump()`` and masked in
``repr()``; they are never logged and never appear in raised errors.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.config import Settings

__all__ = ["ScraplingConfig", "NAME"]

NAME = "scrapling"
_BASE_URL_PATTERN = re.compile(r"^https?://[^\s/][^\s]*$")


class ScraplingConfig(BaseModel):
    """Runtime configuration for the Scrapling MCP client."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=False,
        description="Whether the Scrapling client is constructed at startup.",
    )
    base_url: str | None = Field(
        default=None,
        description="Scrapling MCP base URL, e.g. http://scrapling:8000.",
    )
    auth_token: str | None = Field(
        default=None,
        exclude=True,
        repr=False,
        description="Bearer token for the MCP HTTP transport. Never serialized.",
    )
    timeout_seconds: float = Field(
        default=120.0,
        gt=0,
        le=3600,
        description="Per-request client timeout (covers slow Cloudflare solves).",
    )
    page_timeout_ms: int = Field(
        default=30000,
        ge=1000,
        le=300000,
        description="Default navigation/operation timeout (ms) for browser_fetch_once.",
    )
    solve_cloudflare: bool = Field(
        default=False,
        description="Attempt Cloudflare Turnstile/interstitial solving by default.",
    )
    max_concurrency: int = Field(
        default=5,
        ge=1,
        le=100,
        description="Maximum concurrent Scrapling requests (HTTP connection cap).",
    )

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip().rstrip("/")
        if not v:
            return None
        if not _BASE_URL_PATTERN.match(v):
            raise ValueError("base_url must be an absolute http(s) URL")
        return v

    @field_validator("auth_token", mode="before")
    @classmethod
    def _validate_secret(cls, v: object) -> str | None:
        if v is None:
            return None
        v = str(v).strip()
        if not v or v.startswith("${"):
            # Unexpanded ${VAR} placeholder — treat as unset, never send it.
            return None
        return v

    @model_validator(mode="after")
    def _validate_enabled(self) -> ScraplingConfig:
        if self.enabled and not self.base_url:
            raise ValueError(f"{NAME} is enabled but base_url is not configured")
        return self

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return (
            f"ScraplingConfig(enabled={self.enabled!r}, base_url={self.base_url!r}, "
            f"timeout_seconds={self.timeout_seconds!r}, "
            f"page_timeout_ms={self.page_timeout_ms!r}, "
            f"solve_cloudflare={self.solve_cloudflare!r}, "
            f"max_concurrency={self.max_concurrency!r}, "
            f"auth_token={'*' * 8 if self.auth_token else None!r})"
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> ScraplingConfig:
        """Build from the flat ``scrapling_*`` :class:`Settings` fields."""
        return cls(
            enabled=settings.scrapling_enabled,
            base_url=settings.scrapling_base_url,
            auth_token=settings.scrapling_auth_token,
            timeout_seconds=settings.scrapling_timeout_seconds,
            page_timeout_ms=settings.scrapling_page_timeout_ms,
            solve_cloudflare=settings.scrapling_solve_cloudflare,
            max_concurrency=settings.scrapling_max_concurrency,
        )
