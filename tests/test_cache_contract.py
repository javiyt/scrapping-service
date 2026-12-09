"""Reusable cache backend contract tests (ticket #163).

Every cache backend must pass this suite.  The tests are parametrized over
the backends produced by the production factory
(:func:`app.cache.factory.create_cache`), so adding a backend is a matter of
extending :data:`BACKENDS` here — the assertions never change.

Covered behaviors:

- TTL expiry (``expires_at`` in the past -> ``is_expired``)
- stale-if-error substrate (expired entries remain retrievable)
- overwrite semantics (``set`` twice -> one entry, latest wins)
- namespace isolation (scrape / search / transcript never mix)
- purge by domain
- stats shape (aggregate + per-namespace keys)
- max entry size (large HTML payloads round-trip intact)
- lifecycle (``open``/``close``/``health``)
- maintenance no-op tolerance (``cleanup``/``vacuum`` return results)
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.cache.contract import CacheBackend
from app.cache.factory import create_cache
from app.cache.models import CacheEntry

#: Backends every instance of the contract suite runs against.
BACKENDS = ["sqlite", "redis", "memory", "tiered"]

#: Larger than any realistic page, far below the 10 MB service ceiling.
LARGE_HTML = "<html>" + ("x" * (2 * 1024 * 1024)) + "</html>"


def _entry(key: str = "k1", url: str = "https://example.com/a", **overrides: Any) -> CacheEntry:
    now = datetime.now(UTC)
    defaults: dict[str, Any] = {
        "cache_key": key,
        "url": url,
        "final_url": url,
        "status_code": 200,
        "html": "<html><body>hi</body></html>",
        "fetched_at": now,
        "expires_at": now + timedelta(hours=6),
        "mode": "html",
        "content_length": len("<html><body>hi</body></html>"),
        "headers": None,
        "error_metadata": None,
    }
    defaults.update(overrides)
    return CacheEntry(**defaults)


@pytest.fixture(params=BACKENDS, ids=BACKENDS)
def backend(request: pytest.FixtureRequest, tmp_path, monkeypatch) -> CacheBackend:
    from app.core.config import Settings

    if request.param in ("redis", "tiered"):
        # Hermetic Redis: fakeredis bound to one shared FakeServer so
        # close()/open() keep the data (real-server semantics for the
        # lifecycle tests).  Integration against a real Redis server is
        # covered by the opt-in tests marked SCRAPER_TEST_REDIS_URL.
        # 'tiered' uses the same fake as its shared L2 layer.
        import fakeredis

        from app.cache import redis_cache as redis_cache_module

        server = fakeredis.FakeServer()
        monkeypatch.setattr(
            redis_cache_module,
            "build_client",
            lambda settings: fakeredis.FakeStrictRedis(server=server),
        )

    settings = Settings(
        _env_file=None,
        cache_backend=request.param,
        cache_sqlite_path=str(tmp_path / "cache.db"),
        cache_redis_url="redis://localhost:6379/0",
        cache_tiered_l1="memory",
        cache_tiered_l2="redis",
    )
    cache = create_cache(settings)
    try:
        yield cache
    finally:
        cache.close()


# ------------------------------------------------------------------ lifecycle


class TestLifecycle:
    def test_backend_satisfies_the_contract(self, backend: CacheBackend) -> None:
        assert isinstance(backend, CacheBackend)

    def test_health_reports_ok_when_open(self, backend: CacheBackend) -> None:
        health = backend.health()
        assert isinstance(health, dict)
        assert health["status"] == "ok"
        assert "backend" in health

    def test_close_then_reopen(self, backend: CacheBackend) -> None:
        backend.set(_entry())
        backend.close()
        backend.open()
        assert backend.get("k1") is not None


# -------------------------------------------------------------- scrape cache


class TestScrapeEntries:
    def test_round_trip(self, backend: CacheBackend) -> None:
        backend.set(_entry(key="a", url="https://a.test/", html="A"))
        got = backend.get("a")
        assert got is not None
        assert got.url == "https://a.test/"
        assert got.html == "A"
        assert backend.exists("a") is True
        assert backend.exists("missing") is False

    def test_missing_key_returns_none(self, backend: CacheBackend) -> None:
        assert backend.get("nope") is None

    def test_overwrite_keeps_one_entry(self, backend: CacheBackend) -> None:
        backend.set(_entry(key="dup", html="first"))
        backend.set(_entry(key="dup", html="second"))
        assert backend.get("dup").html == "second"
        assert backend.stats()["total_entries"] == 1

    def test_ttl_expiry(self, backend: CacheBackend) -> None:
        backend.set(_entry(key="live"))
        backend.set(_entry(key="dead", expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        backend.set(_entry(key="forever", expires_at=None))
        assert backend.is_expired("live") is False
        assert backend.is_expired("dead") is True
        assert backend.is_expired("forever") is False
        assert backend.is_expired("absent") is True  # missing counts as expired

    def test_stale_if_error_substrate_expired_entries_stay_readable(
        self, backend: CacheBackend
    ) -> None:
        """The stale-if-error policy lives above the backend; the backend
        contract is that expired entries remain fully retrievable."""
        backend.set(
            _entry(
                key="stale",
                html="cached body",
                expires_at=datetime.now(UTC) - timedelta(seconds=1),
            )
        )
        got = backend.get("stale")
        assert got is not None
        assert got.html == "cached body"
        assert got.is_expired is True

    def test_delete_and_delete_by_url(self, backend: CacheBackend) -> None:
        backend.set(_entry(key="d1", url="https://del.test/x"))
        backend.set(_entry(key="d2", url="https://keep.test/y"))
        assert backend.delete("d1") is True
        assert backend.delete("d1") is False  # already gone
        assert backend.delete_by_url("https://keep.test/y") is True
        assert backend.stats()["total_entries"] == 0

    def test_purge_by_domain(self, backend: CacheBackend) -> None:
        backend.set(_entry(key="e1", url="https://example.com/1"))
        backend.set(_entry(key="e2", url="https://example.com/2"))
        backend.set(_entry(key="o1", url="https://other.org/1"))
        purged = backend.purge("example.com")
        assert purged == 2
        assert backend.get("e1") is None
        assert backend.get("e2") is None
        assert backend.get("o1") is not None

    def test_purge_all(self, backend: CacheBackend) -> None:
        backend.set(_entry(key="p1"))
        backend.set(_entry(key="p2"))
        assert backend.purge() == 2
        assert backend.stats()["total_entries"] == 0

    def test_large_payload_round_trips(self, backend: CacheBackend) -> None:
        backend.set(_entry(key="big", html=LARGE_HTML, content_length=len(LARGE_HTML)))
        got = backend.get("big")
        assert got.html == LARGE_HTML
        assert got.content_length == len(LARGE_HTML)


# ---------------------------------------------------------------- search cache


def _search_row(key: str = "s1", response: str = '{"results": []}') -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "cache_key": key,
        "request": "{}",
        "response": response,
        "fetched_at": now,
        "expires_at": now + timedelta(hours=1),
        "content_length": len(response),
    }


class TestSearchEntries:
    def test_round_trip(self, backend: CacheBackend) -> None:
        backend.set_search_entry(**_search_row())
        row = backend.get_search_entry("s1")
        assert row is not None
        assert row["response"] == '{"results": []}'

    def test_overwrite(self, backend: CacheBackend) -> None:
        backend.set_search_entry(**_search_row(response="v1"))
        backend.set_search_entry(**_search_row(response="v2"))
        assert backend.get_search_entry("s1")["response"] == "v2"
        assert backend.search_stats()["search_total_entries"] == 1

    def test_delete_and_purge(self, backend: CacheBackend) -> None:
        backend.set_search_entry(**_search_row(key="s2"))
        assert backend.delete_search_entry("s2") is True
        backend.set_search_entry(**_search_row(key="s3"))
        assert backend.purge_search() == 1
        assert backend.search_stats()["search_total_entries"] == 0

    def test_search_stats_shape(self, backend: CacheBackend) -> None:
        stats = backend.search_stats()
        assert set(stats) >= {
            "search_total_entries",
            "search_total_size_bytes",
            "search_expired_entries",
        }


# ----------------------------------------------------------- transcript cache


def _transcript_row(key: str = "t1", response: str = '{"transcript": ""}') -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "cache_key": key,
        "request": "{}",
        "response": response,
        "fetched_at": now,
        "expires_at": now + timedelta(hours=1),
        "content_length": len(response),
    }


class TestTranscriptEntries:
    def test_round_trip(self, backend: CacheBackend) -> None:
        backend.set_transcript_entry(**_transcript_row())
        row = backend.get_transcript_entry("t1")
        assert row is not None
        assert row["response"] == '{"transcript": ""}'

    def test_delete_and_purge(self, backend: CacheBackend) -> None:
        backend.set_transcript_entry(**_transcript_row(key="t2"))
        assert backend.delete_transcript_entry("t2") is True
        assert backend.purge_transcript() == 0
        backend.set_transcript_entry(**_transcript_row(key="t3"))
        assert backend.purge_transcript() == 1

    def test_transcript_stats_shape(self, backend: CacheBackend) -> None:
        stats = backend.transcript_stats()
        assert set(stats) >= {
            "transcript_total_entries",
            "transcript_total_size_bytes",
            "transcript_expired_entries",
        }


# --------------------------------------------------------- namespace isolation


class TestNamespaceIsolation:
    def test_namespaces_do_not_mix(self, backend: CacheBackend) -> None:
        backend.set(_entry(key="shared"))
        backend.set_search_entry(**_search_row(key="shared"))
        backend.set_transcript_entry(**_transcript_row(key="shared"))

        assert backend.get("shared") is not None
        assert backend.get_search_entry("shared") is not None
        assert backend.get_transcript_entry("shared") is not None

        backend.delete("shared")
        assert backend.get("shared") is None
        assert backend.get_search_entry("shared") is not None
        assert backend.get_transcript_entry("shared") is not None

    def test_purges_are_scoped(self, backend: CacheBackend) -> None:
        backend.set(_entry())
        backend.set_search_entry(**_search_row())
        backend.set_transcript_entry(**_transcript_row())

        backend.purge_search()
        assert backend.stats()["total_entries"] == 1
        assert backend.search_stats()["search_total_entries"] == 0

        backend.purge_transcript()
        assert backend.transcript_stats()["transcript_total_entries"] == 0


# --------------------------------------------------------------------- stats


class TestStatsShape:
    def test_aggregate_stats_shape(self, backend: CacheBackend) -> None:
        stats = backend.stats()
        assert set(stats) >= {
            "total_entries",
            "total_size_bytes",
            "expired_entries",
            "cache_path",
            "search_total_entries",
            "search_total_size_bytes",
            "search_expired_entries",
            "transcript_total_entries",
            "transcript_total_size_bytes",
            "transcript_expired_entries",
        }

    def test_expired_count(self, backend: CacheBackend) -> None:
        backend.set(_entry(key="live"))
        backend.set(_entry(key="dead", expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        stats = backend.stats()
        assert stats["total_entries"] == 2
        assert stats["expired_entries"] == 1


# ---------------------------------------------------------------- maintenance


class TestMaintenance:
    def test_cleanup_returns_a_result(self, backend: CacheBackend) -> None:
        backend.set(_entry(key="m1"))
        result = backend.cleanup(
            delete_expired_after_seconds=86400,
            max_entries=10000,
            max_size_bytes=512 * 1024 * 1024,
        )
        # Native-TTL backends may no-op; the contract is a structured result.
        assert result.entries_after == backend.stats()["total_entries"]

    def test_vacuum_returns_a_result(self, backend: CacheBackend) -> None:
        result = backend.vacuum()
        assert result.vacuumed in (True, False)
