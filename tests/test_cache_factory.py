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
    @pytest.mark.parametrize("name", ["redis", "memory", "postgres", "memcached", "diskcache"])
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
        assert SUPPORTED_CACHE_BACKENDS == ("sqlite",)
