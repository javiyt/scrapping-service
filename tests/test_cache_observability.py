"""Cache backend observability tests (ticket #168).

Covers the three observability surfaces the ticket asks for:

- **Metrics**: cache hit/miss/stale counters labelled with ``backend``;
  the backend error counter, duration sum and connection-state gauge.
- **Health/ready**: the active backend and its live status in ``/health``,
  ``/health/deep`` and ``/ready``; a backend outage reports ``degraded``,
  never ``unavailable``/503 (cache reads degrade to misses).
- **End-to-end**: a scrape against the Redis backend (hermetic fakeredis)
  stores on the first request and serves a cache hit on the second.

No network anywhere: Redis is ``fakeredis`` (or a raising fake for the
outage scenarios).
"""

from __future__ import annotations

from typing import Any

import pytest
import redis
from fastapi.testclient import TestClient

from app.api import dependencies
from app.cache.factory import cache_backend_label, create_cache
from app.core.config import Settings
from app.main import app
from app.metrics.prometheus import MetricsCollector

API_KEY = "test-key-for-tests"
AUTH = {"Authorization": f"Bearer {API_KEY}"}

URL = "https://example.com/article"
REAL_HTML = "<html><body>" + " ".join(f"word{i}" for i in range(120)) + "</body></html>"

VALID_API_KEY = API_KEY


@pytest.fixture
def fresh_metrics(monkeypatch):
    """A fresh collector installed as the ``app.metrics.prometheus`` singleton.

    Consumers call ``get_metrics()``, which resolves the module global —
    installing the collector there reaches all of them (patching the module
    attribute would not: importers captured the function at import time).
    """
    import app.metrics.prometheus as prometheus_module

    collector = MetricsCollector()
    monkeypatch.setattr(prometheus_module, "_metrics", collector)
    yield collector


# ============================================================== metric format


class TestLabeledMetricRendering:
    def test_labeled_series_replace_plain_counter(self):
        m = MetricsCollector()
        m.inc("cache_hits_total", backend="redis")
        m.inc("cache_hits_total", backend="redis")
        m.inc("cache_hits_total", backend="sqlite")
        out = m.render()
        assert 'cache_hits_total{backend="redis"} 2' in out
        assert 'cache_hits_total{backend="sqlite"} 1' in out
        # The plain (unlabelled) series must not double-report.
        assert "\ncache_hits_total " not in f"\n{out}"

    def test_plain_counter_still_renders_without_labels(self):
        m = MetricsCollector()
        m.inc("cache_hits_total")
        assert "cache_hits_total 1" in m.render()

    def test_backend_infrastructure_metrics_render(self):
        m = MetricsCollector()
        m.inc("cache_backend_errors_total", backend="redis")
        m.inc("cache_backend_duration_ms_sum", value=3, backend="redis")
        m.set_gauge("cache_backend_up", 0, backend="redis")
        out = m.render()
        assert 'cache_backend_errors_total{backend="redis"} 1' in out
        assert 'cache_backend_duration_ms_sum{backend="redis"} 3' in out
        assert 'cache_backend_up{backend="redis"} 0' in out
        assert "# TYPE cache_backend_up gauge" in out

    def test_unlabelled_set_gauge_unchanged(self):
        m = MetricsCollector()
        m.set_gauge("jobs_running", 4)
        assert "jobs_running 4" in m.render()

    def test_reset_clears_labeled_gauges(self):
        m = MetricsCollector()
        m.set_gauge("cache_backend_up", 1, backend="redis")
        m.reset()
        assert 'cache_backend_up{backend="redis"}' not in m.render()


def _counter(m: MetricsCollector, name: str, **labels: str) -> int:
    if labels:
        key = tuple(sorted(labels.items()))
        return m._labeled_counters.get(name, {}).get(key, 0)
    return m._counters.get(name, 0)


# ============================================================ factory helper


class TestBackendLabel:
    def test_default_is_sqlite(self):
        assert cache_backend_label(Settings(_env_file=None)) == "sqlite"

    def test_normalised(self):
        settings = Settings(_env_file=None, cache_backend=" Redis ")
        assert cache_backend_label(settings) == "redis"


# ================================================================ /health


class TestHealthBackendReporting:
    def test_health_reports_configured_backend_without_io(self, monkeypatch):
        monkeypatch.setattr(
            dependencies, "_settings", Settings(_env_file=None, cache_backend="redis")
        )
        response = TestClient(app).get("/health")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "ok"
        assert data["cache_backend"] == "redis"

    def test_deep_health_reports_backend_down_as_degraded_not_unready(self, monkeypatch):
        """A dead cache backend must not fail the restart probe (503):
        cache reads degrade to misses, so the service keeps serving."""

        class DeadCache:
            def health(self) -> dict[str, Any]:
                return {"backend": "redis", "status": "error", "detail": "ConnectionError"}

        monkeypatch.setattr(dependencies, "_settings", Settings(api_key=VALID_API_KEY))
        app.state.settings = Settings(api_key=VALID_API_KEY)
        app.state.cache = DeadCache()
        try:
            from app.search.cache import SearchCache, SearchCacheConfig
            from app.search.contract import SearchProvider  # noqa: F401
            from app.search.registry import SearchProviderRegistry
            from app.search.router import SearchRouter

            app.state.search_cache = SearchCache(
                store=DeadCache(),  # type: ignore[arg-type]
                router=SearchRouter(SearchProviderRegistry([])),
                config=SearchCacheConfig(),
            )
            response = TestClient(app).get("/health/deep")
        finally:
            for attr in ("cache", "search_cache"):
                if hasattr(app.state, attr):
                    delattr(app.state, attr)

        assert response.status_code == 200  # degraded, not 503/unready
        data = response.json()
        assert data["status"] == "degraded"
        assert data["checks"]["cache_backend"] == "redis"
        assert data["checks"]["cache"].startswith("degraded")

    def test_ready_reports_backend_and_degrades_when_down(self, monkeypatch):
        class DeadCache:
            def health(self) -> dict[str, Any]:
                return {"backend": "memory", "status": "unavailable"}

        monkeypatch.setattr(dependencies, "_settings", Settings(api_key=VALID_API_KEY))
        app.state.cache = DeadCache()  # type: ignore[arg-type]
        try:
            response = TestClient(app).get("/ready", headers=AUTH)
        finally:
            delattr(app.state, "cache")

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "degraded"
        assert data["checks"]["cache_backend"] == "memory"
        assert data["checks"]["cache"].startswith("degraded")


# ========================================================= redis backend


class _DeadRedis:
    """A redis client stand-in whose every operation fails."""

    def ping(self):
        raise redis.ConnectionError("connection refused")

    def get(self, *args, **kwargs):
        raise redis.ConnectionError("connection refused")

    def set(self, *args, **kwargs):
        raise redis.ConnectionError("connection refused")

    def close(self):
        pass


class TestRedisBackendMetrics:
    def _settings(self) -> Settings:
        return Settings(_env_file=None, cache_backend="redis")

    def test_connection_gauge_and_latency_on_success(self, fresh_metrics, monkeypatch):
        import fakeredis

        from app.cache import redis_cache as redis_module

        monkeypatch.setattr(
            redis_module, "build_client", lambda settings: fakeredis.FakeStrictRedis()
        )
        cache = create_cache(self._settings())
        try:
            cache.health()
            assert fresh_metrics.get("cache_backend_up", backend="redis") == 1
            # A successful operation records latency (>= 0 ms, always present).
            cache.get("missing-key")
            assert "cache_backend_duration_ms_sum" in fresh_metrics._labeled_counters
        finally:
            cache.close()

    def test_failure_updates_gauge_and_error_counter(self, fresh_metrics):
        cache = create_cache(self._settings())
        cache._client = _DeadRedis()  # simulate an outage after open()
        try:
            assert cache.get("k") is None  # best effort: miss, never raises
            assert fresh_metrics.get("cache_backend_up", backend="redis") == 0
            assert fresh_metrics.get("cache_backend_errors_total", backend="redis") >= 1
            health = cache.health()
            assert health["status"] == "error"
            assert fresh_metrics.get("cache_backend_up", backend="redis") == 0
        finally:
            cache.close()


# ================================================================ end-to-end


class TestRedisBackendEndToEnd:
    def test_scrape_twice_second_is_a_cache_hit(self, tmp_path, monkeypatch, fresh_metrics):
        """Acceptance criterion: with the Redis backend up, the second
        identical scrape is served from the cache — through the real
        FastAPI app, real ScraperService orchestration and real cache
        backend (hermetic fakeredis, scripted HTTP/browser I/O)."""
        import fakeredis

        from app.cache import redis_cache as redis_module
        from app.scraper.http_fetcher import FetchResult, HttpFetcher
        from app.scraper.service import ScraperService
        from tests.fakes import FakeBrowserBackend

        server = fakeredis.FakeServer()
        monkeypatch.setattr(
            redis_module,
            "build_client",
            lambda settings: fakeredis.FakeStrictRedis(server=server),
        )

        settings = Settings(
            api_key=API_KEY,
            cache_backend="redis",
            cache_redis_url="redis://localhost:6379/0",
            security_block_private_ips=True,
            security_block_localhost=True,
            cache_stale_if_error=True,
            cache_default_ttl_seconds=3600,
        )
        cache = create_cache(settings)
        service = ScraperService(settings=settings, cache=cache)
        service._browser_backend = FakeBrowserBackend("botasaurus")

        class ScriptedHttpFetcher(HttpFetcher):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                import httpx

                self._http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: None))
                self.requests: list[str] = []

            async def fetch(self, url: str, **kwargs) -> FetchResult:  # type: ignore[override]
                self.requests.append(url)
                return FetchResult(html=REAL_HTML, status_code=200, final_url=url, headers={})

        scripted = ScriptedHttpFetcher(
            timeout_seconds=settings.scraper_timeout_seconds,
            max_concurrency=settings.scraper_max_concurrency,
        )
        service.http_fetcher = scripted

        app.state.scraper = service
        app.state.settings = settings
        # Route metric labels resolve the backend through the settings
        # singleton (``Depends(get_settings)``), so point it at this test's
        # settings too.
        monkeypatch.setattr(dependencies, "_settings", settings)
        try:
            client = TestClient(app)
            first = client.post("/v1/scrape", json={"url": URL, "mode": "auto"}, headers=AUTH)
            assert first.status_code == 200, first.text
            assert first.json()["from_cache"] is False
            assert len(scripted.requests) == 1

            second = client.post("/v1/scrape", json={"url": URL, "mode": "auto"}, headers=AUTH)
            assert second.status_code == 200
            assert second.json()["from_cache"] is True
            assert len(scripted.requests) == 1  # no second fetch

            # Metrics reflect the active backend.
            assert _counter(fresh_metrics, "cache_misses_total", backend="redis") == 1
            assert _counter(fresh_metrics, "cache_hits_total", backend="redis") == 1
            rendered = fresh_metrics.render()
            assert 'cache_backend_up{backend="redis"} 1' in rendered
        finally:
            if hasattr(app.state, "scraper"):
                delattr(app.state, "scraper")
            if hasattr(app.state, "settings"):
                delattr(app.state, "settings")
            cache.close()


class TestAdminEndpointsOnAlternateBackend:
    """The cache admin endpoints are contract-level: they must work with
    every backend, not just the default SQLite one (ticket #168)."""

    def test_stats_purge_cleanup_and_vacuum_against_redis(self, monkeypatch):
        import fakeredis

        from app.cache import redis_cache as redis_module

        monkeypatch.setattr(
            redis_module, "build_client", lambda settings: fakeredis.FakeStrictRedis()
        )
        settings = Settings(
            api_key=VALID_API_KEY,
            cache_backend="redis",
            cache_redis_url="redis://localhost:6379/0",
        )
        cache = create_cache(settings)
        monkeypatch.setattr(dependencies, "_settings", settings)
        app.state.cache = cache  # type: ignore[assignment]
        try:
            client = TestClient(app)
            # Seed one entry through the backend directly.
            from datetime import UTC, datetime, timedelta

            from app.cache.models import CacheEntry

            now = datetime.now(UTC)
            cache.set(
                CacheEntry(
                    cache_key="admin1",
                    url="https://admin.example.com/page",
                    final_url="https://admin.example.com/page",
                    status_code=200,
                    html=REAL_HTML,
                    fetched_at=now,
                    expires_at=now + timedelta(hours=6),
                    mode="html",
                    content_length=len(REAL_HTML),
                    headers=None,
                    error_metadata=None,
                )
            )

            stats = client.get("/v1/cache/stats", headers=AUTH)
            assert stats.status_code == 200
            assert stats.json()["total_entries"] >= 1
            assert stats.json()["cache_path"].startswith("redis://")

            purge = client.post("/v1/cache/purge?domain=admin.example.com", headers=AUTH)
            assert purge.status_code == 200
            assert purge.json()["purged_entries"] >= 1

            cleanup = client.post("/v1/cache/cleanup", headers=AUTH)
            assert cleanup.status_code == 200

            vacuum = client.post("/v1/cache/vacuum", headers=AUTH)
            assert vacuum.status_code == 200  # no-op on Redis, documented
        finally:
            delattr(app.state, "cache")
            cache.close()
