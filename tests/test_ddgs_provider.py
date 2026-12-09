"""Tests for the DDGS :class:`SearchProvider` implementation.

The DDGS client is injected as a fake (``FakeDdgs``) — no network, no real
search engines are ever contacted, as required by the ticket. The library
exception classes (``ddgs.exceptions``) are the real ones from the
installed optional dependency, so error mapping is exercised faithfully.
"""

import asyncio
import json
import threading
import time
from datetime import UTC, datetime

import pytest
from ddgs import exceptions as ddgs_exceptions

from app.core.errors import (
    InvalidProviderResponseError,
    SearchProviderTimeoutError,
    SearchProviderUnavailableError,
    UnsupportedSearchCapabilityError,
)
from app.search import SearchProvider, SearchQuery
from app.search.models import SafeSearch, Vertical
from app.search.providers.ddgs import DdgsConfig, DdgsProvider
from app.search.providers.ddgs.provider import _normalize_result
from app.search.router import FALLBACK_ELIGIBLE_ERRORS

PROXY = "http://user:super-secret@proxy.example:8030"


# ==================================================================== payloads
TEXT_RESULTS: list[dict] = [
    {"title": "First result", "href": "https://example.com/first", "body": "First snippet"},
    {"title": "Second result", "href": "https://example.com/second", "body": ""},
    {"title": "", "href": "https://example.com/third", "body": "no title"},  # dropped
    {"title": "No href", "body": "no url"},  # dropped
    "not-a-dict",  # dropped
]

NEWS_RESULTS: list[dict] = [
    {
        "date": "2026-01-02T03:04:05Z",
        "title": "News item",
        "body": "Breaking news",
        "url": "https://news.example/item",
        "image": "https://img.example/news.jpg",
        "source": "bing",
    },
    {
        "date": "garbage-date",
        "title": "Undated news",
        "body": "",
        "url": "https://news.example/other",
        "image": "",
        "source": "",
    },
]

IMAGES_RESULTS: list[dict] = [
    {
        "title": "Dolphin photo",
        "image": "https://photos.example/full.jpg",
        "thumbnail": "https://photos.example/thumb.jpg",
        "url": "https://photos.example/page",
        "height": "800",
        "width": "600",
        "source": "duckduckgo",
    }
]

VIDEOS_RESULTS: list[dict] = [
    {
        "title": "Dolphin video",
        "content": "",
        "description": "Watch dolphins",
        "duration": "12:34",
        "embed_html": "<iframe>",
        "embed_url": "https://video.example/embed/1",
        "image_token": "tok",
        "images": {},
        "provider": "bing",
        "published": "2026-02-03",
        "publisher": "VidCorp",
        "statistics": {},
        "uploader": "someone",
    }
]

RESULTS_BY_METHOD = {
    "text": TEXT_RESULTS,
    "news": NEWS_RESULTS,
    "images": IMAGES_RESULTS,
    "videos": VIDEOS_RESULTS,
}


class FakeDdgs:
    """A fake DDGS client injected into the provider.

    Records every call (method, query, kwargs) and the calling thread, so
    tests can assert on the translated DDGS parameters and on the sync call
    running off the event loop. Outcomes are configurable per method.
    """

    def __init__(self, effect: Exception | None = None, sleep: float = 0.0):
        self.calls: list[tuple[str, str, dict]] = []
        self.call_threads: list[int] = []
        self.concurrent = 0
        self.max_concurrent = 0
        self._lock = threading.Lock()
        self._effect = effect
        self._sleep = sleep
        for method in RESULTS_BY_METHOD:
            setattr(self, method, self._make_method(method))

    def _make_method(self, method: str):
        def _search(query: str, **kwargs) -> list[dict]:
            with self._lock:
                self.calls.append((method, query, kwargs))
                self.call_threads.append(threading.get_ident())
                self.concurrent += 1
                self.max_concurrent = max(self.max_concurrent, self.concurrent)
            try:
                if self._sleep:
                    time.sleep(self._sleep)
                if self._effect is not None:
                    raise self._effect
                return list(RESULTS_BY_METHOD[method])
            finally:
                with self._lock:
                    self.concurrent -= 1

        return _search

    @property
    def last_kwargs(self) -> dict:
        assert self.calls, "no ddgs call was made"
        return self.calls[-1][2]

    @property
    def last_method(self) -> str:
        assert self.calls, "no ddgs call was made"
        return self.calls[-1][0]


@pytest.fixture
def make_provider():
    """Build a DdgsProvider wired to a fresh FakeDdgs instance."""

    def _make(config: DdgsConfig | None = None, **fake_kwargs) -> tuple[DdgsProvider, FakeDdgs]:
        fake = FakeDdgs(**fake_kwargs)
        provider = DdgsProvider(config or DdgsConfig(enabled=True), client=fake)
        return provider, fake

    return _make


def _full_query(**overrides) -> SearchQuery:
    defaults = dict(
        query="dolphins",
        verticals=["web"],
        safe_search=SafeSearch.MODERATE,
    )
    defaults.update(overrides)
    return SearchQuery(**defaults)


# ==================================================================== contract
class TestContract:
    def test_name(self, make_provider):
        provider, _ = make_provider()
        assert provider.name == "ddgs"

    def test_satisfies_protocol(self, make_provider):
        provider, _ = make_provider()
        assert isinstance(provider, SearchProvider)

    async def test_close_is_safe(self, make_provider):
        provider, _ = make_provider()
        await provider.close()  # no-op, must not raise


# ================================================================ capabilities
class TestCapabilities:
    async def test_capabilities_report(self, make_provider):
        provider, fake = make_provider()
        caps = await provider.capabilities()
        assert caps.available is True
        assert caps.verticals == [
            Vertical.WEB,
            Vertical.NEWS,
            Vertical.IMAGES,
            Vertical.VIDEOS,
        ]
        assert [t.value for t in caps.time_ranges] == ["day", "week", "month", "year"]
        assert caps.supports_language is True
        assert caps.supports_safe_search is True
        assert caps.supports_paging is True
        assert caps.supports_source_selection is True
        assert caps.max_results == 25
        # Backends differ per vertical, so no cross-vertical list is claimed.
        assert caps.sources is None
        # Capabilities never perform a search.
        assert fake.calls == []

    async def test_max_results_reflects_config(self):
        provider = DdgsProvider(DdgsConfig(enabled=True, max_results=10), client=FakeDdgs())
        caps = await provider.capabilities()
        assert caps.max_results == 10


# =============================================================== normalization
class TestNormalization:
    async def test_web_search_normalization(self, make_provider):
        provider, fake = make_provider()
        response = await provider.search(_full_query())

        assert fake.last_method == "text"
        assert response.query == "dolphins"
        assert response.verticals == [Vertical.WEB]
        assert response.metadata.provider == "ddgs"
        assert response.metadata.providers_attempted == ["ddgs"]
        assert response.metadata.page == 1
        assert response.metadata.total_pages is None
        assert response.metadata.total_results is None
        assert response.metadata.elapsed_ms >= 0

        # Two normalizable results; the titleless, url-less and
        # non-dict entries are dropped.
        assert len(response.results) == 2
        assert any("dropped 3 malformed" in w for w in response.metadata.warnings)

        first = response.results[0]
        assert first.title == "First result"
        assert first.url == "https://example.com/first"
        assert first.snippet == "First snippet"
        assert first.rank == 1
        assert first.vertical == Vertical.WEB
        # DDGS text results carry no engine attribution.
        assert first.source is None
        assert first.provider == "ddgs"
        assert first.thumbnail_url is None
        assert first.published_at is None
        # DDGS has no relevance scores; none are invented.
        assert first.score is None

        second = response.results[1]
        assert second.rank == 2
        assert second.snippet is None  # empty body → None

    async def test_news_search_normalization(self, make_provider):
        provider, fake = make_provider()
        response = await provider.search(_full_query(verticals=["news"]))
        assert fake.last_method == "news"
        assert response.verticals == [Vertical.NEWS]

        first = response.results[0]
        assert first.title == "News item"
        assert first.url == "https://news.example/item"
        assert first.snippet == "Breaking news"
        assert first.source == "bing"
        assert first.thumbnail_url == "https://img.example/news.jpg"
        assert first.published_at == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

        second = response.results[1]
        assert second.published_at is None  # garbage date → unknown
        assert second.source is None  # empty source → None
        assert second.thumbnail_url is None

    async def test_images_search_normalization(self, make_provider):
        provider, fake = make_provider()
        response = await provider.search(_full_query(verticals=["images"]))
        assert fake.last_method == "images"
        result = response.results[0]
        assert result.vertical == Vertical.IMAGES
        assert result.url == "https://photos.example/page"
        assert result.thumbnail_url == "https://photos.example/full.jpg"
        assert result.source == "duckduckgo"
        assert result.snippet is None

    async def test_videos_search_normalization(self, make_provider):
        provider, fake = make_provider()
        response = await provider.search(_full_query(verticals=["videos"]))
        assert fake.last_method == "videos"
        result = response.results[0]
        assert result.vertical == Vertical.VIDEOS
        # Videos carry no direct page URL; the embed URL is used.
        assert result.url == "https://video.example/embed/1"
        assert result.snippet == "Watch dolphins"
        assert result.source == "bing"  # 'provider' field → source
        assert result.published_at == datetime(2026, 2, 3, tzinfo=UTC)
        assert result.thumbnail_url is None

    async def test_ddgs_specific_fields_do_not_leak(self, make_provider):
        provider, _ = make_provider()
        response = await provider.search(_full_query())
        dumped = json.dumps(response.model_dump(mode="json"))
        for token in ("embed_html", "image_token", "statistics", "safesearch", "backend"):
            assert token not in dumped
        for result in response.results:
            assert set(result.model_dump().keys()) == {
                "title",
                "url",
                "snippet",
                "rank",
                "vertical",
                "source",
                "provider",
                "thumbnail_url",
                "published_at",
                "score",
            }


# ===================================================================== params
class TestRequestParameters:
    async def test_query_and_defaults(self, make_provider):
        provider, fake = make_provider()
        await provider.search(_full_query(query="bottlenose dolphin"))
        assert fake.calls[-1][1] == "bottlenose dolphin"
        assert fake.last_kwargs == {
            "region": "us-en",
            "safesearch": "moderate",
            "timelimit": None,
            "max_results": 25,
            "page": 1,
            "backend": "auto",
        }

    @pytest.mark.parametrize(
        ("level", "expected"),
        [
            (SafeSearch.OFF, "off"),
            (SafeSearch.MODERATE, "moderate"),
            (SafeSearch.STRICT, "on"),
        ],
    )
    async def test_safe_search_levels(self, make_provider, level, expected):
        provider, fake = make_provider()
        await provider.search(_full_query(safe_search=level))
        assert fake.last_kwargs["safesearch"] == expected

    @pytest.mark.parametrize(
        ("time_range", "expected"),
        [
            ("day", "d"),
            ("week", "w"),
            ("month", "m"),
            ("year", "y"),
        ],
    )
    async def test_time_ranges(self, make_provider, time_range, expected):
        provider, fake = make_provider()
        await provider.search(_full_query(time_range=time_range))
        assert fake.last_kwargs["timelimit"] == expected

    async def test_language_maps_to_region(self, make_provider):
        provider, fake = make_provider()
        await provider.search(_full_query(language="pt-BR"))
        assert fake.last_kwargs["region"] == "br-pt"

    async def test_language_without_country_uses_default_and_degrades(self, make_provider):
        provider, fake = make_provider()
        response = await provider.search(_full_query(language="en"))
        assert fake.last_kwargs["region"] == "us-en"
        assert "language" in response.metadata.degraded_capabilities
        assert any("region" in w for w in response.metadata.warnings)

    async def test_default_region_from_config(self):
        provider = DdgsProvider(DdgsConfig(enabled=True, default_region="es-es"), client=FakeDdgs())
        fake = provider._client
        await provider.search(_full_query())
        assert fake.last_kwargs["region"] == "es-es"

    async def test_page_passed_through(self, make_provider):
        provider, fake = make_provider()
        response = await provider.search(_full_query(page=3))
        assert fake.last_kwargs["page"] == 3
        assert response.metadata.page == 3

    async def test_limit_passed_as_max_results(self, make_provider):
        provider, fake = make_provider()
        await provider.search(_full_query(limit=5))
        assert fake.last_kwargs["max_results"] == 5

    async def test_limit_clamped_to_config_cap(self):
        provider = DdgsProvider(DdgsConfig(enabled=True, max_results=10), client=FakeDdgs())
        fake = provider._client
        response = await provider.search(_full_query(limit=50))
        assert fake.last_kwargs["max_results"] == 10
        assert "limit" in response.metadata.degraded_capabilities
        assert any("clamped" in w for w in response.metadata.warnings)

    async def test_default_backend_from_config(self):
        provider = DdgsProvider(
            DdgsConfig(enabled=True, default_backend="duckduckgo"), client=FakeDdgs()
        )
        fake = provider._client
        await provider.search(_full_query())
        assert fake.last_kwargs["backend"] == "duckduckgo"

    async def test_sources_map_to_backend(self, make_provider):
        provider, fake = make_provider()
        await provider.search(_full_query(sources=["brave", "mojeek"]))
        assert fake.last_kwargs["backend"] == "brave,mojeek"

    async def test_invalid_backend_rejected_per_vertical(self, make_provider):
        provider, fake = make_provider()
        # 'brave' is a valid text backend but not a videos backend.
        with pytest.raises(UnsupportedSearchCapabilityError) as excinfo:
            await provider.search(_full_query(verticals=["videos"], sources=["brave"]))
        assert "brave" in excinfo.value.message
        assert "duckduckgo" in excinfo.value.message
        assert fake.calls == []  # nothing forwarded to the library
        # Deterministic capability error: the router never falls back on it.
        assert type(excinfo.value) not in FALLBACK_ELIGIBLE_ERRORS

    async def test_unknown_backend_rejected(self, make_provider):
        provider, _ = make_provider()
        with pytest.raises(UnsupportedSearchCapabilityError, match="notanengine"):
            await provider.search(_full_query(sources=["notanengine"]))


# ============================================================ vertical routing
class TestVerticalRouting:
    async def test_unsupported_vertical_degraded(self, make_provider):
        provider, fake = make_provider()
        response = await provider.search(_full_query(verticals=["web", "social"]))
        assert fake.last_method == "text"
        assert "vertical:social" in response.metadata.degraded_capabilities
        assert any("social" in w for w in response.metadata.warnings)
        assert response.verticals == [Vertical.WEB]

    async def test_first_supported_vertical_wins(self, make_provider):
        provider, fake = make_provider()
        response = await provider.search(_full_query(verticals=["news", "images"]))
        # One ddgs search per request, by design: news is served, images
        # reported as degraded.
        assert fake.last_method == "news"
        assert response.verticals == [Vertical.NEWS]
        assert response.metadata.degraded_capabilities == ["vertical:images"]

    async def test_no_supported_vertical_falls_back_to_web(self, make_provider):
        provider, fake = make_provider()
        response = await provider.search(_full_query(verticals=["maps"]))
        assert fake.last_method == "text"
        assert "vertical:maps" in response.metadata.degraded_capabilities
        assert response.verticals == [Vertical.WEB]


# ================================================================= error mapping
class TestErrorMapping:
    async def test_ratelimit_maps_to_retryable_unavailable(self, make_provider):
        provider, _ = make_provider(effect=ddgs_exceptions.RatelimitException("rate limited"))
        with pytest.raises(SearchProviderUnavailableError) as excinfo:
            await provider.search(_full_query())
        assert "rate limited" in excinfo.value.message
        # Retryable: the router may fall back to the next provider.
        assert type(excinfo.value) in FALLBACK_ELIGIBLE_ERRORS

    async def test_timeout_maps_to_domain_timeout(self, make_provider):
        provider, _ = make_provider(effect=ddgs_exceptions.TimeoutException("engine timed out"))
        with pytest.raises(SearchProviderTimeoutError) as excinfo:
            await provider.search(_full_query())
        assert excinfo.value.details == {"timeout_seconds": 10.0}
        assert type(excinfo.value) in FALLBACK_ELIGIBLE_ERRORS

    async def test_blocked_network_error_maps_to_unavailable(self, make_provider):
        provider, _ = make_provider(
            effect=ddgs_exceptions.DDGSException("HTTP 403 blocked by engine")
        )
        with pytest.raises(SearchProviderUnavailableError):
            await provider.search(_full_query())

    async def test_os_error_maps_to_unavailable(self, make_provider):
        provider, _ = make_provider(effect=OSError("connection reset"))
        with pytest.raises(SearchProviderUnavailableError):
            await provider.search(_full_query())

    async def test_no_results_maps_to_empty_response(self, make_provider):
        provider, _ = make_provider(effect=ddgs_exceptions.DDGSException("No results found."))
        response = await provider.search(_full_query())
        assert response.results == []
        assert response.metadata.provider == "ddgs"

    async def test_non_list_payload_raises_invalid_response(self):
        class BrokenClient:
            def text(self, query, **kwargs):
                return {"not": "a list"}

        provider = DdgsProvider(DdgsConfig(enabled=True), client=BrokenClient())
        with pytest.raises(InvalidProviderResponseError):
            await provider.search(_full_query())

    async def test_all_results_malformed_raises(self):
        class GarbageClient:
            def text(self, query, **kwargs):
                return [{"title": "no url"}, {"url": "ftp://x.example", "title": "bad"}]

        provider = DdgsProvider(DdgsConfig(enabled=True), client=GarbageClient())
        with pytest.raises(InvalidProviderResponseError, match="none could be normalized"):
            await provider.search(_full_query())

    async def test_empty_results_are_valid(self):
        class EmptyClient:
            def text(self, query, **kwargs):
                return []

        provider = DdgsProvider(DdgsConfig(enabled=True), client=EmptyClient())
        response = await provider.search(_full_query())
        assert response.results == []


# ============================================================= hard timeout
class TestHardTimeout:
    async def test_wait_for_ceiling_maps_to_timeout(self):
        # The library call outlives the configured ceiling: the provider
        # must give up and raise a domain timeout (the orphaned worker
        # thread is harmless — it only appends to the fake's records).
        provider = DdgsProvider(
            DdgsConfig(enabled=True, timeout_seconds=0.2), client=FakeDdgs(sleep=2.0)
        )
        start = time.monotonic()
        with pytest.raises(SearchProviderTimeoutError):
            await provider.search(_full_query())
        assert time.monotonic() - start < 1.5


# ================================================= event loop / concurrency
class TestEventLoopSafety:
    async def test_sync_call_runs_off_the_event_loop(self, make_provider):
        provider, fake = make_provider(sleep=0.2)

        ticks = 0

        async def heartbeat():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        heartbeat_task = asyncio.create_task(heartbeat())
        try:
            await provider.search(_full_query())
        finally:
            heartbeat_task.cancel()

        # The event loop kept running during the (slow) synchronous search.
        assert ticks > 5
        # The library call ran on a worker thread, not the main thread.
        assert fake.call_threads[0] != threading.main_thread().ident

    async def test_concurrency_limit_honored(self):
        provider = DdgsProvider(
            DdgsConfig(enabled=True, max_concurrent_searches=2),
            client=FakeDdgs(sleep=0.1),
        )
        fake = provider._client
        await asyncio.gather(*(provider.search(_full_query()) for _ in range(6)))
        assert fake.max_concurrent <= 2
        assert len(fake.calls) == 6


# ============================================================== proxy hygiene
class TestProxyHygiene:
    async def test_proxy_never_in_public_errors(self, make_provider, caplog):
        provider, _ = make_provider(
            config=DdgsConfig(enabled=True, proxy=PROXY),
            effect=ddgs_exceptions.DDGSException(f"connection failed via {PROXY}"),
        )
        import logging

        with caplog.at_level(logging.WARNING):
            with pytest.raises(SearchProviderUnavailableError) as excinfo:
                await provider.search(_full_query())
        # Public error: no upstream text at all.
        assert "proxy.example" not in excinfo.value.message
        assert "super-secret" not in excinfo.value.message
        assert "super-secret" not in json.dumps(excinfo.value.details)
        # Logs: redacted, never the raw proxy or its credentials.
        assert "super-secret" not in caplog.text
        assert PROXY not in caplog.text

    async def test_proxy_never_in_diagnostics_or_config(self):
        config = DdgsConfig(enabled=True, proxy=PROXY)
        provider = DdgsProvider(config, client=FakeDdgs())
        dumped = json.dumps(provider.diagnostics())
        assert "super-secret" not in dumped
        assert "proxy.example" not in dumped
        assert provider.diagnostics()["proxy_configured"] is True
        assert "super-secret" not in repr(config)
        assert "proxy" not in config.model_dump()

    async def test_proxy_never_in_response(self, make_provider):
        provider, _ = make_provider(config=DdgsConfig(enabled=True, proxy=PROXY))
        response = await provider.search(_full_query())
        assert "super-secret" not in json.dumps(response.model_dump(mode="json"))


# ================================================== missing optional dependency
class TestOptionalDependency:
    def test_missing_library_reports_unavailable_not_raises(self, monkeypatch):
        import builtins

        real_import = builtins.__import__

        def _blocking_import(name, *args, **kwargs):
            if name == "ddgs" or name.startswith("ddgs."):
                raise ImportError("No module named 'ddgs'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _blocking_import)
        # Constructing the provider must not raise ...
        provider = DdgsProvider(DdgsConfig(enabled=True))
        assert provider.name == "ddgs"
        diagnostics = provider.diagnostics()
        assert diagnostics["library_importable"] is False
        assert "search-ddgs" in diagnostics["unavailable_reason"]

    async def test_missing_library_capabilities_and_search(self, monkeypatch):
        import builtins

        real_import = builtins.__import__

        def _blocking_import(name, *args, **kwargs):
            if name == "ddgs" or name.startswith("ddgs."):
                raise ImportError("No module named 'ddgs'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _blocking_import)
        provider = DdgsProvider(DdgsConfig(enabled=True))
        caps = await provider.capabilities()
        assert caps.available is False
        # The static capability set is still reported.
        assert len(caps.verticals) == 4
        # Searching raises a clear, deterministic error naming the fix.
        with pytest.raises(SearchProviderUnavailableError) as excinfo:
            await provider.search(_full_query())
        assert "search-ddgs" in excinfo.value.message

    async def test_factory_builds_unavailable_provider_without_library(self, monkeypatch):
        import builtins

        from app.core.config import Settings
        from app.search.providers import build_search_providers

        real_import = builtins.__import__

        def _blocking_import(name, *args, **kwargs):
            if name == "ddgs" or name.startswith("ddgs."):
                raise ImportError("No module named 'ddgs'")
            return real_import(name, *args, **kwargs)

        settings = Settings(api_key="test-key", server_api_key_required=False)
        object.__setattr__(settings, "raw_yaml_search", {"providers": {"ddgs": {"enabled": True}}})
        monkeypatch.setattr(builtins, "__import__", _blocking_import)
        # The app still boots: the provider is registered, just unavailable.
        providers = build_search_providers(settings)
        assert [p.name for p in providers] == ["ddgs"]
        caps = await providers[0].capabilities()
        assert caps.available is False


# ==================================================================== factory
class TestFactoryWiring:
    def _settings(self, block: dict | None) -> object:
        from app.core.config import Settings

        settings = Settings(api_key="test-key", server_api_key_required=False)
        object.__setattr__(settings, "raw_yaml_search", block)
        return settings

    def test_disabled_by_default_not_built(self):
        from app.search.providers import build_search_providers

        providers = build_search_providers(self._settings(None))
        assert [p.name for p in providers] == []

    def test_disabled_explicit_not_built(self):
        from app.search.providers import build_search_providers

        providers = build_search_providers(
            self._settings({"providers": {"ddgs": {"enabled": False}}})
        )
        assert providers == []

    def test_enabled_builds_provider(self):
        from app.search.providers import build_search_providers

        providers = build_search_providers(
            self._settings({"providers": {"ddgs": {"enabled": True}}})
        )
        assert len(providers) == 1
        provider = providers[0]
        assert provider.name == "ddgs"
        assert isinstance(provider, SearchProvider)


# =================================================== result normalization units
class TestNormalizeResult:
    def test_non_dict_entry_is_dropped(self):
        assert _normalize_result("not a dict", 1, Vertical.WEB, "ddgs") is None
        assert _normalize_result(None, 1, Vertical.WEB, "ddgs") is None

    def test_missing_url_is_dropped(self):
        assert _normalize_result({"title": "t"}, 1, Vertical.WEB, "ddgs") is None

    def test_relative_url_is_dropped(self):
        assert (
            _normalize_result({"title": "t", "href": "/relative"}, 1, Vertical.WEB, "ddgs") is None
        )

    def test_non_http_url_is_dropped(self):
        result = _normalize_result(
            {"title": "t", "url": "ftp://x.example/f"}, 1, Vertical.WEB, "ddgs"
        )
        assert result is None

    def test_empty_title_is_dropped(self):
        result = _normalize_result(
            {"title": "  ", "url": "https://x.example"}, 1, Vertical.WEB, "ddgs"
        )
        assert result is None

    def test_relative_thumbnail_is_dropped(self):
        result = _normalize_result(
            {"title": "t", "url": "https://x.example", "image": "relative/i.jpg"},
            1,
            Vertical.IMAGES,
            "ddgs",
        )
        assert result is not None
        assert result.thumbnail_url is None

    def test_oversized_source_is_truncated(self):
        result = _normalize_result(
            {"title": "t", "url": "https://x.example", "source": "e" * 150},
            1,
            Vertical.NEWS,
            "ddgs",
        )
        assert result is not None
        assert result.source == "e" * 100

    def test_url_key_precedence(self):
        result = _normalize_result(
            {"title": "t", "url": "https://url.example", "href": "https://href.example"},
            1,
            Vertical.WEB,
            "ddgs",
        )
        assert result is not None
        assert result.url == "https://url.example"

    def test_snippet_key_precedence(self):
        result = _normalize_result(
            {"title": "t", "url": "https://x.example", "body": "b", "description": "d"},
            1,
            Vertical.WEB,
            "ddgs",
        )
        assert result is not None
        assert result.snippet == "b"

    def test_date_precedence_news_then_videos(self):
        news = _normalize_result(
            {"title": "t", "url": "https://x.example", "date": "2026-01-02T00:00:00Z"},
            1,
            Vertical.NEWS,
            "ddgs",
        )
        video = _normalize_result(
            {"title": "t", "url": "https://x.example", "published": "2026-02-03"},
            1,
            Vertical.VIDEOS,
            "ddgs",
        )
        assert news is not None and news.published_at is not None
        assert video is not None and video.published_at is not None
