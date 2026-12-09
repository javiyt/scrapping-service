"""Tiered cache (memory L1 + shared L2) behaviour tests (ticket #167).

The backend-agnostic contract suite (``tests/test_cache_contract.py``)
covers the protocol via the production factory; these tests pin the
tiering behaviour itself:

- hit/miss propagation (L1 hit skips L2; L2 hit backfills L1)
- the L1 retention TTL, capped by the entry's own expiry
- write-through and invalidation on both layers
- L2 outage degrades to L1-only (reads, writes, stats, health)
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.cache.memory_cache import MemoryCache
from app.cache.models import CacheEntry
from app.cache.tiered_cache import TieredCache
from app.core.config import Settings


def _settings() -> Settings:
    return Settings(_env_file=None)


def _entry(
    key: str = "k1",
    url: str = "https://example.com/a",
    html: str = "<html>hi</html>",
    ttl_seconds: float = 3600,
    expires_at: datetime | None = None,
) -> CacheEntry:
    now = datetime.now(UTC)
    return CacheEntry(
        cache_key=key,
        url=url,
        final_url=url,
        status_code=200,
        html=html,
        fetched_at=now,
        expires_at=expires_at if expires_at is not None else now + timedelta(seconds=ttl_seconds),
        mode="html",
        content_length=len(html),
        headers=None,
        error_metadata=None,
    )


def _row(key: str = "s1", response: str = '{"results": []}') -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "cache_key": key,
        "request": "{}",
        "response": response,
        "fetched_at": now,
        "expires_at": now + timedelta(hours=1),
        "content_length": len(response),
    }


class SpyBackend:
    """``MemoryCache`` wrapper that counts calls and can simulate an outage.

    ``fail`` makes the scrape read/write/stats paths raise, mimicking a
    shared L2 (Redis) that is down.
    """

    def __init__(self, fail: bool = False) -> None:
        self.inner = MemoryCache(_settings())
        self.fail = fail
        self.get_calls = 0
        self.set_calls = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def _maybe_fail(self) -> None:
        if self.fail:
            raise ConnectionError("L2 is down")

    def get(self, cache_key: str) -> CacheEntry | None:
        self.get_calls += 1
        self._maybe_fail()
        return self.inner.get(cache_key)

    def set(self, entry: CacheEntry) -> None:
        self.set_calls += 1
        self._maybe_fail()
        self.inner.set(entry)

    def stats(self) -> dict[str, Any]:
        self._maybe_fail()
        return self.inner.stats()

    def cleanup(self, *args: Any, **kwargs: Any) -> Any:
        self._maybe_fail()
        return self.inner.cleanup(*args, **kwargs)

    def vacuum(self) -> Any:
        self._maybe_fail()
        return self.inner.vacuum()

    def health(self) -> dict[str, Any]:
        if self.fail:
            return {"backend": "spy", "status": "error"}
        return self.inner.health()


def _tiered(l2: SpyBackend, l1_ttl: float = 30.0) -> TieredCache:
    return TieredCache(l1=MemoryCache(_settings()), l2=l2, l1_ttl_seconds=l1_ttl)


# ------------------------------------------------------------ write-through


class TestWriteThrough:
    def test_set_writes_both_layers(self) -> None:
        l2 = SpyBackend()
        cache = _tiered(l2)
        entry = _entry()
        cache.set(entry)
        assert l2.set_calls == 1
        assert l2.inner.get(entry.cache_key) is not None
        assert cache.get(entry.cache_key) is not None

    def test_search_and_transcript_rows_write_through(self) -> None:
        l2 = SpyBackend()
        cache = _tiered(l2)
        row = _row()
        cache.set_search_entry(**row)
        assert l2.inner.get_search_entry(row["cache_key"]) is not None
        cache.set_transcript_entry(**{**row, "cache_key": "t1"})
        assert l2.inner.get_transcript_entry("t1") is not None


# -------------------------------------------------------- read-through/L1 hit


class TestReadThrough:
    def test_l1_hit_does_not_touch_l2(self) -> None:
        l2 = SpyBackend()
        cache = _tiered(l2)
        cache.set(_entry())
        assert l2.get_calls == 0
        assert cache.get("k1") is not None
        assert l2.get_calls == 0  # served from L1

    def test_l2_hit_backfills_l1(self) -> None:
        l2 = SpyBackend()
        seed = _tiered(l2)
        seed.set(_entry(html="from L2"))  # populate L2
        # Fresh cache with an empty L1 over the same L2.
        cache = TieredCache(l1=MemoryCache(_settings()), l2=l2, l1_ttl_seconds=30)
        got = cache.get("k1")
        assert got is not None and got.html == "from L2"
        assert l2.get_calls == 1
        # Second read is served by L1 — no extra L2 round trip.
        again = cache.get("k1")
        assert again is not None
        assert l2.get_calls == 1

    def test_row_read_through_backfills_l1(self) -> None:
        l2 = SpyBackend()
        row = _row()
        l2.inner.set_search_entry(**row)
        cache = TieredCache(l1=MemoryCache(_settings()), l2=l2, l1_ttl_seconds=30)
        got = cache.get_search_entry("s1")
        assert got is not None and got["response"] == row["response"]
        assert cache.get_search_entry("s1") is not None  # L1 hit

    def test_miss_everywhere_returns_none(self) -> None:
        cache = _tiered(SpyBackend())
        assert cache.get("nope") is None
        assert cache.get_search_entry("nope") is None


# ----------------------------------------------------------- retention TTL


class TestRetentionTTLAndExpiryCap:
    def test_l1_copy_expires_after_l1_ttl(self) -> None:
        l2 = SpyBackend()
        cache = _tiered(l2, l1_ttl=0.05)
        cache.set(_entry())
        assert cache.get("k1") is not None
        time.sleep(0.1)
        assert cache.get("k1") is not None  # refetched...
        assert l2.get_calls == 1  # ...from L2 (retention window elapsed)

    def test_retention_capped_by_entry_expiry(self) -> None:
        l2 = SpyBackend()
        # L1 TTL is huge, but the entry expires in 50 ms: the retention
        # deadline is capped by the entry TTL, so the copy is dropped.
        cache = _tiered(l2, l1_ttl=3600)
        cache.set(_entry(expires_at=datetime.now(UTC) + timedelta(milliseconds=50)))
        assert cache.get("k1") is not None
        time.sleep(0.1)
        cache.get("k1")
        assert l2.get_calls == 1

    def test_expired_entries_never_served_from_l1(self) -> None:
        """Stale-if-error reads revalidate against L2 on every access."""
        l2 = SpyBackend()
        cache = _tiered(l2, l1_ttl=3600)
        stale = _entry(key="stale", expires_at=datetime.now(UTC) - timedelta(seconds=1))
        cache.set(stale)
        got = cache.get("stale")
        assert got is not None and got.is_expired
        cache.get("stale")
        assert l2.get_calls == 2  # retention capped in the past -> L2 read


# ----------------------------------------------------------- invalidation


class TestInvalidation:
    def test_delete_invalidates_both_layers(self) -> None:
        l2 = SpyBackend()
        cache = _tiered(l2)
        cache.set(_entry())
        assert cache.delete("k1") is True
        assert cache.get("k1") is None
        assert l2.inner.get("k1") is None
        assert cache.delete("k1") is False

    def test_purge_invalidates_both_layers(self) -> None:
        l2 = SpyBackend()
        cache = _tiered(l2)
        cache.set(_entry(key="a", url="https://example.com/1"))
        cache.set(_entry(key="b", url="https://example.com/2"))
        assert cache.purge("example.com") == 2
        assert cache.get("a") is None and cache.get("b") is None
        assert l2.inner.get("a") is None and l2.inner.get("b") is None

    def test_row_delete_and_purge_invalidate_both_layers(self) -> None:
        l2 = SpyBackend()
        cache = _tiered(l2)
        cache.set_search_entry(**_row(key="s1"))
        assert cache.delete_search_entry("s1") is True
        assert cache.get_search_entry("s1") is None
        cache.set_transcript_entry(**{**_row(key="t1"), "response": "{}"})
        assert cache.purge_transcript() == 1
        assert cache.get_transcript_entry("t1") is None
        assert l2.inner.get_transcript_entry("t1") is None


# ----------------------------------------------------------- L2 degradation


class TestL2Outage:
    def test_reads_serve_from_l1_while_l2_is_down(self) -> None:
        l2 = SpyBackend()
        cache = _tiered(l2)
        cache.set(_entry(html="warm"))
        l2.fail = True
        got = cache.get("k1")
        assert got is not None and got.html == "warm"

    def test_l1_miss_with_l2_down_returns_none_without_raising(self) -> None:
        l2 = SpyBackend(fail=True)
        cache = _tiered(l2)
        assert cache.get("cold") is None

    def test_writes_do_not_raise_while_l2_is_down(self) -> None:
        l2 = SpyBackend(fail=True)
        cache = _tiered(l2)
        cache.set(_entry())  # L1-only degradation
        assert cache.get("k1") is not None
        cache.set_search_entry(**_row())
        assert cache.get_search_entry("s1") is not None

    def test_stats_fall_back_to_l1_when_l2_is_down(self) -> None:
        l2 = SpyBackend()
        cache = _tiered(l2)
        cache.set(_entry())
        l2.fail = True
        stats = cache.stats()
        assert stats["total_entries"] >= 1  # served by the L1 fallback

    def test_health_reports_degraded_when_l2_is_down(self) -> None:
        l2 = SpyBackend(fail=True)
        cache = _tiered(l2)
        health = cache.health()
        assert health["backend"] == "tiered"
        assert health["status"] == "degraded"
        assert health["l2"]["status"] != "ok"

    def test_cleanup_and_vacuum_survive_l2_down(self) -> None:
        l2 = SpyBackend(fail=True)
        cache = _tiered(l2)
        cache.set(_entry())
        result = cache.cleanup()  # must not raise; falls back to L1 result
        assert result is not None
        vacuum = cache.vacuum()
        assert vacuum.vacuumed in (True, False)


# -------------------------------------------------------------- construction


def test_satisfies_the_backend_contract() -> None:
    from app.cache.contract import CacheBackend

    cache = _tiered(SpyBackend())
    assert isinstance(cache, CacheBackend)


def test_close_closes_both_layers() -> None:
    closed: list[str] = []

    class _Closer(SpyBackend):
        def close(self) -> None:
            closed.append("l2")

    l2 = _Closer()
    l1 = MemoryCache(_settings())
    original_close = l1.close
    l1.close = lambda: (closed.append("l1"), original_close())  # type: ignore[method-assign]
    TieredCache(l1=l1, l2=l2).close()
    assert set(closed) == {"l1", "l2"}


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__])
