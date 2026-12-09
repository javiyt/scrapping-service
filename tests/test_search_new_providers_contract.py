"""Contract tests registering the 4get and DDGS providers through the API.

Ticket #157 pins the *service-level* contract for the two newer providers:
once registered, they must be indistinguishable in behaviour from any other
provider — the router, cache, metrics, health and capabilities endpoints all
pick them up through the :class:`SearchProvider` contract alone, with **no**
provider-specific conditional anywhere in the routing layer.

The chain under test is the full public one::

    TestClient (real FastAPI app)
      -> POST /v1/search        (real request validation)
      -> SearchCache            (real SQLite-backed result cache)
      -> SearchRouter           (real capability-aware routing + fallback)
      -> FourgetProvider        (real, on an httpx.MockTransport instance)
      -> DdgsProvider           (real, on an injected fake ddgs client)

No public internet is ever contacted: the 4get instance is mocked with
``httpx.MockTransport`` and the DDGS library client is injected as a fake
(the same fakes the unit suites use).

Covered contract points (the ticket's list):

- automatic routing order across the new providers,
- transient-failure fallback (DDGS blocked -> next provider, 4get down -> DDGS),
- explicit ``provider`` never falls back,
- capability mismatch (auto skips, explicit rejects),
- definitive configuration errors never fall back (4get pass required),
- cache hit and stale-if-error across the new providers,
- per-provider metrics labels, capabilities and deep-health reporting
  without ever issuing a live search, plus the I/O-free liveness check.
"""

from __future__ import annotations

import ast
import inspect
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from ddgs import exceptions as ddgs_exceptions
from fastapi.testclient import TestClient

from app.cache.sqlite_cache import SqliteCache
from app.core.config import Settings
from app.main import app
from app.metrics import prometheus as prometheus_module
from app.metrics.prometheus import MetricsCollector
from app.search import (
    SearchCache,
    SearchCacheConfig,
    SearchProviderRegistry,
    SearchRouter,
    SearchRouterConfig,
)
from app.search.providers.ddgs import DdgsConfig, DdgsProvider
from app.search.providers.fourget import FourgetConfig, FourgetProvider
from tests.test_ddgs_provider import FakeDdgs
from tests.test_fourget_provider import BASE_URL as FOURGET_BASE_URL
from tests.test_fourget_provider import MockFourget
from tests.test_search_api import AUTH_HEADER, VALID_API_KEY
from tests.test_search_api_contract import (
    PUBLIC_KEYS,
    assert_public_contraction,
)

API_KEY = VALID_API_KEY
AUTH = AUTH_HEADER


# ================================================================== fixtures


@pytest.fixture()
def fresh_metrics(monkeypatch) -> MetricsCollector:
    """Install a fresh collector as the shared ``get_metrics()`` singleton
    (same pattern as the observability suite: every consumer resolves the
    module global at call time)."""
    collector = MetricsCollector()
    monkeypatch.setattr(prometheus_module, "_metrics", collector)
    return collector


@pytest.fixture()
def pipeline(tmp_path):
    """Install a fresh search pipeline (real SQLite-backed cache) on
    ``app.state``; objects pick up the shared collector from
    :func:`fresh_metrics` exactly like the production lifespan wiring."""
    app.state.settings = Settings(api_key=API_KEY)
    app.state.cache = MagicMock()
    app.state.cache.stats.return_value = {"total_entries": 0}

    installed: list[SqliteCache] = []

    class _Installer:
        def install(
            self,
            *providers: Any,
            provider_order: list[str] | None = None,
            cache_config: SearchCacheConfig | None = None,
        ) -> SearchCache:
            router = SearchRouter(
                SearchProviderRegistry(list(providers)),
                SearchRouterConfig(provider_order=provider_order or []),
            )
            store = SqliteCache(db_path=str(tmp_path / f"search-{len(installed)}.db"))
            store.open()
            installed.append(store)
            app.state.search_cache = SearchCache(
                store=store,
                router=router,
                config=cache_config or SearchCacheConfig(),
            )
            return app.state.search_cache

    yield _Installer()

    for store in installed:
        try:
            store.close()
        except Exception:
            pass
    for attr in ("cache", "search_cache"):
        if hasattr(app.state, attr):
            delattr(app.state, attr)


# ================================================================== helpers


def _client() -> TestClient:
    return TestClient(app)


def _search_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"query": "Miami Dolphins injury report"}
    body.update(overrides)
    return body


def _fourget(**kwargs: Any) -> FourgetProvider:
    config = kwargs.pop("config", None) or FourgetConfig(enabled=True, base_url=FOURGET_BASE_URL)
    return FourgetProvider(config, client=MockFourget(**kwargs).client())


def _ddgs(**kwargs: Any) -> tuple[DdgsProvider, FakeDdgs]:
    config = kwargs.pop("config", None) or DdgsConfig(enabled=True)
    fake = FakeDdgs(**kwargs)
    return DdgsProvider(config, client=fake), fake


def _provider_names(body: dict) -> list[str]:
    return [item["provider"] for item in body["results"]]


# ================================================== factory / router neutrality


class TestRegistrationContract:
    """The providers are registered through the shared factory and the
    routing layer stays provider-neutral (ticket #157 acceptance)."""

    def test_router_has_no_provider_specific_conditionals(self):
        """No concrete provider name may appear as a *code* literal in the
        router or registry — names in docstrings/comments (documentation)
        are fine, ``if provider == "ddgs"`` is not."""
        forbidden = {"4get", "ddgs", "searxng", "camofox"}
        for module in (SearchRouter, SearchProviderRegistry):
            source = inspect.getsource(module)
            tree = ast.parse(source)
            docstring_nodes = set()
            container_types = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            for node in ast.walk(tree):
                if isinstance(node, container_types):
                    if (
                        node.body
                        and isinstance(node.body[0], ast.Expr)
                        and isinstance(node.body[0].value, ast.Constant)
                        and isinstance(node.body[0].value.value, str)
                    ):
                        docstring_nodes.add(id(node.body[0].value))
            code_literals = {
                n.value
                for n in ast.walk(tree)
                if isinstance(n, ast.Constant)
                and isinstance(n.value, str)
                and id(n) not in docstring_nodes
            }
            leaked = code_literals & forbidden
            assert not leaked, (
                f"{module.__module__} contains provider-specific literals: {sorted(leaked)}"
            )

    def test_factory_registers_both_when_enabled(self, monkeypatch):
        """``build_search_providers`` registers 4get and DDGS purely from
        their enabled flags (no other wiring needed)."""
        monkeypatch.setenv("SCRAPER_SEARCH_4GET_ENABLED", "true")
        monkeypatch.setenv("SCRAPER_SEARCH_4GET_BASE_URL", FOURGET_BASE_URL)
        monkeypatch.setenv("SCRAPER_SEARCH_DDGS_ENABLED", "true")

        from app.search.providers import build_search_providers

        settings = Settings(api_key=API_KEY)
        names = [provider.name for provider in build_search_providers(settings)]
        assert "4get" in names
        assert "ddgs" in names


# ======================================================= routing order (auto)


class TestAutoRoutingOrder:
    """``provider: auto`` honours ``provider_order`` across the new
    providers."""

    def test_ddgs_first_serves_the_request(self, pipeline):
        fourget = _fourget()
        ddgs, fake = _ddgs()
        pipeline.install(ddgs, fourget, provider_order=["ddgs", "4get"])

        response = _client().post("/v1/search", json=_search_body(), headers=AUTH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert_public_contraction(body)
        assert set(_provider_names(body)) == {"ddgs"}
        assert body["metadata"]["provider"] == "ddgs"
        assert fake.last_method == "text"

    def test_4get_first_serves_the_request(self, pipeline):
        fourget = _fourget()
        ddgs, fake = _ddgs()
        pipeline.install(ddgs, fourget, provider_order=["4get", "ddgs"])

        response = _client().post("/v1/search", json=_search_body(), headers=AUTH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert_public_contraction(body)
        assert set(_provider_names(body)) == {"4get"}
        assert fake.calls == []  # the second provider was never touched


# ================================================= fallback on transient errors


class TestTransientFallback:
    """Retryable failures of one new provider fall back to the next."""

    def test_ddgs_blocked_falls_back_to_4get(self, pipeline):
        fourget = _fourget()
        ddgs, _ = _ddgs(effect=ddgs_exceptions.RatelimitException("rate limited"))
        pipeline.install(ddgs, fourget, provider_order=["ddgs", "4get"])

        response = _client().post("/v1/search", json=_search_body(), headers=AUTH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert_public_contraction(body)
        assert set(_provider_names(body)) == {"4get"}
        assert body["metadata"]["fallback_occurred"] is True
        assert body["metadata"]["providers_attempted"] == ["ddgs", "4get"]

    def test_4get_unreachable_is_skipped_in_favour_of_ddgs(self, pipeline):
        mock = MockFourget(effect=httpx.ConnectError("instance down"))
        fourget = FourgetProvider(
            FourgetConfig(enabled=True, base_url=FOURGET_BASE_URL), client=mock.client()
        )
        ddgs, fake = _ddgs()
        pipeline.install(ddgs, fourget, provider_order=["4get", "ddgs"])

        response = _client().post("/v1/search", json=_search_body(), headers=AUTH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert_public_contraction(body)
        assert set(_provider_names(body)) == {"ddgs"}
        # A down instance is skipped at probe time (no fallback needed):
        # only the cheap health probe touched it, never a search endpoint.
        assert mock.search_requests() == []
        assert fake.calls  # DDGS really served it

    def test_explicit_provider_never_falls_back(self, pipeline):
        mock = MockFourget()
        fourget = FourgetProvider(
            FourgetConfig(enabled=True, base_url=FOURGET_BASE_URL), client=mock.client()
        )
        ddgs, _ = _ddgs(effect=ddgs_exceptions.DDGSException("HTTP 403 blocked"))
        pipeline.install(ddgs, fourget, provider_order=["ddgs", "4get"])

        response = _client().post("/v1/search", json=_search_body(provider="ddgs"), headers=AUTH)
        assert response.status_code == 503, response.text
        error = response.json()["error"]
        assert error["type"] == "search_provider_unavailable"
        # The decisive assertion: the fallback provider was probed (skipped
        # for routing only in auto mode; in explicit mode never even that)
        # and never searched.
        assert mock.search_requests() == []


# ===================================================== capability mismatches


class TestCapabilityMismatch:
    """Verticals the provider cannot serve: auto skips, explicit rejects."""

    def test_auto_skips_ddgs_for_music_and_uses_4get(self, pipeline):
        fourget = _fourget()
        ddgs, fake = _ddgs()
        pipeline.install(ddgs, fourget, provider_order=["ddgs", "4get"])

        response = _client().post(
            "/v1/search", json=_search_body(verticals=["music"]), headers=AUTH
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert_public_contraction(body)
        assert set(_provider_names(body)) == {"4get"}
        assert fake.calls == []  # DDGS advertises no music -> never called

    def test_explicit_music_on_ddgs_is_rejected_400(self, pipeline):
        fourget = _fourget()
        ddgs, fake = _ddgs()
        pipeline.install(ddgs, fourget, provider_order=["ddgs", "4get"])

        response = _client().post(
            "/v1/search",
            json=_search_body(provider="ddgs", verticals=["music"]),
            headers=AUTH,
        )
        assert response.status_code == 400, response.text
        assert response.json()["error"]["type"] == "unsupported_search_capability"
        assert fake.calls == []


# ================================================ definitive errors: no fallback


class TestDefinitiveConfigError:
    """A definitive configuration error (4get pass required, HTTP 429)
    propagates without burning fallback attempts."""

    def test_4get_pass_required_never_falls_back(self, pipeline):
        fourget = _fourget(search_status=429)
        ddgs, fake = _ddgs()
        pipeline.install(ddgs, fourget, provider_order=["4get", "ddgs"])

        response = _client().post("/v1/search", json=_search_body(), headers=AUTH)
        assert response.status_code == 503, response.text
        assert response.json()["error"]["type"] == "no_provider_available"
        assert fake.calls == []  # terminal: the second provider is not tried

    def test_4get_pass_required_never_falls_back_when_explicit(self, pipeline):
        fourget = _fourget(search_status=429)
        ddgs, fake = _ddgs()
        pipeline.install(ddgs, fourget, provider_order=["ddgs", "4get"])

        response = _client().post("/v1/search", json=_search_body(provider="4get"), headers=AUTH)
        assert response.status_code == 503, response.text
        assert response.json()["error"]["type"] == "no_provider_available"
        assert fake.calls == []


# ==================================================== cache across new providers


class TestCacheAcrossNewProviders:
    """The shared result cache serves the new providers exactly like the
    others: hit on repeat, stale-if-error on failure."""

    def test_repeat_request_is_served_from_cache(self, pipeline):
        fourget = _fourget()
        ddgs, fake = _ddgs()
        pipeline.install(
            ddgs,
            fourget,
            provider_order=["ddgs", "4get"],
            cache_config=SearchCacheConfig(enabled=True, default_ttl_seconds=900),
        )
        client = _client()

        first = client.post("/v1/search", json=_search_body(), headers=AUTH)
        assert first.status_code == 200, first.text
        assert first.json()["metadata"]["from_cache"] is False

        second = client.post("/v1/search", json=_search_body(), headers=AUTH)
        assert second.status_code == 200, second.text
        assert_public_contraction(second.json())
        assert second.json()["metadata"]["from_cache"] is True
        assert len(fake.calls) == 1  # the cache absorbed the repeat

    def test_stale_if_error_serves_expired_entry_when_ddgs_fails(self, pipeline):
        from datetime import UTC, datetime, timedelta

        ddgs, fake = _ddgs()
        pipeline.install(
            ddgs,  # only provider: failure -> stale path (no fallback target)
            cache_config=SearchCacheConfig(
                enabled=True, default_ttl_seconds=900, stale_if_error=True
            ),
        )
        client = _client()

        first = client.post("/v1/search", json=_search_body(), headers=AUTH)
        assert first.status_code == 200, first.text

        # Back-date the entry until it is expired, then break DDGS.
        store = app.state.search_cache._store
        cache_key = store._conn.execute("SELECT cache_key FROM search_cache").fetchone()[0]
        row = store.get_search_entry(cache_key)
        assert row is not None
        store.set_search_entry(
            cache_key=cache_key,
            request=row["request"],
            response=row["response"],
            fetched_at=datetime.fromisoformat(row["fetched_at"]),
            expires_at=datetime.now(UTC) - timedelta(seconds=1),
            content_length=row["content_length"],
        )
        fake._effect = ddgs_exceptions.RatelimitException("rate limited")

        response = client.post("/v1/search", json=_search_body(), headers=AUTH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert_public_contraction(body)
        assert body["metadata"]["from_cache"] is True
        assert body["metadata"]["stale"] is True
        assert any("stale" in warning for warning in body["metadata"]["warnings"])


# ============================================================= observability


class TestObservabilityContracts:
    """Metrics, capabilities and deep health pick the new providers up
    through the contract — and health never issues a live search."""

    def test_metrics_carry_provider_labels(self, fresh_metrics, pipeline):
        fourget = _fourget()
        ddgs, _ = _ddgs()
        pipeline.install(ddgs, fourget, provider_order=["ddgs", "4get"])
        client = _client()

        client.post("/v1/search", json=_search_body(), headers=AUTH)
        client.post("/v1/search", json=_search_body(provider="4get"), headers=AUTH)

        rendered = fresh_metrics.render()
        assert 'search_provider_attempts_total{"provider"="ddgs"}' in rendered
        assert 'search_provider_attempts_total{"provider"="4get"}' in rendered
        assert 'search_provider_success_total{"provider"="ddgs"}' in rendered
        assert 'search_provider_success_total{"provider"="4get"}' in rendered

    def test_capabilities_endpoint_reports_both_providers(self, pipeline):
        fourget = _fourget()
        ddgs, _ = _ddgs(config=DdgsConfig(enabled=True, max_results=12))
        pipeline.install(ddgs, fourget, provider_order=["ddgs", "4get"])

        response = _client().get("/v1/search/capabilities", headers=AUTH)
        assert response.status_code == 200, response.text
        body = response.json()
        providers = {entry["name"]: entry for entry in body["providers"]}
        assert {"ddgs", "4get"} <= set(providers)

        ddgs_entry = providers["ddgs"]
        assert ddgs_entry["available"] is True
        assert "music" not in ddgs_entry["verticals"]
        assert ddgs_entry["filters"]["paging"] is True
        assert ddgs_entry["max_results"] == 12

        fourget_entry = providers["4get"]
        assert fourget_entry["available"] is True
        assert "music" in fourget_entry["verticals"]
        assert fourget_entry["filters"]["paging"] is False  # single-use npt tokens

    def test_deep_health_reports_both_without_searching(self, pipeline):
        mock = MockFourget()
        fourget = FourgetProvider(
            FourgetConfig(enabled=True, base_url=FOURGET_BASE_URL), client=mock.client()
        )
        ddgs, fake = _ddgs()
        pipeline.install(ddgs, fourget, provider_order=["ddgs", "4get"])

        response = _client().get("/health/deep")
        assert response.status_code == 200, response.text
        body = response.json()
        providers = {entry["name"]: entry for entry in body["checks"]["search"]["providers"]}
        assert {"ddgs", "4get"} <= set(providers)

        ddgs_entry = providers["ddgs"]
        assert ddgs_entry["available"] is True
        assert ddgs_entry["library_importable"] is True
        assert ddgs_entry["proxy_configured"] is False

        fourget_entry = providers["4get"]
        assert fourget_entry["available"] is True
        assert fourget_entry["base_url_configured"] is True

        # No live search was ever issued for health, on either provider.
        assert fake.calls == []
        assert not any(request.url.path.startswith("/api/") for request in mock.requests)
        # The probe used the cheap instance-info endpoint only.
        assert all(request.url.path == "/ami4get" for request in mock.requests)

    def test_liveness_never_touches_providers(self, pipeline):
        mock = MockFourget()
        fourget = FourgetProvider(
            FourgetConfig(enabled=True, base_url=FOURGET_BASE_URL), client=mock.client()
        )
        ddgs, fake = _ddgs()
        pipeline.install(ddgs, fourget, provider_order=["ddgs", "4get"])

        response = _client().get("/health")
        assert response.status_code == 200, response.text
        assert fake.calls == []
        assert mock.requests == []


# =========================================================== leak guards


class TestLeakGuards:
    """Provider-specific fields never leak through the public response."""

    def test_4get_specific_keys_never_leak(self, pipeline):
        fourget = _fourget()
        ddgs, _ = _ddgs()
        pipeline.install(ddgs, fourget, provider_order=["4get", "ddgs"])

        response = _client().post("/v1/search", json=_search_body(), headers=AUTH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert_public_contraction(body)
        assert set(body) <= PUBLIC_KEYS

    def test_ddgs_specific_keys_never_leak(self, pipeline):
        fourget = _fourget()
        ddgs, _ = _ddgs()
        pipeline.install(ddgs, fourget, provider_order=["ddgs", "4get"])

        response = _client().post("/v1/search", json=_search_body(), headers=AUTH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert_public_contraction(body)
        for backend_specific in ("backend", "safesearch", "region", "npt", "embed_url"):
            assert backend_specific not in body["results"][0]
