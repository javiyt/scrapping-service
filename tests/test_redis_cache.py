"""Redis/Valkey backend tests: failure injection, TTL, redaction, no KEYS.

Unit tests run against ``fakeredis`` (no network).  Failure injection uses a
stub client that raises, mirroring connection refused / timeout / READONLY /
OOM conditions.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import redis

from app.cache import redis_cache as rc
from app.cache.models import CacheEntry
from app.core.config import Settings


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def _entry(key: str = "k1", url: str = "https://example.com/a", **kw) -> CacheEntry:
    now = datetime.now(UTC)
    defaults = {
        "cache_key": key,
        "url": url,
        "final_url": url,
        "status_code": 200,
        "html": "<html><body>hi</body></html>",
        "fetched_at": now,
        "expires_at": now + timedelta(hours=6),
        "mode": "html",
        "content_length": 27,
        "headers": None,
        "error_metadata": None,
    }
    defaults.update(kw)
    return CacheEntry(**defaults)


@pytest.fixture
def fake():
    import fakeredis

    server = fakeredis.FakeServer()
    client = fakeredis.FakeStrictRedis(server=server)
    cache = rc.RedisCache(_settings(cache_backend="redis"), client=client)
    cache.open()
    yield cache
    cache.close()


class BrokenClient:
    """Stub that raises ``exc`` on every command."""

    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        self.calls = 0

    def __getattr__(self, name):
        def _raise(*args, **kwargs):
            self.calls += 1
            raise self.exc

        return _raise


class FakeRedis:
    """Configured cache backed by the broken client."""

    def __init__(self, exc: BaseException) -> None:
        self.client = BrokenClient(exc)
        self.cache = rc.RedisCache(_settings(cache_backend="redis"), client=self.client)
        self.cache.open()


class TestFailureInjection:
    @pytest.mark.parametrize(
        "exc",
        [
            redis.ConnectionError("Connection refused"),
            redis.TimeoutError("Timeout connecting to server"),
            redis.ReadOnlyError("READONLY Redis is in read-only state"),
            redis.OutOfMemoryError("OOM command not allowed"),
            OSError("Network is unreachable"),
        ],
    )
    def test_errors_are_treated_as_misses_and_never_raised(self, exc) -> None:
        broken = FakeRedis(exc)
        assert broken.cache.get("k1") is None
        broken.cache.set(_entry())  # must not raise
        assert broken.cache.exists("k1") is False
        assert broken.cache.is_expired("k1") is True
        assert broken.cache.delete("k1") is False
        assert broken.cache.purge() == 0
        assert broken.cache.search_stats()["search_total_entries"] == 0
        assert broken.cache.get_search_entry("s1") is None
        assert broken.cache.get_transcript_entry("t1") is None
        assert broken.cache.stats()["total_entries"] == 0

    def test_circuit_breaker_opens_after_repeated_failures(self) -> None:
        broken = FakeRedis(redis.ConnectionError("down"))
        for _ in range(rc._BREAKER_THRESHOLD + 3):
            broken.cache.get("k1")
        calls_before = broken.client.calls
        # Breaker open → client is not touched at all (zero added latency).
        for _ in range(5):
            assert broken.cache.get("k1") is None
        assert broken.client.calls == calls_before
        assert broken.cache._breaker_open is True

    def test_health_reports_error_when_redis_is_down(self) -> None:
        broken = FakeRedis(redis.ConnectionError("down"))
        health = broken.cache.health()
        assert health["backend"] == "redis"
        assert health["status"] != "ok"

    def test_health_ok_when_redis_answers(self, fake) -> None:
        assert fake.health() == {
            "backend": "redis",
            "status": "ok",
            "url": _settings().cache_redis_url,
        }

    def test_unopened_backend_is_unavailable(self) -> None:
        cache = rc.RedisCache(_settings(cache_backend="redis"))
        health = cache.health()
        assert health["status"] == "unavailable"
        assert cache.get("k1") is None


class TestNativeTTL:
    def test_entries_get_a_hard_ttl_with_grace_window(self, fake) -> None:
        entry = _entry(expires_at=datetime.now(UTC) + timedelta(hours=1))
        fake.set(entry)
        ttl = fake._client.ttl(fake._k(rc._NS_SCRAPE, "k1"))
        grace = fake._settings.cache_delete_expired_after_seconds
        # Hard TTL = soft TTL (1h) + grace window; never the soft TTL alone.
        assert ttl > 3600
        assert ttl <= 3600 + grace

    def test_entries_without_expiry_never_expire_in_redis(self, fake) -> None:
        fake.set(_entry(expires_at=None))
        assert fake._client.ttl(fake._k(rc._NS_SCRAPE, "k1")) == -1

    def test_soft_expired_entry_is_readable_but_flagged(self, fake) -> None:
        fake.set(
            _entry(
                key="stale",
                expires_at=datetime.now(UTC) - timedelta(seconds=1),
            )
        )
        assert fake.is_expired("stale") is True
        got = fake.get("stale")  # stale-if-error substrate
        assert got is not None
        assert got.html == "<html><body>hi</body></html>"


class TestSecretsRedaction:
    def test_redact_url_masks_password(self) -> None:
        url = "redis://user:supersecret@cache.internal:6379/0"
        redacted = rc.redact_url(url)
        assert "supersecret" not in redacted
        assert redacted == "redis://user:***@cache.internal:6379/0"

    def test_redact_url_masks_passwordless_user(self) -> None:
        assert rc.redact_url("redis://user@host:6379/0") == "redis://user:***@host:6379/0"

    def test_plain_url_untouched(self) -> None:
        url = "redis://localhost:6379/0"
        assert rc.redact_url(url) == url

    def test_open_and_health_never_log_credentials(self, caplog) -> None:
        cache = rc.RedisCache(
            _settings(
                cache_backend="redis",
                cache_redis_url="redis://u:supersecret@localhost:6379/0",
            ),
            client=BrokenClient(redis.ConnectionError("x")),
        )
        with caplog.at_level(logging.DEBUG, logger="scraper-api.cache.redis"):
            cache.open()
            cache.health()
        joined = caplog.text
        assert "u:p@" not in joined
        assert "supersecret" not in joined


class TestNoKeysCommand:
    def test_source_never_uses_keys(self) -> None:
        """Acceptance criterion: the KEYS command must never be used."""
        source = (Path(rc.__file__)).read_text(encoding="utf-8")
        assert ".keys(" not in source


class TestNamespaceLayout:
    def test_keys_are_namespaced_and_prefixed(self, fake) -> None:
        fake.set(_entry(key="abc"))
        fake.set_search_entry(
            cache_key="abc",
            request="{}",
            response="[]",
            fetched_at=datetime.now(UTC),
            expires_at=None,
            content_length=2,
        )
        fake.set_transcript_entry(
            cache_key="abc",
            request="{}",
            response="[]",
            fetched_at=datetime.now(UTC),
            expires_at=None,
            content_length=2,
        )
        prefix = fake._settings.cache_redis_key_prefix
        assert fake._client.exists(f"{prefix}scrape:abc") == 1
        assert fake._client.exists(f"{prefix}search:abc") == 1
        assert fake._client.exists(f"{prefix}transcript:abc") == 1

    def test_large_payloads_are_compressed_on_the_wire(self, fake) -> None:
        big = "x" * 100_000
        fake.set(_entry(key="big", html=big, content_length=len(big)))
        raw = fake._client.get(f"{fake._settings.cache_redis_key_prefix}scrape:big")
        assert raw.startswith(b"z")  # zlib marker
        assert len(raw) < len(big) // 4  # compressible content shrank a lot
        assert fake.get("big").html == big

    def test_payload_over_max_html_size_is_not_stored(self, fake) -> None:
        huge = "x" * (11 * 1024 * 1024)  # above the 10 MB default ceiling
        fake.set(_entry(key="huge", html=huge))
        assert fake.get("huge") is None


class TestPurgeByDomain:
    def test_domain_index_is_maintained(self, fake) -> None:
        fake.set(_entry(key="e1", url="https://example.com/1"))
        fake.set(_entry(key="e2", url="https://example.com/2"))
        fake.set(_entry(key="o1", url="https://other.org/1"))
        assert fake.purge("example.com") == 2
        assert fake.get("e1") is None
        assert fake.get("o1") is not None


# --------------------------------------------------------------------- live
#
# Opt-in integration test against a real Redis server:
#   SCRAPER_TEST_REDIS_URL=redis://localhost:6379/1 \
#     pytest tests/test_redis_cache.py
#
# Uses a unique key prefix and cleans up after itself.

LIVE_REDIS_URL = os.environ.get("SCRAPER_TEST_REDIS_URL", "")


@pytest.mark.skipif(not LIVE_REDIS_URL, reason="SCRAPER_TEST_REDIS_URL not set")
class TestLiveRedis:
    def test_round_trip_against_real_server(self) -> None:
        from app.cache.factory import create_cache

        settings = _settings(
            cache_backend="redis",
            cache_redis_url=LIVE_REDIS_URL,
            cache_redis_key_prefix=f"scraper-test:{uuid.uuid4().hex}:",
        )
        cache = create_cache(settings)
        try:
            assert cache.health()["status"] == "ok"
            entry = _entry(key="live1", url="https://live.test/page")
            cache.set(entry)
            got = cache.get("live1")
            assert got is not None and got.html == entry.html
            assert cache.purge("live.test") == 1
            assert cache.get("live1") is None
        finally:
            cache.purge()  # leave nothing behind
            cache.close()
