"""Core scraper service — orchestrates caching, fetching, and domain policies."""

import json
import logging
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.cache.contract import CacheBackend
from app.cache.models import CacheEntry
from app.camofox.client import CamofoxClient
from app.core.config import Settings
from app.core.errors import (
    BrowserError,
    HttpError,
    InternalError,
    ScraperError,
    SecurityError,
    TimeoutError,
    ValidationError,
)
from app.core.security import (
    compute_domain,
    validate_proxy_url,
    validate_url,
)
from app.metrics.prometheus import get_metrics
from app.scraper.browser_backend import BrowserBackend
from app.scraper.browser_backends import BrowserBackendOrchestrator, build_botasaurus_backend
from app.scraper.browser_backends.camofox import build_camofox_backend
from app.scraper.browser_backends.scrapling import build_scrapling_backend
from app.scraper.browser_fetcher import BrowserFetcher
from app.scraper.browser_pool import BrowserFetcherPool
from app.scraper.cookies import cookies_for_url, parse_cookie_config
from app.scraper.domain_policy import DomainRateLimiter
from app.scraper.headers import parse_header_config
from app.scraper.http_fetcher import FetchResult, HttpFetcher
from app.scraper.impersonating_fetcher import ImpersonatingFetcher
from app.scraper.network_policy import (
    DomainBlocklist,
    parse_capture_options,
    parse_request_policy,
)
from app.scraper.normalizer import make_cache_key
from app.scrapling.client import ScraplingClient

logger = logging.getLogger("scraper-api.service")

# Minimum HTML body length (bytes) below which we consider the response
# blocked / empty and fall back to browser mode in ``auto``.
MIN_VALID_HTML_LENGTH = 500

# HTTP status codes that look like a block page rather than real content.
BLOCKED_STATUS_CODES = {403, 429, 503, 444}

# Response-body markers that strongly indicate an anti-bot/interstitial page.
# Keep these specific: common words like "blocked" appear in ordinary scripts
# and metadata on large news sites, and would otherwise cause false browser
# fallbacks for perfectly valid HTTP responses.
BLOCKED_BODY_PATTERNS = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\baccess denied\b",
        r"\bcaptcha\b",
        r"\bunusual traffic\b",
        r"\bplease complete the security check\b",
        r"\byou (?:have been|are) blocked\b",
        r"\brequest (?:has been )?blocked\b",
        r"\btemporarily blocked\b",
        r"\bcf-browser-verification\b",
        r"\bchallenge-platform\b",
    )
]


class ScraperService:
    """Orchestrates URL scraping with caching, domain policies, and mode fallback.

    Typical flow:

    1. Validate and normalise the URL.
    2. Apply domain policy (rate limiting).
    3. Check cache (unless ``force_refresh``).
    4. Fetch via HTTP or browser, with auto-fallback.
    5. Store result in cache.
    6. Return structured response.
    """

    def __init__(
        self,
        settings: Settings,
        cache: CacheBackend,
        browser_fetcher_pool: BrowserFetcherPool | None = None,
        camofox_client: CamofoxClient | None = None,
        scrapling_client: ScraplingClient | None = None,
    ) -> None:
        self.settings = settings
        self.cache = cache
        self._browser_fetcher_pool = browser_fetcher_pool
        self._camofox_client = camofox_client
        self._scrapling_client = scrapling_client

        # Resolve global proxy URL.
        self._proxy_url: str | None = None
        if settings.proxy_enabled and settings.proxy_url:
            self._proxy_url = settings.proxy_url

        # HTTP fetcher
        self.http_fetcher = HttpFetcher(
            timeout_seconds=settings.scraper_timeout_seconds,
            max_concurrency=settings.scraper_max_concurrency,
            proxy_url=self._proxy_url,
        )

        # Impersonating fetcher (curl_cffi)
        self.impersonating_fetcher: ImpersonatingFetcher | None = None
        if settings.scraper_http_impersonate:
            try:
                self.impersonating_fetcher = ImpersonatingFetcher(
                    timeout_seconds=settings.scraper_timeout_seconds,
                    max_concurrency=settings.scraper_max_concurrency,
                    proxy_url=self._proxy_url,
                )
            except ImportError:
                logger.warning(
                    "curl_cffi not available; impersonating fetcher disabled "
                    "despite scraper_http_impersonate setting"
                )

        # Browser backend abstraction (lazy).  Botasaurus is primary; Camofox
        # is an optional fallback when a client is configured.
        self._browser_backend: BrowserBackend | None = None
        # Legacy direct BrowserFetcher (used only when no orchestrator is built).
        self._browser_fetcher: BrowserFetcher | None = None
        # Extract window size from arguments if present.
        window_size = (1366, 768)
        filtered_args = list(settings.browser_arguments)
        for a in list(filtered_args):
            if a.startswith("--window-size="):
                ws = a.split("=", 1)[1]
                window_size = tuple(int(x) for x in ws.split(","))
                filtered_args.remove(a)
        # Determine user agent based on the configured profile.
        ua_profile = settings.scraper_user_agent_profile
        if ua_profile == "mobile_es":
            user_agent = (
                "Mozilla/5.0 (Linux; Android 14; Pixel 8) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/125.0.0.0 Mobile Safari/537.36"
            )
        else:  # desktop_es (default)
            user_agent = (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/125.0.0.0 Safari/537.36"
            )
        self._browser_fetcher_args = {
            "headless": settings.scraper_headless,
            "arguments": filtered_args,
            "timeout_seconds": settings.scraper_timeout_seconds,
            "user_agent": user_agent,
            "window_size": window_size,
            "proxy_url": self._proxy_url,
            "idle_timeout_seconds": settings.browser_idle_timeout_seconds,
            "max_uses": settings.browser_max_uses,
        }

        # Domain rate limiter
        self.rate_limiter = DomainRateLimiter(settings)

        # Debug directory (optional — fail gracefully if unwritable)
        self.debug_dir = Path(settings.debug_dir)
        try:
            self.debug_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            logger.warning(
                "Cannot create debug directory %s — debug features disabled",
                self.debug_dir,
            )
            self.debug_dir = Path("/tmp/scraper-debug")
            self.debug_dir.mkdir(parents=True, exist_ok=True)

    # --------------------------------------------------------------- browser

    @property
    def browser_fetcher(self) -> BrowserFetcher:
        """Backward-compatible accessor for the underlying Botasaurus
        :class:`BrowserFetcher` (the *primary* browser backend's driver).

        The service itself no longer drives this object directly — it talks to
        the :attr:`browser_backend` contract.  This accessor is kept so existing
        tests and integrations that inspect the low-level fetcher keep working.
        """
        if self._browser_fetcher_pool is not None:
            # The pool returns a BrowserFetcher; expose it as the primary backend.
            return self._browser_fetcher_pool.get(self._browser_fetcher_args)
        if self._browser_fetcher is None:
            self._browser_fetcher = BrowserFetcher(**self._browser_fetcher_args)
        return self._browser_fetcher

    @property
    def browser_backend(self) -> BrowserBackend:
        """The backend the scraper service uses for all browser fetching.

            * When an external :class:`BrowserBackend` (typically the
              :class:`BrowserBackendOrchestrator`) is injected, it is used directly.
            * Otherwise a Botasaurus backend is built from the shared pool (the
              pool owns the expensive driver) or constructed directly.

        BrowserBotasaurus is always the *primary* backend; the Camofox and
        Scrapling (ticket #184) backends are optional fallbacks that only
        participate when they are listed in ``browser_fallback_backends`` *and*
        available (a Camofox client / enabled Scrapling settings).  When no
        fallback is configured the orchestrator is not created and the service
        uses the primary Botasaurus backend directly (fully backward
        compatible).
        """
        if self._browser_backend is not None:
            return self._browser_backend

        from app.scraper.browser_backends.botasaurus import BotasaurusBackend

        # Primary backend is always Botasaurus.  When a shared pool exists we
        # wrap the *actual* pool fetcher (so the orchestrator and the
        # ``browser_fetcher`` accessor resolve to the same shared driver);
        # otherwise we build one from the service's own fetcher or the
        # browser-args dict.
        primary: BrowserBackend
        if self._browser_fetcher_pool is not None:
            primary = build_botasaurus_backend(
                self._browser_fetcher_args,
                fetcher=self._browser_fetcher_pool.get(self._browser_fetcher_args),
            )
        elif self._browser_fetcher is not None:
            primary = BotasaurusBackend.fetcher_only(self._browser_fetcher)
        else:
            primary = build_botasaurus_backend(self._browser_fetcher_args)

        # Fallback backends come from the bounded, operator-configured set —
        # tried in list order (e.g. ``["camofox", "scrapling"]`` gives
        # botasaurus -> camofox -> scrapling).  Camofox only participates when
        # it is *both* listed and a client is available; Scrapling (ticket
        # #184) participates when it is listed and either a shared client was
        # injected or the settings enable it.  Botasaurus can never be a
        # fallback (it is the primary).
        fallback_names = list(self.settings.browser_fallback_backends or [])
        fallbacks: list[BrowserBackend] = []
        for name in fallback_names:
            if name == "camofox" and self._camofox_client is not None:
                fallbacks.append(build_camofox_backend(self.settings, client=self._camofox_client))
            elif name == "scrapling":
                scrapling = build_scrapling_backend(self.settings, client=self._scrapling_client)
                if scrapling is not None:
                    fallbacks.append(scrapling)
                else:
                    logger.warning(
                        "'scrapling' is listed in browser_fallback_backends but is "
                        "not configured (SCRAPER_SCRAPLING_ENABLED/base_url); skipping it"
                    )

        backends = ([primary] if primary is not None else []) + fallbacks
        if not backends:
            raise RuntimeError("No browser backend is available")

        if len(backends) > 1:
            self._browser_backend = BrowserBackendOrchestrator(backends)
        else:
            self._browser_backend = backends[0]
        return self._browser_backend

    def close(self) -> None:
        """Close resources owned by this service instance."""
        if self._browser_backend is not None:
            self._browser_backend.close()
            self._browser_backend = None
        if self._browser_fetcher_pool is None and self._browser_fetcher is not None:
            self._browser_fetcher.close()
            self._browser_fetcher = None

    # --------------------------------------------------------------- scrape

    def _resolve_proxy(self, proxy_config: dict[str, Any] | None) -> str | None:
        """Resolve the effective proxy URL for a request.

        Priority:
        1. If request proxy is enabled and override is allowed → request proxy.
        2. If global proxy is enabled → global proxy.
        3. Otherwise → ``None`` (no proxy).

        Raises:
            SecurityError: Request proxy is enabled but override is not allowed.
            SecurityError: Request proxy URL is invalid.
        """
        request_enabled = proxy_config and proxy_config.get("enabled", False)
        request_url = proxy_config.get("url") if proxy_config else None

        # If no request proxy and global proxy is enabled, use the global one.
        if not request_enabled:
            return self._proxy_url

        # Request proxy is enabled — check override permission.
        if not self.settings.proxy_allow_request_override:
            raise SecurityError("Per-request proxy override is not allowed by server configuration")

        if not request_url:
            raise SecurityError("Proxy is enabled in the request but no proxy URL was provided")

        # Validate the request proxy URL.
        block_private = self.settings.proxy_block_private_proxy_hosts
        valid, reason = validate_proxy_url(request_url, block_private_hosts=block_private)
        if not valid:
            raise SecurityError(f"Invalid request proxy URL: {reason}")

        return request_url

    async def scrape(
        self,
        url: str,
        mode: str = "auto",
        cache_ttl_seconds: int | None = None,
        force_refresh: bool = False,
        wait_until: str = "networkidle",
        wait_selector: str | None = None,
        timeout_seconds: int | None = None,
        scroll_config: dict[str, Any] | None = None,
        debug_config: dict[str, Any] | None = None,
        proxy_config: dict[str, Any] | None = None,
        cookie_config: dict[str, Any] | None = None,
        header_config: dict[str, Any] | None = None,
        impersonate: str | None = None,
        block_config: dict[str, Any] | None = None,
        capture_config: dict[str, Any] | None = None,
        browser_backend: str | None = None,
    ) -> dict[str, Any]:
        """Scrape a single URL and return the result dictionary.

        Args:
            url: Target URL.
            mode: ``http``, ``browser``, or ``auto``.
            cache_ttl_seconds: Per-request cache TTL override.
            force_refresh: Skip cache and fetch fresh content.
            wait_until: Browser wait strategy.
            wait_selector: CSS selector to wait for (browser mode).
            timeout_seconds: Request timeout override.
            scroll_config: Scrolling configuration.
            debug_config: Debug output controls (``screenshot``, ``html_dump``).
            proxy_config: Per-request proxy configuration.
            cookie_config: Per-request cookies in Cookie-header or Netscape format.
                Folded into the cache key so different cookies never share
                a cached response.
            header_config: Per-request custom headers (allowlisted names only).
                Folded into the cache key so different headers never share
                a cached response.
            impersonate: Impersonation profile for HTTP mode (e.g. ``"chrome"``).
                Falls back to plain httpx when unset or curl_cffi unavailable.
            block_config: Browser hardening options (``block_ads``,
                ``block_domains``, ``block_resources`` — ticket #183).
            capture_config: Background network capture options
                (``capture_requests``, ``url_contains``, ``max_entries``, …).
                Both are folded into the cache key so requests with different
                options never share an entry.
            browser_backend: Explicit browser backend selection for browser
                fetches (``botasaurus`` / ``camofox`` / ``scrapling`` —
                ticket #184).  When unset the configured fallback chain is
                used.  Raises :class:`ValidationError` when the named backend
                is not configured on this server.  Folded into the cache key
                so different backends never share an entry.

        Returns:
            Dict ready for JSON serialisation.  Browser results may carry
            ``warnings`` (capabilities the backend could not honour) and
            ``network_requests`` (the bounded capture list).
        """
        # ---- 0. Resolve proxy
        effective_proxy = self._resolve_proxy(proxy_config)
        parsed_cookies = parse_cookie_config(cookie_config)
        request_cookies = cookies_for_url(parsed_cookies, url)
        extra_headers = parse_header_config(header_config)
        metrics = get_metrics()
        policy = parse_request_policy(block_config, self._ad_blocklist())
        capture = parse_capture_options(capture_config)

        # ---- 1. Validate URL
        block_private = self.settings.security_block_private_ips
        block_local = self.settings.security_block_localhost
        allowed_domains = self.settings.all_domain_names() or None

        valid, reason = validate_url(url, block_private, block_local, allowed_domains)
        if not valid:
            raise SecurityError(reason)

        # ---- 2. Domain
        domain = compute_domain(url) or ""
        domain_ttl = self.settings.get_domain_ttl(domain)

        # ---- 3. Cache check
        # The cache key folds in cookies/custom headers/impersonate so that requests with
        # different credentials never share a cache entry, while identical requests can still hit
        # the cache instead of re-fetching. The cache key also scopes to the impersonation profile
        # so requests with different impersonation profiles get their own slots.
        cache_key = make_cache_key(
            url,
            request_cookies,
            extra_headers,
            impersonate=impersonate,
            fetch_options=self._fetch_options_fingerprint(policy, capture, browser_backend),
        )
        cached: Any = None

        if not force_refresh:
            cached = self.cache.get(cache_key)
            if cached is not None:
                expired = cached.is_expired
                # If stale-if-error is enabled and entry is not expired, return it.
                if not expired or self.settings.cache_stale_if_error:
                    # If it is expired but stale_if_error is on, we still try to
                    # fetch fresh; but if that fails we return the stale version.
                    if not expired:
                        logger.info("Cache HIT for %s", url)
                        response = self._entry_to_response(cached, from_cache=True, stale=False)
                        if capture.is_active:
                            # A cached entry carries no capture data — say so
                            # instead of silently returning an empty capture.
                            response.setdefault("warnings", []).append(
                                "network capture requested but the response was served from "
                                "cache; no captured requests are included."
                            )
                        return response

        # ---- 4. Fetch
        result: FetchResult | None = None
        error: ScraperError | None = None
        used_mode = mode
        start = time.monotonic()

        if effective_proxy:
            metrics.inc("proxy_requests_total")

        try:
            # Determine effective impersonate profile: request-level > settings default
            effective_impersonate = (
                impersonate if impersonate else self.settings.scraper_http_impersonate
            )

            if mode == "http":
                result = await self._fetch_http(
                    url,
                    timeout_seconds,
                    domain,
                    proxy_url=effective_proxy,
                    cookies=request_cookies,
                    extra_headers=extra_headers,
                    impersonate=effective_impersonate,
                )
            elif mode == "browser":
                result = await self._fetch_browser(
                    url,
                    timeout_seconds,
                    wait_until,
                    wait_selector,
                    scroll_config or {},
                    debug_config or {},
                    proxy_url=effective_proxy,
                    cookies=request_cookies,
                    extra_headers=extra_headers,
                    block_config=block_config,
                    capture_config=capture_config,
                    browser_backend=browser_backend,
                )
            else:  # auto
                # Try HTTP first (plain or impersonated based on effective_impersonate)
                try:
                    result = await self._fetch_http(
                        url,
                        timeout_seconds,
                        domain,
                        proxy_url=effective_proxy,
                        cookies=request_cookies,
                        extra_headers=extra_headers,
                        impersonate=effective_impersonate,
                    )
                    if self._looks_blocked(result):
                        # HTTP blocked — decide whether to try impersonated fetch first
                        if (
                            effective_impersonate
                            and self.settings.scraper_auto_impersonate_escalation
                        ):
                            logger.info(
                                "HTTP result looks blocked for %s — trying impersonated fetch",
                                url,
                            )
                            try:
                                result = await self._fetch_http(
                                    url,
                                    timeout_seconds,
                                    domain,
                                    proxy_url=effective_proxy,
                                    cookies=request_cookies,
                                    extra_headers=extra_headers,
                                    impersonate=effective_impersonate,
                                )
                                if self._looks_blocked(result):
                                    logger.info(
                                        "Impersonated fetch also blocked for %s — "
                                        "falling back to browser",
                                        url,
                                    )
                                    result = await self._fetch_browser(
                                        url,
                                        timeout_seconds,
                                        wait_until,
                                        wait_selector,
                                        scroll_config or {},
                                        debug_config or {},
                                        proxy_url=effective_proxy,
                                        cookies=request_cookies,
                                        extra_headers=extra_headers,
                                        block_config=block_config,
                                        capture_config=capture_config,
                                        browser_backend=browser_backend,
                                    )
                            except (HttpError, TimeoutError, ImportError) as inner_exc:
                                logger.info(
                                    "Impersonated fetch failed for %s — "
                                    "falling back to browser: %s",
                                    url,
                                    inner_exc,
                                )
                                result = await self._fetch_browser(
                                    url,
                                    timeout_seconds,
                                    wait_until,
                                    wait_selector,
                                    scroll_config or {},
                                    debug_config or {},
                                    proxy_url=effective_proxy,
                                    cookies=request_cookies,
                                    extra_headers=extra_headers,
                                    block_config=block_config,
                                    capture_config=capture_config,
                                    browser_backend=browser_backend,
                                )
                        else:
                            logger.info(
                                "HTTP result looks blocked for %s — falling back to browser", url
                            )
                            result = await self._fetch_browser(
                                url,
                                timeout_seconds,
                                wait_until,
                                wait_selector,
                                scroll_config or {},
                                debug_config or {},
                                proxy_url=effective_proxy,
                                cookies=request_cookies,
                                extra_headers=extra_headers,
                                block_config=block_config,
                                capture_config=capture_config,
                                browser_backend=browser_backend,
                            )
                        used_mode = "browser"
                    else:
                        used_mode = "http"
                except (HttpError, TimeoutError, ScraperError) as exc:
                    logger.info("HTTP fetch failed for %s — trying browser: %s", url, exc)
                    try:
                        result = await self._fetch_browser(
                            url,
                            timeout_seconds,
                            wait_until,
                            wait_selector,
                            scroll_config or {},
                            debug_config or {},
                            proxy_url=effective_proxy,
                            cookies=request_cookies,
                            extra_headers=extra_headers,
                            block_config=block_config,
                            capture_config=capture_config,
                            browser_backend=browser_backend,
                        )
                        used_mode = "browser"
                    except (BrowserError, ImportError) as browser_exc:
                        # Both failed — propagate the original HTTP error.
                        raise exc from browser_exc
        except SecurityError as exc:
            error = exc
            metrics.inc("proxy_errors_total")
        except ScraperError as exc:
            error = exc
        except Exception as exc:
            error = InternalError(f"Unexpected error scraping {url}: {exc}")

        elapsed = int((time.monotonic() - start) * 1000)

        # ---- 5. Stale fallback
        if error is not None:
            if self.settings.cache_stale_if_error and cached is not None:
                logger.warning("Fetch failed, returning stale cache for %s", url)
                return self._entry_to_response(cached, from_cache=True, stale=True)
            raise error

        # ---- 6. Validate fetched content
        if result is None:
            raise InternalError(f"No result obtained for {url}")

        if self._looks_blocked(result) and used_mode != "browser":
            logger.warning(
                "Fetched result for %s looks blocked (status=%d, length=%d)",
                url,
                result.status_code,
                len(result.html),
            )

        # ---- 7. Cache the result
        ttl = cache_ttl_seconds or domain_ttl or self.settings.cache_default_ttl_seconds
        max_size = self.settings.cache_max_html_size_mb * 1024 * 1024

        html = result.html
        if len(html) > max_size:
            logger.warning("Truncating HTML for %s (%d bytes > %d limit)", url, len(html), max_size)
            html = html[:max_size]

        expires_at = None
        if ttl > 0:
            expires_at = datetime.now(UTC) + timedelta(seconds=ttl)
        # Record *which* backend fetched the page (bounded, operator-configured
        # set of backend names) so the cache entry is observable.  HTTP fetches
        # have no browser backend (``None``); browser results carry the backend
        # that actually produced the HTML (e.g. ``botasaurus`` / ``camofox``).
        fetch_backend = result.backend_name
        error_metadata = (
            json.dumps({"fetch_backend": fetch_backend}) if fetch_backend is not None else None
        )
        entry = CacheEntry(
            cache_key=cache_key,
            url=url,
            final_url=result.final_url,
            status_code=result.status_code,
            html=html,
            fetched_at=datetime.now(UTC),
            expires_at=expires_at,
            mode=used_mode,
            content_length=len(html),
            headers=json.dumps(result.headers) if result.headers else None,
            error_metadata=error_metadata,
        )
        self.cache.set(entry)

        # ---- 8. Debug output
        self._maybe_write_debug(debug_config or {}, url, html, result)

        # ---- 9. Build response
        response = self._entry_to_response(entry, from_cache=False, stale=False)
        response["metadata"]["elapsed_ms"] = elapsed
        # Surface backend capability warnings and the bounded network capture
        # (ticket #183).  Cache entries do not carry capture data — only the
        # fresh fetch that produced this response does.
        if getattr(result, "warnings", None):
            response["warnings"] = list(result.warnings)
        if getattr(result, "network_requests", None) is not None:
            response["network_requests"] = result.network_requests
        return response

    # --------------------------------------------------------------- helpers

    async def _fetch_http(
        self,
        url: str,
        timeout: int | None,
        domain: str,
        proxy_url: str | None = None,
        cookies: list[dict] | None = None,
        extra_headers: dict[str, str] | None = None,
        impersonate: str | None = None,
    ) -> FetchResult:
        """Fetch via HTTP (plain httpx or impersonated curl_cffi).

        If impersonate is set and available, use the impersonating fetcher;
        otherwise use plain httpx.  When curl_cffi is not available but
        impersonate is set, raise ImportError.
        """
        if impersonate and self.impersonating_fetcher:
            return await self.impersonating_fetcher.fetch(
                url=url,
                timeout_seconds=timeout,
                domain_limiter=self.rate_limiter,
                domain=domain or None,
                proxy_url=proxy_url,
                cookies=cookies,
                extra_headers=extra_headers,
                impersonate=impersonate,
            )
        # Fall back to plain httpx
        return await self.http_fetcher.fetch(
            url=url,
            timeout_seconds=timeout,
            domain_limiter=self.rate_limiter,
            domain=domain or None,
            proxy_url=proxy_url,
            cookies=cookies,
            extra_headers=extra_headers,
        )

    async def _fetch_browser(
        self,
        url: str,
        timeout: int | None,
        wait_until: str,
        wait_selector: str | None,
        scroll_config: dict[str, Any],
        debug_config: dict[str, Any],
        proxy_url: str | None = None,
        cookies: list[dict] | None = None,
        extra_headers: dict[str, str] | None = None,
        block_config: dict[str, Any] | None = None,
        capture_config: dict[str, Any] | None = None,
        browser_backend: str | None = None,
    ) -> FetchResult:
        screenshot_path: str | None = None
        if debug_config.get("screenshot", False):
            ss_dir = self.debug_dir / "screenshots"
            ss_dir.mkdir(parents=True, exist_ok=True)
            screenshot_path = str(ss_dir / f"{int(time.time())}.png")

        policy = parse_request_policy(block_config, self._ad_blocklist())
        capture = parse_capture_options(capture_config)
        block_patterns = policy.blocked_url_patterns() if policy.is_active else None
        block_resources = list(policy.block_resources) if policy.block_resources else None
        capture_options = capture_config if capture.is_active else None
        if policy.is_active:
            get_metrics().inc("browser_block_requests_total", backend=self._browser_backend_name())
        if capture.is_active:
            get_metrics().inc("browser_network_capture_total", backend=self._browser_backend_name())

        backend = self._resolve_browser_backend(browser_backend)
        return await backend.fetch(
            url=url,
            timeout_seconds=timeout,
            wait_until=wait_until,
            wait_selector=wait_selector,
            scroll_config=scroll_config,
            screenshot_path=screenshot_path,
            proxy_url=proxy_url,
            cookies=cookies,
            extra_headers=extra_headers,
            block_patterns=block_patterns,
            block_resources=block_resources,
            capture_options=capture_options,
        )

    # ------------------------------------------------- blocking / capture

    def _ad_blocklist(self) -> DomainBlocklist:
        """The configured ad/tracker blocklist (bundled by default).

        Cached on the instance: the list is only re-read when the service is
        rebuilt, keeping per-request cost at a set lookup.
        """
        blocklist = getattr(self, "_ad_blocklist_cache", None)
        if blocklist is None:
            blocklist = DomainBlocklist.from_settings(self.settings.browser_ad_blocklist_path)
            self._ad_blocklist_cache = blocklist
        return blocklist

    @staticmethod
    def _fetch_options_fingerprint(
        policy, capture, browser_backend: str | None = None
    ) -> dict[str, Any] | None:
        """Fold the blocking/capture/backend options into the cache-key material.

        Requests with different blocking, capture, or explicit backend
        behaviour must never share a cache entry (blocked vs unblocked and
        per-backend rendered HTML differ; capture is a per-fetch
        observation).  Returns ``None`` when nothing is active so plain
        requests hash exactly as before.
        """
        if not policy.is_active and not capture.is_active and browser_backend is None:
            return None
        return {
            "block_ads": policy.block_ads,
            "block_domains": sorted(policy.block_domains),
            "block_resources": sorted(policy.block_resources),
            "capture": capture.is_active,
            "capture_url_contains": sorted(capture.url_contains),
            "capture_resource_types": sorted(capture.resource_types),
            "capture_max_entries": capture.max_entries,
            "capture_max_body_bytes": capture.max_body_bytes,
            "browser_backend": browser_backend,
        }

    def _browser_backend_name(self) -> str:
        try:
            return self.browser_backend.name
        except Exception:  # noqa: BLE001 - metric labels must never break a scrape
            return "browser"

    def _resolve_browser_backend(self, name: str | None) -> BrowserBackend:
        """Resolve the backend for a browser fetch.

        ``None`` → the configured chain (primary + ordered fallbacks).  A
        name → the configured backend with that name (explicit per-request
        selection, ticket #184); an unknown or unconfigured backend is a
        client error (:class:`ValidationError`), never a silent downgrade.
        """
        backend = self.browser_backend
        if name is None:
            return backend
        candidates = list(getattr(backend, "backends", None) or [backend])
        for candidate in candidates:
            if candidate.name == name:
                return candidate
        raise ValidationError(
            f"Browser backend '{name}' is not configured on this server "
            "(available: " + ", ".join(candidate.name for candidate in candidates) + ")"
        )

    def _looks_blocked(self, result: FetchResult) -> bool:
        """Return ``True`` if the result looks like a block page or empty response."""
        if result.status_code in BLOCKED_STATUS_CODES:
            return True
        if len(result.html.strip()) < MIN_VALID_HTML_LENGTH:
            return True
        # Check for common block-page markers.
        if any(pattern.search(result.html) for pattern in BLOCKED_BODY_PATTERNS):
            return True
        return False

    def _maybe_write_debug(
        self,
        debug_config: dict[str, Any],
        url: str,
        html: str,
        result: FetchResult,
    ) -> None:
        if debug_config.get("html_dump", False):
            dump_dir = self.debug_dir / "html"
            dump_dir.mkdir(parents=True, exist_ok=True)
            safe_name = url.replace("://", "_").replace("/", "_").replace("?", "_")[:100]
            dump_path = dump_dir / f"{safe_name}.html"
            dump_path.write_text(html, encoding="utf-8")
            logger.info("HTML dump written to %s", dump_path)

    @staticmethod
    def _entry_to_response(entry: CacheEntry, from_cache: bool, stale: bool) -> dict[str, Any]:
        # Surface the backend that fetched the page (``None`` for HTTP) so the
        # backend selection is observable in every response, cache hit or miss.
        fetch_backend: str | None = None
        if entry.error_metadata:
            try:
                fetch_backend = json.loads(entry.error_metadata).get("fetch_backend")
            except (ValueError, TypeError):
                fetch_backend = None
        return {
            "url": entry.url,
            "final_url": entry.final_url,
            "status_code": entry.status_code,
            "from_cache": from_cache,
            "stale": stale,
            "fetched_at": entry.fetched_at.isoformat(),
            "expires_at": entry.expires_at.isoformat() if entry.expires_at else None,
            "html": entry.html,
            "metadata": {
                "mode": entry.mode,
                "elapsed_ms": 0,  # caller fills in
                "content_length": entry.content_length,
                "cache_key": entry.cache_key,
                "fetch_backend": fetch_backend,
            },
        }
