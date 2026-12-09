"""In-memory backend tests: LRU eviction, caps, expiry, warnings, threads.

The shared contract suite (``tests/test_cache_contract.py``) runs against
``memory`` too; these tests cover the memory-specific behaviors.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from app.cache.memory_cache import MemoryCache
from app.cache.models import CacheEntry
from app.core.config import Settings


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def _entry(key: str, url: str = "https://example.com/a", html: str = "x", **kw) -> CacheEntry:
    now = datetime.now(UTC)
    defaults = {
        "cache_key": key,
        "url": url,
        "final_url": url,
        "status_code": 200,
        "html": html,
        "fetched_at": now,
        "expires_at": now + timedelta(hours=6),
        "mode": "html",
        "content_length": len(html),
        "headers": None,
        "error_metadata": None,
    }
    defaults.update(kw)
    return CacheEntry(**defaults)


@pytest.fixture
def mem() -> MemoryCache:
    cache = MemoryCache(_settings(cache_backend="memory"))
    cache.open()
    return cache


class TestStartupWarning:
    def test_open_logs_per_process_warning(self, caplog) -> None:
        cache = MemoryCache(_settings(cache_backend="memory"))
        with caplog.at_level(logging.WARNING, logger="scraper-api.cache.memory"):
            cache.open()
        assert any("per-process" in r.message for r in caplog.records)
        assert any("lost on restart" in r.message for r in caplog.records)


class TestEntryCapEviction:
    def test_lru_eviction_by_max_entries(self) -> None:
        cache = MemoryCache(_settings(cache_backend="memory", cache_max_entries=3))
        cache.open()
        for i in range(5):
            cache.set(_entry(key=f"k{i}"))
        # Oldest two evicted, newest three kept.
        assert cache.get("k0") is None
        assert cache.get("k1") is None
        assert cache.get("k2") is not None
        assert cache.stats()["total_entries"] == 3

    def test_recent_read_protects_from_eviction(self) -> None:
        cache = MemoryCache(_settings(cache_backend="memory", cache_max_entries=3))
        cache.open()
        for i in range(3):
            cache.set(_entry(key=f"k{i}"))
        cache.get("k0")  # touch k0 → k0 becomes most recently used
        cache.set(_entry(key="k3"))  # evicts k1 (oldest untouched)
        assert cache.get("k0") is not None
        assert cache.get("k1") is None
        assert cache.get("k3") is not None


class TestSizeCapEviction:
    def test_zero_budget_evicts_everything_without_crashing(self) -> None:
        cache = MemoryCache(_settings(cache_backend="memory", cache_max_size_mb=0))
        cache.open()
        cache.set(_entry(key="a", html="y" * 400))
        stats = cache.stats()
        assert stats["total_entries"] == 0
        assert stats["total_size_bytes"] == 0
        assert cache.health()["status"] == "ok"

    def test_size_budget_via_patch(self, monkeypatch) -> None:
        cache = MemoryCache(_settings(cache_backend="memory", cache_max_entries=1000))
        cache.open()
        cache._max_size_bytes = 1000  # 1 KB budget
        payload = "y" * 400
        cache.set(_entry(key="a", html=payload))
        cache.set(_entry(key="b", html=payload))
        cache.set(_entry(key="c", html=payload))  # over budget → evicts 'a' (LRU)
        assert cache.get("a") is None
        assert cache.stats()["total_size_bytes"] <= 1000


class TestExpiry:
    def test_expired_entries_stay_readable_until_cleanup(self) -> None:
        cache = MemoryCache(
            _settings(cache_backend="memory", cache_delete_expired_after_seconds=86400)
        )
        cache.open()
        stale = _entry(
            key="stale",
            expires_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        cache.set(stale)
        assert cache.is_expired("stale") is True
        got = cache.get("stale")  # stale-if-error substrate
        assert got is not None and got.html == "x"

    def test_cleanup_removes_entries_past_the_grace_window(self) -> None:
        cache = MemoryCache(
            _settings(cache_backend="memory", cache_delete_expired_after_seconds=60)
        )
        cache.open()
        cache.set(_entry(key="ancient", expires_at=datetime.now(UTC) - timedelta(hours=2)))
        cache.set(
            _entry(key="recently_expired", expires_at=datetime.now(UTC) - timedelta(seconds=5))
        )
        cache.set(_entry(key="live"))
        result = cache.cleanup(delete_expired_after_seconds=60)
        assert cache.get("ancient") is None
        assert cache.get("recently_expired") is not None  # within grace window
        assert cache.get("live") is not None
        assert result.deleted_expired == 1


class TestConcurrency:
    def test_parallel_readers_and_writers(self) -> None:
        cache = MemoryCache(_settings(cache_backend="memory", cache_max_entries=10000))
        cache.open()
        errors: list[BaseException] = []

        def worker(worker_id: int) -> None:
            try:
                for i in range(200):
                    key = f"w{worker_id}-k{i % 20}"
                    cache.set(_entry(key=key, url=f"https://ex{worker_id}.test/{i}"))
                    cache.get(key)
                    cache.exists(key)
                    cache.is_expired(key)
                    cache.stats()
                    if i % 50 == 0:
                        cache.purge(f"ex{worker_id}.test")
            except BaseException as exc:  # pragma: no cover - failure path
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(worker, w) for w in range(8)]
        for f in futures:
            f.result()
        assert errors == []
        # Cache remains internally consistent after the storm.
        health = cache.health()
        assert health["status"] == "ok"


class TestPayloadCeiling:
    def test_payload_over_max_html_size_is_not_stored(self) -> None:
        cache = MemoryCache(_settings(cache_backend="memory", cache_max_html_size_mb=1))
        cache.open()
        cache.set(_entry(key="huge", html="z" * (2 * 1024 * 1024)))
        assert cache.get("huge") is None
