"""Browser-based fetcher using Botasaurus Driver.

Requires ``botasaurus`` (or ``botasaurus-driver``) and a compatible Chrome /
Chromium binary to be installed.

In test environments without a browser, this class can be fully mocked at the
application layer.
"""

import logging
import threading
import time
from typing import Any

from app.scraper.cookies import browser_cookie_dicts
from app.scraper.http_fetcher import FetchResult

logger = logging.getLogger("scraper-api.fetcher.browser")

# Challenge / block page detection markers — if any appear in the title or
# body after load, we wait longer for a possible JS challenge to resolve.
_BLOCK_SIGNALS = [
    "access denied",
    "just a moment",
    "checking your browser",
    "attention required",
    "cf-challenge",
    "customdeny",
]


class BrowserFetcher:
    """Fetcher that drives a real (headless) Chrome via Botasaurus Driver.

    The driver is created **lazily** on the first fetch and kept alive
    for subsequent requests.
    """

    def __init__(
        self,
        headless: bool = True,
        arguments: list[str] | None = None,
        timeout_seconds: int = 45,
        user_agent: str = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/125.0.0.0 Safari/537.36"
        ),
        window_size: tuple[int, int] = (1366, 768),
        proxy_url: str | None = None,
        idle_timeout_seconds: int = 300,
        max_uses: int | None = None,
    ) -> None:
        self._headless = headless
        self._arguments = arguments or []
        self._timeout = timeout_seconds
        self._user_agent = user_agent
        self._window_size = window_size
        self._proxy_url = proxy_url
        self._idle_timeout_seconds = idle_timeout_seconds
        self._max_uses = max_uses
        self._use_count = 0
        self._driver: Any = None
        self._idle_timer: threading.Timer | None = None
        self._lock = threading.RLock()
        self._botasaurus_available = False

        # Probe for botasaurus-driver at init time.
        try:
            from botasaurus_driver import Driver  # noqa: F401

            self._botasaurus_available = True
        except ImportError:
            logger.warning(
                "botasaurus-driver is not installed — browser fetcher will raise "
                "ImportError on fetch.  Install with: pip install botasaurus"
            )

    # --------------------------------------------------------------- driver

    @property
    def driver(self) -> Any:
        """Lazy-initialised Botasaurus Driver."""
        if self._driver is None:
            from botasaurus_driver import Driver

            self._cancel_idle_timer_locked()
            kwargs: dict = {
                "headless": self._headless,
                "arguments": self._arguments,
                "user_agent": self._user_agent,
                "window_size": self._window_size,
                "block_images": True,
                "wait_for_complete_page_load": True,
            }
            if self._proxy_url:
                # Note: Botasaurus Driver proxy support may vary by version.
                # The 'proxy' parameter expects a string like
                # "http://user:pass@host:port" or a dict mapping scheme to URL.
                kwargs["proxy"] = self._proxy_url

            self._driver = Driver(**kwargs)
            self._use_count = 0
        return self._driver

    # ------------------------------------------------------------------ fetch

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
        """Fetch a URL with browser rendering.

        Args:
            url: Target URL.
            timeout_seconds: Page-load timeout (defaults to instance default).
            wait_until: When to consider the page loaded.
            wait_selector: Optional CSS selector to wait for.
            scroll_config: Scrolling behaviour (``enabled``, ``max_scrolls``, …).
            screenshot_path: If set, save a screenshot to this path.
            proxy_url: Proxy URL override.  Only supported when set at
                construction time — per-request proxy overrides are **not**
                supported for the browser fetcher and will be silently ignored.
            cookies: Optional browser cookie dictionaries for this request.
            extra_headers: Allowlisted custom headers applied via CDP for
                this request only.
            block_patterns: CDP URL patterns (``Network.setBlockedURLs``)
                blocked for this fetch only (ticket #183).
            block_resources: Resource types to block; honouring is partial
                (images are blocked driver-wide) — the rest is reported in
                ``result.warnings``.
            capture_options: When ``capture_requests`` is set, bounds for the
                background XHR/fetch capture installed via an in-page spy.

        Returns:
            A :class:`FetchResult` with the full rendered HTML.

        Raises:
            ImportError: Botasaurus is not installed.
        """
        if not self._botasaurus_available:
            raise ImportError(
                "Botasaurus driver is required for browser scraping. "
                "Install it with: pip install botasaurus"
            )

        timeout = timeout_seconds or self._timeout

        # Per-request proxy override is NOT supported for the browser fetcher.
        # Botasaurus Driver only accepts proxy at construction time.  Log a
        # warning if a different proxy is requested.
        if proxy_url and proxy_url != self._proxy_url:
            logger.warning(
                "Per-request proxy override is not supported for browser fetcher; "
                "using the globally configured proxy (or none)."
            )

        # Selenium calls are synchronous, so offload to a thread-pool.
        import asyncio

        result = await asyncio.get_event_loop().run_in_executor(
            None,
            self._sync_fetch,
            url,
            timeout,
            wait_until,
            wait_selector,
            scroll_config or {},
            screenshot_path,
            cookies or [],
            extra_headers or {},
            block_patterns,
            block_resources,
            capture_options,
        )
        return result

    # ------------------------------------------------------------ sync fetch

    def _sync_fetch(
        self,
        url: str,
        timeout: int,
        wait_until: str,
        wait_selector: str | None,
        scroll_config: dict[str, Any],
        screenshot_path: str | None,
        cookies: list[dict],
        extra_headers: dict[str, str] | None = None,
        block_patterns: list[str] | None = None,
        block_resources: list[str] | None = None,
        capture_options: dict[str, Any] | None = None,
    ) -> FetchResult:
        """Synchronous browser-fetch (runs in thread-pool)."""
        with self._lock:
            self._cancel_idle_timer_locked()
            try:
                return self._sync_fetch_locked(
                    url,
                    timeout,
                    wait_until,
                    wait_selector,
                    scroll_config,
                    screenshot_path,
                    cookies,
                    extra_headers,
                    block_patterns,
                    block_resources,
                    capture_options,
                )
            finally:
                if self._driver is not None:
                    self._use_count += 1
                    if self._max_uses is not None and self._use_count >= self._max_uses:
                        self._close_driver_locked("max browser uses reached")
                    else:
                        self._schedule_idle_close_locked()

    def _sync_fetch_locked(
        self,
        url: str,
        timeout: int,
        wait_until: str,
        wait_selector: str | None,
        scroll_config: dict[str, Any],
        screenshot_path: str | None,
        cookies: list[dict],
        extra_headers: dict[str, str] | None = None,
        block_patterns: list[str] | None = None,
        block_resources: list[str] | None = None,
        capture_options: dict[str, Any] | None = None,
    ) -> FetchResult:
        """Synchronous browser-fetch with exclusive driver access."""
        start = time.monotonic()
        driver = self.driver
        warnings: list[str] = []

        try:
            driver.delete_cookies()
            if cookies:
                driver.add_cookies(browser_cookie_dicts(cookies))
        except Exception:
            logger.warning("Failed to reset/apply cookies before browser fetch", exc_info=True)

        try:
            from botasaurus_driver import cdp

            if extra_headers:
                driver.run_cdp_command(cdp.network.enable())
                driver.run_cdp_command(
                    cdp.network.set_extra_http_headers(cdp.network.Headers(extra_headers))
                )
            else:
                driver.run_cdp_command(cdp.network.set_extra_http_headers(cdp.network.Headers({})))
        except Exception:
            logger.warning(
                "Failed to reset/apply custom headers before browser fetch", exc_info=True
            )

        # ---- Request blocking (ticket #183) and network capture spy.
        self._apply_blocking(driver, block_patterns, block_resources, warnings)
        script_identifier = self._install_capture_spy(driver, capture_options, warnings)

        # Navigate to the URL.
        driver.get(url)

        # ---- Wait strategy
        if wait_until in ("networkidle", "networkidle0"):
            for _ in range(int(timeout / 0.5)):
                ready: str = driver.run_js("return document.readyState")
                if ready == "complete":
                    break
                time.sleep(0.5)

        # Wait for a specific CSS selector if provided.
        if wait_selector:
            driver.wait_for_element(wait_selector, wait=timeout)

        # ---- Wait for JavaScript challenges to resolve
        # Some CDNs / WAFs (Akamai, Cloudflare, etc.) serve a challenge page
        # that self-resolves after a few seconds.  If we detect one, wait and
        # then refresh the page HTML.
        page_text_lower: str = driver.run_js("return document.title").lower()  # type: ignore[no-untyped-call]
        if not any(signal in page_text_lower for signal in _BLOCK_SIGNALS):
            page_text_lower = driver.page_html.lower()

        if any(signal in page_text_lower for signal in _BLOCK_SIGNALS):
            logger.info("Block/challenge page detected — waiting up to 10 s for resolution")
            for _ in range(20):  # 20 × 0.5 s = 10 s
                time.sleep(0.5)
                current: str = driver.page_html.lower()
                if not any(signal in current for signal in _BLOCK_SIGNALS):
                    logger.info("Challenge resolved after %.1f s", (time.monotonic() - start))
                    break
            else:
                logger.warning("Challenge did not resolve within 10 s — returning current HTML")

        # ---- Scrolling
        if scroll_config.get("enabled", False):
            self._sync_scroll(
                driver,
                max_scrolls=scroll_config.get("max_scrolls", 5),
                delay_ms=scroll_config.get("delay_ms", 1000),
                stop_when_no_growth=scroll_config.get("stop_when_no_growth", True),
            )

        # ---- Screenshot
        if screenshot_path:
            driver.save_screenshot(screenshot_path)

        html: str = driver.page_html
        current_url: str = driver.current_url
        elapsed = int((time.monotonic() - start) * 1000)

        network_requests = self._collect_capture(driver, capture_options, warnings)
        self._remove_capture_spy(driver, script_identifier)
        self._clear_blocked_urls(driver)

        return FetchResult(
            html=html,
            status_code=200,
            final_url=current_url,
            headers={},
            elapsed_ms=elapsed,
            warnings=warnings,
            network_requests=network_requests,
        )

    # ---------------------------------------------------- blocking / capture

    # Resource types the Botasaurus driver blocks at construction time
    # (``block_images=True`` is always on for this fetcher; stylesheets are
    # not blocked per-request — reported via warnings instead).
    _HONOURED_BLOCK_RESOURCES = ("image",)

    def _apply_blocking(
        self,
        driver: Any,
        block_patterns: list[str] | None,
        block_resources: list[str] | None,
        warnings: list[str],
    ) -> Any:
        """Apply URL blocking via ``Network.setBlockedURLs`` and report the
        resource types this backend cannot honour.

        Best effort: a failure to install blocking is reported as a warning,
        never a fetch failure.
        """
        for resource in block_resources or []:
            if resource not in self._HONOURED_BLOCK_RESOURCES:
                warnings.append(
                    f"botasaurus backend cannot honour block_resources='{resource}' "
                    "per request; the request was served without it."
                )
        if not block_patterns:
            return None
        try:
            from botasaurus_driver import cdp

            driver.run_cdp_command(cdp.network.set_blocked_ur_ls(urls=list(block_patterns)))
        except Exception:
            logger.warning("Failed to apply blocked-URL patterns", exc_info=True)
            warnings.append(
                "botasaurus backend failed to apply ad/domain blocking for this request."
            )
        return None

    def _install_capture_spy(
        self, driver: Any, capture_options: dict[str, Any] | None, warnings: list[str]
    ) -> Any:
        """Install the network capture spy on every new document.  Returns
        the script identifier (best effort) or ``None``."""
        if not (capture_options and capture_options.get("capture_requests")):
            return None
        try:
            from app.scraper.network_policy import NETWORK_SPY_JS

            response = driver.run_on_new_document(NETWORK_SPY_JS)
            if isinstance(response, dict):
                return response.get("scriptId") or response.get("scriptIdentifier")
            return None
        except Exception:
            logger.warning("Failed to install network capture spy", exc_info=True)
            warnings.append(
                "botasaurus backend failed to install the network capture spy; "
                "no requests were captured."
            )
            return None

    def _collect_capture(
        self, driver: Any, capture_options: dict[str, Any] | None, warnings: list[str]
    ) -> list[dict[str, Any]] | None:
        """Read and filter the spy's records into the bounded capture list."""
        if not (capture_options and capture_options.get("capture_requests")):
            return None
        from app.scraper.network_policy import (
            NetworkCaptureCollector,
            parse_capture_options,
        )

        collector = NetworkCaptureCollector(parse_capture_options(capture_options))
        try:
            raw = driver.run_js("return window.__scraperCapture || []")
        except Exception:
            logger.warning("Failed to read network capture", exc_info=True)
            warnings.append("botasaurus backend failed to read the network capture.")
            return []
        if not isinstance(raw, list):
            return []
        for item in raw:
            if not isinstance(item, dict):
                continue
            collector.record(
                url=str(item.get("url") or ""),
                method=str(item.get("method") or "GET"),
                status=item.get("status"),
                content_type=str(item.get("content_type") or ""),
                resource_type=str(item.get("resource_type") or "xhr"),
                body=item.get("body"),
            )
        return collector.to_list()

    def _remove_capture_spy(self, driver: Any, script_identifier: Any) -> None:
        """Remove the new-document spy so the shared driver stays clean."""
        if script_identifier is None:
            return
        try:
            from botasaurus_driver import cdp

            driver.run_cdp_command(
                cdp.page.remove_script_to_evaluate_on_new_document(
                    script_id=script_identifier  # type: ignore[arg-type]
                )
            )
        except Exception:
            logger.debug("Failed to remove network capture spy", exc_info=True)

    def _clear_blocked_urls(self, driver: Any) -> None:
        """Reset blocked URLs so the shared driver doesn't leak the policy."""
        try:
            from botasaurus_driver import cdp

            driver.run_cdp_command(cdp.network.set_blocked_ur_ls(urls=[]))
        except Exception:
            logger.debug("Failed to reset blocked URLs", exc_info=True)

    # --------------------------------------------------------------- scroll

    @staticmethod
    def _sync_scroll(
        driver: Any, max_scrolls: int, delay_ms: int, stop_when_no_growth: bool
    ) -> None:
        """Scroll to the bottom of the page in steps."""
        last_height: float = driver.run_js("return document.body.scrollHeight")
        for i in range(max_scrolls):
            driver.run_js("window.scrollTo(0, document.body.scrollHeight);")
            time.sleep(delay_ms / 1000.0)

            if stop_when_no_growth:
                new_height: float = driver.run_js("return document.body.scrollHeight")
                if new_height == last_height:
                    break
                last_height = new_height

    # -------------------------------------------------------------- cleanup

    def close(self) -> None:
        """Release browser resources.  Call on application shutdown."""
        with self._lock:
            self._close_driver_locked("explicit close")

    def _cancel_idle_timer_locked(self) -> None:
        """Cancel any pending idle browser shutdown."""
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _schedule_idle_close_locked(self) -> None:
        """Close the driver later if it remains unused."""
        if self._idle_timeout_seconds <= 0:
            return
        self._cancel_idle_timer_locked()
        timer = threading.Timer(
            self._idle_timeout_seconds,
            lambda: self._close_if_idle(timer),
        )
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _close_if_idle(self, timer: threading.Timer) -> None:
        """Timer callback used to release an idle browser process."""
        with self._lock:
            if self._idle_timer is not timer:
                return
            self._close_driver_locked("browser idle timeout reached")

    def _close_driver_locked(self, reason: str) -> None:
        """Release browser resources while ``self._lock`` is held."""
        self._cancel_idle_timer_locked()
        driver = self._driver
        self._driver = None
        self._use_count = 0

        if driver is not None:
            for method_name in ("quit", "stop", "close"):
                method = getattr(driver, method_name, None)
                if callable(method):
                    try:
                        method()
                        logger.info("Closed browser driver: %s", reason)
                        return
                    except Exception:
                        logger.warning(
                            "Browser driver %s() failed while closing", method_name, exc_info=True
                        )
