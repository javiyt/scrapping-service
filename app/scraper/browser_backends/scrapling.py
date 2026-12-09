"""Scrapling-backed browser fetcher — an optional fallback browser backend.

Scrapling (``pyd4vinci/scrapling``) is an external long-running service
consumed purely over HTTP through
:class:`app.scrapling.client.ScraplingClient` (its MCP server, Streamable
HTTP transport).  Nothing is launched here.

This module adapts the Scrapling MCP client to the
:class:`app.scraper.browser_backend.BrowserBackend` contract so the scraper
service can use it as a fallback after the primary backend (and Camofox)
fail.  Its niche is Cloudflare Turnstile/interstitial pages the other
backends cannot pass: the one-shot ``browser_fetch_once`` tool solves them
when ``solve_cloudflare`` is enabled.

Fetch lifecycle (single one-shot tool call, no sessions to clean up):

1. call ``browser_fetch_once`` with the full option surface (URL, wait
   selector, timeout, network-idle, proxy, cookies, extra headers,
   Cloudflare solving),
2. receive ``{status, content[], url}`` — the rendered HTML document,
3. map it onto :class:`~app.scraper.http_fetcher.FetchResult`.

Capability mapping (ticket #183 options):

* ``block_resources`` → the tool's coarser ``disable_resources`` flag
  (blocks fonts/images/media/stylesheet **and** more), reported as a
  warning because it is a superset of what was requested.
* ``block_patterns`` (ad/domain blocking) → no direct equivalent; the
  Scrapling browser already blocks ~3,500 known ad/tracker domains
  automatically, and custom domains are reported as a warning.
* ``capture_options`` (network capture) → no equivalent in a one-shot MCP
  fetch; reported as a warning, mirroring the Camofox backend.
* ``scroll_config`` / ``screenshot_path`` → no-ops (contract compatibility).
"""

from __future__ import annotations

import logging
import time
from typing import Any

from app.core.config import Settings
from app.core.errors import BrowserError, ScraplingError, TimeoutError
from app.scraper.http_fetcher import FetchResult
from app.scrapling.client import ScraplingClient
from app.scrapling.config import ScraplingConfig

logger = logging.getLogger("scraper-api.fetcher.scrapling")

NAME = "scrapling"
SCRAPLING_NAME = NAME


def _playwright_cookies(cookies: list[dict] | None, final_url: str) -> list[dict[str, Any]]:
    """Map request cookies to Playwright cookie-param dicts.

    Cookie dicts (from :func:`app.scraper.cookies.cookies_for_url`) may or may
    not carry a ``domain``; when absent the target URL's host is used so the
    cookie is scoped to the page it was matched for.  Values are never logged.
    """
    if not cookies:
        return []
    try:
        from urllib.parse import urlparse

        host = urlparse(final_url).hostname or ""
    except Exception:  # noqa: BLE001 - never fail the fetch over cookie mapping
        host = ""
    result: list[dict[str, Any]] = []
    for cookie in cookies:
        domain = cookie.get("domain") or host
        if not domain:
            continue
        try:
            result.append(
                {
                    "name": cookie["name"],
                    "value": cookie["value"],
                    "domain": domain,
                    "path": cookie.get("path") or "/",
                }
            )
        except (KeyError, TypeError):
            logger.debug("Skipping malformed cookie for Scrapling fetch")
    return result


class ScraplingBrowserBackend:
    """A :class:`BrowserBackend` backed by the external Scrapling service."""

    def __init__(
        self,
        config: ScraplingConfig,
        client: ScraplingClient | None = None,
        *,
        timeout_seconds: float | None = None,
        page_timeout_ms: int | None = None,
    ) -> None:
        self._config = config
        if client is None:
            if not config.enabled or not config.base_url:
                raise ValueError("Scrapling backend requires an enabled scrapling client config")
            client = ScraplingClient(config)
        self._client = client
        self._timeout = timeout_seconds or config.timeout_seconds
        self._page_timeout_ms = page_timeout_ms or config.page_timeout_ms

    # ------------------------------------------------------------------ contract

    @property
    def name(self) -> str:
        return NAME

    async def fetch(
        self,
        url: str,
        timeout_seconds: int | None = None,
        wait_until: str = "networkidle",
        wait_selector: str | None = None,
        scroll_config: dict[str, Any] | None = None,
        screenshot_path: str | None = None,
        proxy_url: str | None = None,
        cookies: list[dict] | None = None,
        extra_headers: dict[str, str] | None = None,
        block_patterns: list[str] | None = None,
        block_resources: list[str] | None = None,
        capture_options: dict[str, Any] | None = None,
    ) -> FetchResult:
        """Fetch *url* through Scrapling and return the rendered HTML document.

        ``scroll_config``/``screenshot_path`` are accepted for contract
        compatibility and are no-ops.  ``block_patterns`` has no Scrapling
        equivalent (its browser auto-blocks known ad/tracker domains) and
        ``capture_options`` has none in a one-shot fetch — both are reported
        in ``result.warnings`` instead of failing.  ``block_resources`` maps
        onto the coarser ``disable_resources`` flag, also reported.
        """
        warnings: list[str] = []
        disable_resources = False
        if block_resources:
            disable_resources = True
            warnings.append(
                "scrapling backend applied its coarser disable_resources block "
                "(fonts, images, media, stylesheets and more) instead of the "
                "exact requested resource list."
            )
        if block_patterns:
            warnings.append(
                "scrapling backend does not support custom ad/domain blocking; "
                "known ad/tracker domains are blocked automatically, but the "
                "requested patterns were not applied."
            )
        if capture_options and capture_options.get("capture_requests"):
            warnings.append(
                "scrapling backend cannot capture background network requests "
                "during a one-shot fetch."
            )

        page_timeout_ms = int(timeout_seconds * 1000) if timeout_seconds else self._page_timeout_ms
        start = time.monotonic()
        try:
            result = await self._client.fetch_once(
                url,
                timeout_ms=page_timeout_ms,
                wait_selector=wait_selector,
                network_idle=wait_until in ("networkidle", "networkidle0"),
                proxy_url=proxy_url,
                cookies=_playwright_cookies(cookies, url),
                extra_headers=extra_headers,
                disable_resources=disable_resources,
            )
        except (ScraplingError, TimeoutError) as exc:
            raise BrowserError(
                "Scrapling browser fetch failed",
                details={"backend": self.name, "url": url, "error": exc.message},
            ) from exc
        return FetchResult(
            html=result.html,
            status_code=result.status or 200,
            final_url=result.url or url,
            headers={},
            elapsed_ms=int((time.monotonic() - start) * 1000),
            backend_name=self.name,
            backend_metadata={"via": "scrapling"},
            warnings=warnings or None,
        )

    async def health(self) -> bool:
        """Cheap probe: a single MCP ``initialize`` handshake (no fetch)."""
        if self._client is None:
            return False
        status = await self._client.probe_health()
        return bool(status.available)

    def close(self) -> None:
        """Release owned resources.  Shared client is closed by the app."""
        # Closing the httpx client is async and owned by the application
        # lifecycle when shared; there is nothing to release synchronously
        # here (one-shot fetches hold no server-side state).


def build_scrapling_backend(
    settings: Settings, client: ScraplingClient | None = None
) -> ScraplingBrowserBackend | None:
    """Build the Scrapling backend from settings, or ``None`` when not configured.

    Returns ``None`` when no client is provided *and* the ``scrapling``
    settings are absent/disabled (the backend is optional).  When a shared
    client is provided it is reused.
    """
    if client is None:
        config = ScraplingConfig.from_settings(settings)
        if not config.enabled:
            return None
        if not config.base_url:
            logger.warning("Scrapling backend configured but base_url missing; disabling it")
            return None
        return ScraplingBrowserBackend(config)
    return ScraplingBrowserBackend(ScraplingConfig.from_settings(settings), client=client)


__all__ = ["ScraplingBrowserBackend", "build_scrapling_backend", "NAME", "SCRAPLING_NAME"]
