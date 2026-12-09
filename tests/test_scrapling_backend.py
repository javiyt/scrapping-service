"""Tests for the Scrapling browser backend and its integration points.

Covers: the ``BrowserBackend`` contract (option mapping, warnings for
unhonourable options, error translation), the explicit per-request backend
selection (``browser_backend`` on scrape requests), fallback-chain
construction (``browser_fallback_backends``), and cache-key separation by
backend.  All offline via a scripted fake MCP client.
"""

import pytest
from pydantic import ValidationError as PydanticValidationError

from app.core.config import Settings
from app.core.errors import (
    BrowserError,
    ScraplingTimeoutError,
    SecurityError,
    ValidationError,
)
from app.scraper.browser_backends import (
    SCRAPLING_NAME,
    ScraplingBrowserBackend,
    build_scrapling_backend,
)
from app.scrapling.config import ScraplingConfig
from app.scrapling.types import ScraplingFetchResult, ScraplingHealthStatus

BASE_URL = "http://scrapling:8000"


def _config(**overrides) -> ScraplingConfig:
    values = dict(enabled=True, base_url=BASE_URL, page_timeout_ms=30000, timeout_seconds=10.0)
    values.update(overrides)
    return ScraplingConfig(**values)


class FakeScraplingClient:
    """Scripted fake of :class:`app.scrapling.client.ScraplingClient`."""

    def __init__(self, *, result=None, error: Exception | None = None, available: bool = True):
        self._result = result or ScraplingFetchResult(
            status=200, html="<html>" + "x" * 600 + "</html>", url="https://example.com/final"
        )
        self._error = error
        self._available = available
        self.calls: list[dict] = []
        self.probed = False

    async def fetch_once(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if self._error is not None:
            raise self._error
        return self._result

    async def probe_health(self):
        self.probed = True
        return ScraplingHealthStatus(available=self._available)

    async def close(self) -> None:
        pass


# --------------------------------------------------------------------------- contract


async def test_fetch_returns_fetchresult_with_backend_metadata():
    client = FakeScraplingClient()
    backend = ScraplingBrowserBackend(_config(), client)
    result = await backend.fetch("https://example.com")
    assert result.backend_name == "scrapling"
    assert result.backend_metadata == {"via": "scrapling"}
    assert result.status_code == 200
    assert result.final_url == "https://example.com/final"
    assert not result.warnings


async def test_fetch_forces_full_document_extraction():
    client = FakeScraplingClient()
    backend = ScraplingBrowserBackend(_config(), client)
    await backend.fetch("https://example.com", timeout_seconds=30)
    call = client.calls[0]
    assert call["timeout_ms"] == 30000
    assert call["network_idle"] is True  # wait_until=networkidle default


async def test_fetch_maps_wait_selector_and_proxy():
    client = FakeScraplingClient()
    backend = ScraplingBrowserBackend(_config(), client)
    await backend.fetch(
        "https://example.com",
        wait_selector=".loaded",
        proxy_url="http://proxy:8080",
        wait_until="load",
    )
    call = client.calls[0]
    assert call["wait_selector"] == ".loaded"
    assert call["proxy_url"] == "http://proxy:8080"
    assert call["network_idle"] is False


async def test_fetch_uses_configured_page_timeout_by_default():
    client = FakeScraplingClient()
    backend = ScraplingBrowserBackend(_config(), client)
    await backend.fetch("https://example.com")
    assert client.calls[0]["timeout_ms"] == 30000


async def test_fetch_maps_cookies_with_host_scoping():
    client = FakeScraplingClient()
    backend = ScraplingBrowserBackend(_config(), client)
    await backend.fetch(
        "https://example.com/page",
        cookies=[{"name": "session", "value": "abc"}],
    )
    cookies = client.calls[0]["cookies"]
    assert cookies == [{"name": "session", "value": "abc", "domain": "example.com", "path": "/"}]


async def test_block_resources_warns_and_disables_resources():
    client = FakeScraplingClient()
    backend = ScraplingBrowserBackend(_config(), client)
    result = await backend.fetch("https://example.com", block_resources=["image"])
    assert client.calls[0]["disable_resources"] is True
    assert result.warnings and "disable_resources" in result.warnings[0]


async def test_block_patterns_warns_without_failing():
    client = FakeScraplingClient()
    backend = ScraplingBrowserBackend(_config(), client)
    result = await backend.fetch("https://example.com", block_patterns=["ads.example.com"])
    assert any("ad/domain" in w for w in (result.warnings or []))


async def test_capture_options_warns():
    client = FakeScraplingClient()
    backend = ScraplingBrowserBackend(_config(), client)
    result = await backend.fetch(
        "https://example.com",
        capture_options={"capture_requests": True, "max_entries": 10},
    )
    assert result.warnings and "capture" in result.warnings[0]


async def test_scrapling_error_becomes_browser_error():
    client = FakeScraplingClient(error=ScraplingTimeoutError("slow"))
    backend = ScraplingBrowserBackend(_config(), client)
    with pytest.raises(BrowserError):
        await backend.fetch("https://example.com")


async def test_health_probes_and_reports():
    backend = ScraplingBrowserBackend(_config(), FakeScraplingClient(available=True))
    assert await backend.health() is True
    backend = ScraplingBrowserBackend(_config(), FakeScraplingClient(available=False))
    assert await backend.health() is False


def test_build_backend_disabled_returns_none():
    settings = Settings(scrapling_enabled=False)
    assert build_scrapling_backend(settings) is None


def test_build_backend_enabled_without_client():
    settings = Settings(scrapling_enabled=True, scrapling_base_url=BASE_URL)
    backend = build_scrapling_backend(settings)
    assert backend is not None
    assert backend.name == SCRAPLING_NAME


def test_build_backend_reuses_shared_client():
    settings = Settings(scrapling_enabled=True, scrapling_base_url=BASE_URL)
    client = FakeScraplingClient()
    backend = build_scrapling_backend(settings, client)
    assert backend._client is client


def test_backend_requires_enabled_config_without_client():
    with pytest.raises(ValueError):
        ScraplingBrowserBackend(_config(enabled=False, base_url=None))


# --------------------------------------------------------------------------- schemas


def test_scrape_request_rejects_unknown_browser_backend():
    from app.schemas.scrape import ScrapeRequest

    with pytest.raises(PydanticValidationError):
        ScrapeRequest(url="https://example.com", browser_backend="phantomjs")


def test_scrape_request_accepts_known_backends():
    from app.schemas.scrape import ScrapeRequest

    for name in ("botasaurus", "camofox", "scrapling"):
        req = ScrapeRequest(url="https://example.com", browser_backend=name)
        assert req.browser_backend == name


# --------------------------------------------------------------------------- orchestrator


async def test_primary_timeout_falls_back_to_scrapling():
    from app.core.errors import TimeoutError as AppTimeoutError
    from app.metrics.prometheus import get_metrics
    from app.scraper.browser_backends import BrowserBackendOrchestrator
    from tests.test_browser_orchestrator import _FakeBackend

    get_metrics().reset()
    primary = _FakeBackend("botasaurus", error=AppTimeoutError("timed out"))
    scrapling = ScraplingBrowserBackend(_config(), FakeScraplingClient())
    orch = BrowserBackendOrchestrator([primary, scrapling])
    result = await orch.fetch("https://example.com")
    assert result.backend_name == "scrapling"
    get_metrics().reset()


async def test_scrapling_error_is_fallback_appropriate():
    from app.core.errors import ScraplingUnavailableError
    from app.scraper.browser_backends.orchestrator import is_fallback_appropriate

    assert is_fallback_appropriate(ScraplingUnavailableError("down")) is True


# --------------------------------------------------------------------------- service selection


class _StubCache:
    """Minimal cache stub (never used: fetch paths tested bypass it)."""


def _service(settings_overrides: dict, scrapling_client=None):
    from app.scraper.service import ScraperService

    settings = Settings(**settings_overrides)
    return ScraperService(settings=settings, cache=_StubCache(), scrapling_client=scrapling_client)


async def test_explicit_backend_selects_scrapling_directly():
    service = _service(
        {
            "browser_primary_backend": "botasaurus",
            "browser_fallback_backends": ["scrapling"],
            "scrapling_enabled": True,
            "scrapling_base_url": BASE_URL,
        },
        scrapling_client=FakeScraplingClient(),
    )
    # Explicit selection resolves the configured scrapling backend…
    backend = service._resolve_browser_backend("scrapling")
    assert backend.name == "scrapling"
    # …or raises a validation error for an unconfigured backend.
    with pytest.raises(ValidationError):
        service._resolve_browser_backend("camofox")


async def test_explicit_backend_error_is_validation_not_security():
    service = _service(
        {"browser_primary_backend": "botasaurus", "browser_fallback_backends": []},
        scrapling_client=None,
    )
    with pytest.raises(ValidationError) as exc_info:
        service._resolve_browser_backend("scrapling")
    assert not isinstance(exc_info.value, SecurityError)


async def test_fallback_chain_includes_scrapling_when_configured_and_enabled():
    service = _service(
        {
            "browser_primary_backend": "botasaurus",
            "browser_fallback_backends": ["scrapling"],
            "scrapling_enabled": True,
            "scrapling_base_url": BASE_URL,
        },
        scrapling_client=FakeScraplingClient(),
    )
    names = [b.name for b in service.browser_backend.backends]
    assert names == ["botasaurus", "scrapling"]


async def test_unconfigured_scrapling_fallback_is_skipped():
    service = _service(
        {
            "browser_primary_backend": "botasaurus",
            "browser_fallback_backends": ["scrapling"],
        },
        scrapling_client=None,
    )
    # No client + disabled → scrapling silently skipped, botasaurus primary.
    assert service.browser_backend.name == "botasaurus"
    assert not hasattr(service.browser_backend, "backends")


# --------------------------------------------------------------------------- cache key


def test_cache_key_differs_per_backend():
    from app.scraper.service import ScraperService

    fp_plain = ScraperService._fetch_options_fingerprint(_Policy(), _Capture(), None)
    assert fp_plain is None
    fp_a = ScraperService._fetch_options_fingerprint(_Policy(), _Capture(), "botasaurus")
    fp_b = ScraperService._fetch_options_fingerprint(_Policy(), _Capture(), "scrapling")
    assert fp_a != fp_b
    assert fp_b["browser_backend"] == "scrapling"


class _Policy:
    is_active = False
    block_ads = False
    block_domains: list = []
    block_resources: list = []


class _Capture:
    is_active = False
    url_contains: list = []
    resource_types: list = []
    max_entries = 0
    max_body_bytes = 0
