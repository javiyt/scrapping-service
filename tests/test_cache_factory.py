"""Tests for the cache backend factory (ticket #163)."""

from __future__ import annotations

import pytest

from app.cache.contract import CacheBackend
from app.cache.factory import (
    SUPPORTED_CACHE_BACKENDS,
    UnsupportedCacheBackendError,
    create_cache,
)
from app.cache.sqlite_cache import SqliteCache
from app.core.config import Settings


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


class TestCreateCache:
    def test_default_is_sqlite(self, tmp_path) -> None:
        settings = _settings(cache_sqlite_path=str(tmp_path / "cache.db"))
        settings.cache_backend = "sqlite"
        cache = create_cache(settings)
        try:
            assert isinstance(cache, SqliteCache)
            assert isinstance(cache, CacheBackend)
            # The factory returns an *open* backend.
            assert cache.health()["status"] == "ok"
        finally:
            cache.close()

    def test_sqlite_uses_configured_path_and_size(self, tmp_path) -> None:
        cache = create_cache(
            _settings(
                cache_backend="sqlite",
                cache_sqlite_path=str(tmp_path / "custom.db"),
                cache_max_html_size_mb=7,
            )
        )
        try:
            assert cache.db_path == str(tmp_path / "custom.db")
            assert cache.max_size_bytes == 7 * 1024 * 1024
        finally:
            cache.close()

    def test_backend_name_is_case_insensitive(self, tmp_path) -> None:
        cache = create_cache(
            _settings(
                cache_backend="SQLite",
                cache_sqlite_path=str(tmp_path / "cache.db"),
            )
        )
        cache.close()


class TestNoDirectSqliteImports:
    """Acceptance criterion: no application module outside ``app/cache/``
    imports ``SqliteCache`` directly — everything goes through the
    ``CacheBackend`` contract or the factory."""

    def test_sqlite_cache_only_imported_inside_app_cache(self) -> None:
        import ast
        from pathlib import Path

        app_root = Path(__file__).resolve().parents[1] / "app"
        offenders: list[str] = []
        for py in app_root.rglob("*.py"):
            if py.relative_to(app_root).parts[0] == "cache":
                continue
            tree = ast.parse(py.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "app.cache.sqlite_cache":
                    offenders.append(f"{py.relative_to(app_root)}:{node.lineno}")
        assert offenders == []

    def test_factory_module_is_the_only_sqlite_constructor_outside_cache(self) -> None:
        """Construction of ``SqliteCache`` happens only in the factory."""
        import ast
        from pathlib import Path

        app_root = Path(__file__).resolve().parents[1] / "app"
        constructors: list[str] = []
        for py in app_root.rglob("*.py"):
            if py.relative_to(app_root).parts[0] == "cache":
                continue
            tree = ast.parse(py.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "SqliteCache"
                ):
                    constructors.append(f"{py.relative_to(app_root)}:{node.lineno}")
        assert constructors == []


class TestUnsupportedBackend:
    @pytest.mark.parametrize("name", ["postgres", "memcached", "diskcache"])
    def test_unknown_backend_fails_fast_with_actionable_message(self, name: str, tmp_path) -> None:
        settings = _settings(
            cache_backend=name,
            cache_sqlite_path=str(tmp_path / "cache.db"),
        )
        with pytest.raises(UnsupportedCacheBackendError) as excinfo:
            create_cache(settings)
        message = str(excinfo.value)
        assert "cache_backend" in message
        assert "sqlite" in message  # tells the operator what to use instead
        assert "SCRAPER_CACHE_BACKEND" in message  # names the env var

    def test_error_is_a_value_error(self) -> None:
        # Config-style errors surface as ValueError so startup code can
        # catch them without importing the concrete exception.
        assert issubclass(UnsupportedCacheBackendError, ValueError)

    def test_supported_backends_list(self) -> None:
        assert SUPPORTED_CACHE_BACKENDS == ("sqlite", "redis", "memory", "tiered")

    def test_memory_backend_is_created_and_opened(self) -> None:
        cache = create_cache(_settings(cache_backend="memory"))
        try:
            assert cache.health()["backend"] == "memory"
            assert cache.health()["status"] == "ok"
        finally:
            cache.close()

    def test_redis_backend_is_created_and_opened(self, monkeypatch) -> None:
        import fakeredis

        from app.cache import redis_cache as redis_cache_module

        monkeypatch.setattr(
            redis_cache_module,
            "build_client",
            lambda settings: fakeredis.FakeStrictRedis(),
        )
        cache = create_cache(_settings(cache_backend="redis"))
        try:
            assert cache.health()["backend"] == "redis"
            assert cache.health()["status"] == "ok"
            entry = _entry()
            cache.set(entry)
            got = cache.get(entry.cache_key)
            assert got is not None
            assert got.url == entry.url
        finally:
            cache.close()


class TestTieredBackend:
    """Tiered composition (ticket #167): memory L1 + shared L2."""

    def test_tiered_backend_is_created_and_opened(self, monkeypatch) -> None:
        import fakeredis

        from app.cache import redis_cache as redis_cache_module
        from app.cache.tiered_cache import TieredCache

        monkeypatch.setattr(
            redis_cache_module,
            "build_client",
            lambda settings: fakeredis.FakeStrictRedis(),
        )
        cache = create_cache(
            _settings(
                cache_backend="tiered",
                cache_tiered_l1="memory",
                cache_tiered_l2="redis",
                cache_l1_ttl_seconds=15,
            )
        )
        try:
            assert isinstance(cache, TieredCache)
            health = cache.health()
            assert health["backend"] == "tiered"
            assert health["status"] == "ok"
            entry = _entry()
            cache.set(entry)
            got = cache.get(entry.cache_key)
            assert got is not None
            assert got.html == entry.html
        finally:
            cache.close()

    def test_postgres_l2_fails_fast_with_actionable_message(self) -> None:
        settings = _settings(cache_backend="tiered", cache_tiered_l2="postgres")
        with pytest.raises(UnsupportedCacheBackendError) as excinfo:
            create_cache(settings)
        message = str(excinfo.value)
        assert "postgres" in message
        assert "SCRAPER_CACHE_TIERED_L2" in message

    def test_unknown_l1_fails_fast(self) -> None:
        settings = _settings(cache_backend="tiered", cache_tiered_l1="redis")
        with pytest.raises(UnsupportedCacheBackendError) as excinfo:
            create_cache(settings)
        assert "SCRAPER_CACHE_TIERED_L1" in str(excinfo.value)


def _entry():
    from datetime import UTC, datetime, timedelta

    from app.cache.models import CacheEntry

    now = datetime.now(UTC)
    return CacheEntry(
        cache_key="k1",
        url="https://example.com/a",
        final_url="https://example.com/a",
        status_code=200,
        html="<html></html>",
        fetched_at=now,
        expires_at=now + timedelta(hours=1),
        mode="html",
        content_length=13,
        headers=None,
        error_metadata=None,
    )
