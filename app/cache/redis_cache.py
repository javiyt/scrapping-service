"""Redis/Valkey cache backend (ticket #164, ADR 0002).

``RedisCache`` implements the :class:`~app.cache.contract.CacheBackend`
contract against a Redis (or Valkey — the wire protocol is identical)
server so several service replicas can share one cache and entries survive
container restarts without a local volume.

Design notes
------------

- **Client**: ``redis-py`` (MIT, sync client — see the ADR 0002 revision;
  Valkey deployments use the same client, it is wire-compatible).
- **Key layout**::

      {prefix}scrape:{cache_key}          scrape entry (JSON, zlib-compressed)
      {prefix}search:{cache_key}          search entry (JSON)
      {prefix}transcript:{cache_key}      transcript entry (JSON)
      {prefix}meta:{ns}                   hash: cache_key -> payload bytes
      {prefix}stats:{ns}                  hash: {"bytes": int}
      {prefix}idx:{ns}:expiry             ZSET: cache_key -> soft expiry ts
      {prefix}idx:scrape:domain:{domain}  SET of scrape keys for that domain
      {prefix}idx:scrape:url:{sha1}       SET of scrape keys for that URL

  ``KEYS`` is never used — scans use ``SCAN`` with a bounded ``COUNT``,
  domain purges use the domain index set, and expired counts use
  ``ZCOUNT`` on the expiry index.
- **TTL**: every entry with an ``expires_at`` gets a hard Redis ``EXPIRE``
  of ``soft_ttl + cache_delete_expired_after_seconds`` (grace window), so
  expired-but-not-yet-purged entries stay readable — the stale-if-error
  substrate the contract requires.  ``expires_at`` also lives in the value,
  so ``is_expired`` reflects the *soft* expiry.
- **Best effort**: every operation is wrapped by a failure guard — Redis
  errors are logged (credentials redacted), counted in metrics, treated as
  a miss, and after repeated failures a short circuit breaker skips Redis
  entirely during its cooldown so a dead server adds no latency.
- **Eviction/limits**: ``cleanup`` only removes soft-expired entries via
  the expiry index; row/size caps are delegated to Redis' own
  ``maxmemory-policy`` (recommended ``allkeys-lru`` or ``volatile-ttl`` —
  see the deployment docs).  ``vacuum`` is a no-op.
"""

from __future__ import annotations

import json
import logging
import time
import zlib
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import redis

from app.cache.models import CacheCleanupResult, CacheEntry, CacheVacuumResult
from app.core.config import Settings
from app.core.security import compute_domain
from app.metrics.prometheus import get_metrics
from app.scraper.normalizer import make_cache_key  # noqa: F401  (parity import)

logger = logging.getLogger("scraper-api.cache.redis")

# Namespaces (mirror the SQLite tables).
_NS_SCRAPE = "scrape"
_NS_SEARCH = "search"
_NS_TRANSCRIPT = "transcript"

# Payloads larger than this are zlib-compressed before storage.
_COMPRESS_THRESHOLD = 1024
_COMPRESSED_MARKER = b"z"

# Circuit breaker: after this many consecutive Redis failures, skip Redis
# for this many seconds (a dead server must add no latency).
_BREAKER_THRESHOLD = 5
_BREAKER_COOLDOWN_SECONDS = 15.0

# SCAN page size (bounded work per round trip).
_SCAN_COUNT = 200


def build_client(settings: Settings) -> redis.Redis:
    """Build the redis-py client from settings.

    Extracted as a module function so tests can inject a fake client
    (fakeredis) without touching the network.
    """
    kwargs: dict[str, Any] = {
        "socket_timeout": settings.cache_redis_socket_timeout_seconds,
        "socket_connect_timeout": settings.cache_redis_socket_timeout_seconds,
        "max_connections": settings.cache_redis_max_connections,
        "decode_responses": False,
    }
    url = settings.cache_redis_url
    if url.startswith("rediss://"):
        # TLS: rediss:// is handled natively; allow opting out of
        # certificate verification for self-hosted certs (internal only).
        kwargs["ssl"] = True
        if settings.cache_redis_ssl_cert_reqs.lower() == "none":
            kwargs["ssl_cert_reqs"] = "none"
    return redis.Redis.from_url(url, **kwargs)


def redact_url(url: str) -> str:
    """Return *url* with any ``user:password`` material masked."""
    try:
        parts = urlsplit(url)
    except Exception:
        return "<unparseable-url>"
    if parts.username is not None or parts.password is not None:
        netloc = parts.netloc
        at = netloc.rfind("@")
        if at == -1:
            return url
        user = netloc[:at].split(":", 1)[0]
        masked = "***@" if not user else f"{user}:***@"
        return url.replace(netloc, masked + netloc[at + 1 :], 1)
    return url


def _to_int(value: Any) -> int:
    """Coerce bytes/str/None (Redis replies) to int."""
    if value is None:
        return 0
    if isinstance(value, bytes):
        value = value.decode()
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


class RedisCache:
    """Redis/Valkey implementation of :class:`CacheBackend` (best effort)."""

    def __init__(self, settings: Settings, client: redis.Redis | None = None) -> None:
        self._settings = settings
        prefix = settings.cache_redis_key_prefix or "scraper:"
        self._prefix = prefix if prefix.endswith(":") or not prefix else f"{prefix}:"
        self._grace_seconds = settings.cache_delete_expired_after_seconds
        self._max_bytes = settings.cache_max_html_size_mb * 1024 * 1024
        self._client: redis.Redis | None = client
        self._failures = 0
        self._breaker_open_until = 0.0

    # ------------------------------------------------------------- lifecycle

    def open(self) -> None:
        if self._client is None:
            self._client = build_client(self._settings)
        logger.info(
            "Redis cache backend ready (url=%s, prefix=%s)",
            redact_url(self._settings.cache_redis_url),
            self._prefix,
        )

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # pragma: no cover - defensive
                logger.debug("Redis close failed", exc_info=True)
            self._client = None

    def health(self) -> dict[str, Any]:
        """``PING``-based health check.  Never raises."""
        url = redact_url(self._settings.cache_redis_url)
        if self._client is None:
            get_metrics().set_gauge("cache_backend_up", 0, backend="redis")
            return {"backend": "redis", "status": "unavailable", "url": url}
        try:
            self._client.ping()
        except Exception as exc:
            get_metrics().set_gauge("cache_backend_up", 0, backend="redis")
            return {"backend": "redis", "status": "error", "url": url, "detail": type(exc).__name__}
        get_metrics().set_gauge("cache_backend_up", 1, backend="redis")
        return {"backend": "redis", "status": "ok", "url": url}

    # -------------------------------------------------------- failure guard

    @property
    def _breaker_open(self) -> bool:
        return time.monotonic() < self._breaker_open_until

    def _record_failure(self, exc: BaseException) -> None:
        self._failures += 1
        get_metrics().inc("cache_backend_errors_total", backend="redis")
        get_metrics().set_gauge("cache_backend_up", 0, backend="redis")
        if self._failures >= _BREAKER_THRESHOLD and not self._breaker_open:
            self._breaker_open_until = time.monotonic() + _BREAKER_COOLDOWN_SECONDS
            logger.warning(
                "Redis cache circuit breaker OPEN for %.0fs after %d consecutive "
                "failures (%s); cache reads/writes are skipped until then",
                _BREAKER_COOLDOWN_SECONDS,
                self._failures,
                type(exc).__name__,
            )
        else:
            logger.debug(
                "Redis cache error (%s); operation treated as a miss",
                type(exc).__name__,
            )

    def _call(self, fn: Callable[[], Any], default: Any) -> Any:
        """Run *fn* against Redis, best effort.

        Returns *default* on any Redis/OSError — a cache outage must never
        fail the enclosing scrape/search/transcript request.
        """
        if self._breaker_open:
            return default
        if self._client is None:
            return default
        started = time.monotonic()
        try:
            result = fn()
        except (redis.RedisError, OSError) as exc:
            self._record_failure(exc)
            return default
        self._failures = 0
        # Backend observability (ticket #168): connection-state gauge and
        # operation latency.  Both labels are bounded ("redis"), never user
        # input.  Latency is recorded in whole milliseconds.
        metrics = get_metrics()
        metrics.set_gauge("cache_backend_up", 1, backend="redis")
        metrics.inc(
            "cache_backend_duration_ms_sum",
            value=max(int((time.monotonic() - started) * 1000), 0),
            backend="redis",
        )
        return result

    # ---------------------------------------------------------- key helpers

    def _k(self, namespace: str, key: str) -> str:
        return f"{self._prefix}{namespace}:{key}"

    def _meta(self, namespace: str) -> str:
        return f"{self._prefix}meta:{namespace}"

    def _stats(self, namespace: str) -> str:
        return f"{self._prefix}stats:{namespace}"

    def _expiry_idx(self, namespace: str) -> str:
        return f"{self._prefix}idx:{namespace}:expiry"

    def _domain_idx(self, domain: str) -> str:
        return f"{self._prefix}idx:scrape:domain:{domain}"

    def _url_idx(self, url: str) -> str:
        import hashlib

        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
        return f"{self._prefix}idx:scrape:url:{digest}"

    # ------------------------------------------------------ serialization

    @staticmethod
    def _encode(payload: str) -> bytes:
        raw = payload.encode("utf-8")
        if len(raw) > _COMPRESS_THRESHOLD:
            return _COMPRESSED_MARKER + zlib.compress(raw, level=6)
        return raw

    @staticmethod
    def _decode(data: bytes | str | None) -> str | None:
        if data is None:
            return None
        if isinstance(data, str):
            return data
        if data.startswith(_COMPRESSED_MARKER):
            return zlib.decompress(data[len(_COMPRESSED_MARKER) :]).decode("utf-8")
        return data.decode("utf-8")

    @staticmethod
    def _entry_to_json(entry: CacheEntry) -> str:
        data = asdict(entry)
        data["fetched_at"] = entry.fetched_at.isoformat()
        data["expires_at"] = entry.expires_at.isoformat() if entry.expires_at else None
        return json.dumps(data)

    @staticmethod
    def _entry_from_json(payload: str) -> CacheEntry:
        data = json.loads(payload)
        data["fetched_at"] = datetime.fromisoformat(data["fetched_at"])
        expires = data.get("expires_at")
        data["expires_at"] = datetime.fromisoformat(expires) if expires else None
        return CacheEntry(**data)

    def _hard_ttl(self, expires_at: datetime | None) -> int | None:
        """Redis EXPIRE value: soft TTL plus the stale grace window."""
        if expires_at is None:
            return None
        soft_ttl = (expires_at - datetime.now(UTC)).total_seconds()
        return max(1, int(soft_ttl) + self._grace_seconds)

    # ------------------------------------------------------ scrape entries

    def get(self, cache_key: str) -> CacheEntry | None:
        def _do() -> CacheEntry | None:
            data = self._client.get(self._k(_NS_SCRAPE, cache_key))
            payload = self._decode(data)
            if payload is None:
                return None
            return self._entry_from_json(payload)

        return self._call(_do, None)

    def set(self, entry: CacheEntry) -> None:
        payload_json = self._entry_to_json(entry)
        raw_len = len(payload_json.encode("utf-8"))
        if raw_len > self._max_bytes:
            logger.warning(
                "Skipping cache write for %s: payload %d bytes exceeds cache_max_html_size_mb=%d",
                entry.cache_key,
                raw_len,
                self._settings.cache_max_html_size_mb,
            )
            return
        payload = self._encode(payload_json)

        def _do() -> None:
            client = self._client
            pipe = client.pipeline(transaction=False)
            pipe.hget(self._meta(_NS_SCRAPE), entry.cache_key)
            old_len = pipe.execute()[0]

            ttl = self._hard_ttl(entry.expires_at)
            domain = compute_domain(entry.url)
            pipe = client.pipeline(transaction=False)
            pipe.set(self._k(_NS_SCRAPE, entry.cache_key), payload)
            if ttl is not None:
                pipe.expire(self._k(_NS_SCRAPE, entry.cache_key), ttl)
            pipe.hset(self._meta(_NS_SCRAPE), entry.cache_key, len(payload))
            if entry.expires_at is not None:
                pipe.zadd(
                    self._expiry_idx(_NS_SCRAPE),
                    {entry.cache_key: entry.expires_at.timestamp()},
                )
            if domain:
                pipe.sadd(self._domain_idx(domain), entry.cache_key)
            pipe.sadd(self._url_idx(entry.url), entry.cache_key)
            delta = len(payload) - int(old_len or 0)
            pipe.hincrby(self._stats(_NS_SCRAPE), "bytes", delta)
            pipe.execute()

        self._call(_do, None)

    def delete(self, cache_key: str) -> bool:
        def _do() -> bool:
            data = self._client.getdel(self._k(_NS_SCRAPE, cache_key))
            if data is None:
                return False
            payload = self._decode(data)
            entry = self._entry_from_json(payload) if payload else None
            self._unlink_index_entries(
                _NS_SCRAPE,
                cache_key,
                url=entry.url if entry else None,
                payload_len=len(data),
            )
            return True

        return bool(self._call(_do, False))

    def delete_by_url(self, url: str) -> bool:
        def _do() -> bool:
            url_key = self._url_idx(url)
            members = self._client.smembers(url_key)
            if not members:
                return False
            self._delete_keys(
                _NS_SCRAPE, [m.decode() if isinstance(m, bytes) else m for m in members]
            )
            self._client.delete(url_key)
            return True

        return bool(self._call(_do, False))

    def purge(self, domain: str | None = None) -> int:
        def _do() -> int:
            if domain:
                members = self._client.smembers(self._domain_idx(domain))
                keys = [m.decode() if isinstance(m, bytes) else m for m in members]
                purged = self._delete_keys(_NS_SCRAPE, keys) if keys else 0
                if members:
                    self._client.delete(self._domain_idx(domain))
                return purged
            # Full purge: bounded SCAN over the scrape namespace, then drop
            # the namespace's indexes and stats.
            keys = [
                k[len(f"{self._prefix}{_NS_SCRAPE}:") :]
                for k in self._scan_keys(f"{self._prefix}{_NS_SCRAPE}:*")
            ]
            purged = self._delete_keys(_NS_SCRAPE, keys)
            self._reset_namespace(_NS_SCRAPE)
            # Drop domain/url indexes too (bounded scan).
            idx_keys = self._scan_keys(f"{self._prefix}idx:scrape:*")
            if idx_keys:
                for batch in _batches(idx_keys, _SCAN_COUNT):
                    self._client.delete(*batch)
            return purged

        return int(self._call(_do, 0))

    def exists(self, cache_key: str) -> bool:
        return bool(self._call(lambda: self._client.exists(self._k(_NS_SCRAPE, cache_key)), False))

    def is_expired(self, cache_key: str) -> bool:
        def _do() -> bool:
            if not self._client.exists(self._k(_NS_SCRAPE, cache_key)):
                return True  # missing counts as expired (contract)
            score = self._client.zscore(self._expiry_idx(_NS_SCRAPE), cache_key)
            if score is None:
                return False  # no soft expiry recorded → never expires
            return time.time() >= score

        return bool(self._call(_do, True))

    def stats(self) -> dict[str, Any]:
        search_stats = self.search_stats()
        transcript_stats = self.transcript_stats()
        scrape = self._namespace_stats(_NS_SCRAPE)
        return {
            "total_entries": scrape["entries"],
            "total_size_bytes": scrape["bytes"],
            "expired_entries": scrape["expired"],
            "cache_path": redact_url(self._settings.cache_redis_url),
            **search_stats,
            **transcript_stats,
        }

    # ------------------------------------------------------ search entries

    def get_search_entry(self, cache_key: str) -> dict[str, Any] | None:
        def _do() -> dict[str, Any] | None:
            data = self._client.get(self._k(_NS_SEARCH, cache_key))
            payload = self._decode(data)
            return json.loads(payload) if payload is not None else None

        return self._call(_do, None)

    def set_search_entry(
        self,
        *,
        cache_key: str,
        request: str,
        response: str,
        fetched_at: datetime,
        expires_at: datetime | None,
        content_length: int,
    ) -> None:
        self._set_row_entry(
            _NS_SEARCH,
            cache_key=cache_key,
            request=request,
            response=response,
            fetched_at=fetched_at,
            expires_at=expires_at,
            content_length=content_length,
        )

    def delete_search_entry(self, cache_key: str) -> bool:
        return self._delete_row_entry(_NS_SEARCH, cache_key)

    def purge_search(self) -> int:
        return int(self._call(lambda: self._purge_namespace(_NS_SEARCH), 0))

    def search_stats(self) -> dict[str, Any]:
        s = self._namespace_stats(_NS_SEARCH)
        return {
            "search_total_entries": s["entries"],
            "search_total_size_bytes": s["bytes"],
            "search_expired_entries": s["expired"],
        }

    # --------------------------------------------------- transcript entries

    def get_transcript_entry(self, cache_key: str) -> dict[str, Any] | None:
        def _do() -> dict[str, Any] | None:
            data = self._client.get(self._k(_NS_TRANSCRIPT, cache_key))
            payload = self._decode(data)
            return json.loads(payload) if payload is not None else None

        return self._call(_do, None)

    def set_transcript_entry(
        self,
        *,
        cache_key: str,
        request: str,
        response: str,
        fetched_at: datetime,
        expires_at: datetime | None,
        content_length: int,
    ) -> None:
        self._set_row_entry(
            _NS_TRANSCRIPT,
            cache_key=cache_key,
            request=request,
            response=response,
            fetched_at=fetched_at,
            expires_at=expires_at,
            content_length=content_length,
        )

    def delete_transcript_entry(self, cache_key: str) -> bool:
        return self._delete_row_entry(_NS_TRANSCRIPT, cache_key)

    def purge_transcript(self) -> int:
        return int(self._call(lambda: self._purge_namespace(_NS_TRANSCRIPT), 0))

    def transcript_stats(self) -> dict[str, Any]:
        s = self._namespace_stats(_NS_TRANSCRIPT)
        return {
            "transcript_total_entries": s["entries"],
            "transcript_total_size_bytes": s["bytes"],
            "transcript_expired_entries": s["expired"],
        }

    # ------------------------------------------------- row-entry helpers

    def _set_row_entry(
        self,
        namespace: str,
        *,
        cache_key: str,
        request: str,
        response: str,
        fetched_at: datetime,
        expires_at: datetime | None,
        content_length: int,
    ) -> None:
        row = {
            "cache_key": cache_key,
            "request": request,
            "response": response,
            "fetched_at": fetched_at.isoformat(),
            "expires_at": expires_at.isoformat() if expires_at else None,
            "content_length": content_length,
        }
        payload = self._encode(json.dumps(row))

        def _do() -> None:
            client = self._client
            pipe = client.pipeline(transaction=False)
            pipe.hget(self._meta(namespace), cache_key)
            old_len = pipe.execute()[0]

            ttl = self._hard_ttl(expires_at)
            pipe = client.pipeline(transaction=False)
            pipe.set(self._k(namespace, cache_key), payload)
            if ttl is not None:
                pipe.expire(self._k(namespace, cache_key), ttl)
            pipe.hset(self._meta(namespace), cache_key, len(payload))
            if expires_at is not None:
                pipe.zadd(self._expiry_idx(namespace), {cache_key: expires_at.timestamp()})
            pipe.hincrby(self._stats(namespace), "bytes", len(payload) - int(old_len or 0))
            pipe.execute()

        self._call(_do, None)

    def _delete_row_entry(self, namespace: str, cache_key: str) -> bool:
        def _do() -> bool:
            data = self._client.getdel(self._k(namespace, cache_key))
            if data is None:
                return False
            self._unlink_index_entries(namespace, cache_key, payload_len=len(data))
            return True

        return bool(self._call(_do, False))

    # ------------------------------------------------------ shared helpers

    def _unlink_index_entries(
        self,
        namespace: str,
        cache_key: str,
        *,
        url: str | None = None,
        payload_len: int = 0,
    ) -> None:
        """Remove index/stats bookkeeping for one deleted key (best effort)."""
        client = self._client
        pipe = client.pipeline(transaction=False)
        pipe.hdel(self._meta(namespace), cache_key)
        pipe.zrem(self._expiry_idx(namespace), cache_key)
        if namespace == _NS_SCRAPE:
            pipe.hincrby(self._stats(_NS_SCRAPE), "bytes", -payload_len)
            if url:
                domain = compute_domain(url)
                if domain:
                    pipe.srem(self._domain_idx(domain), cache_key)
                pipe.srem(self._url_idx(url), cache_key)
        pipe.execute()

    def _scan_keys(self, pattern: str) -> list[str]:
        """SCAN the keys matching *pattern* (never KEYS), bounded per call."""
        keys: list[str] = []
        cursor = 0
        while True:
            cursor, batch = self._client.scan(cursor=cursor, match=pattern, count=_SCAN_COUNT)
            keys.extend(k.decode() if isinstance(k, bytes) else k for k in batch)
            if cursor == 0:
                return keys

    def _delete_keys(self, namespace: str, cache_keys: list[str]) -> int:
        """DEL a batch of namespace entries (by cache_key) and clean indexes.

        Returns the number of data keys deleted.
        """
        if not cache_keys:
            return 0
        total = 0
        for batch in _batches(cache_keys, _SCAN_COUNT):
            data_keys = [self._k(namespace, ck) for ck in batch]
            pipe = self._client.pipeline(transaction=False)
            pipe.delete(*data_keys)
            pipe.hdel(self._meta(namespace), *batch)
            pipe.zrem(self._expiry_idx(namespace), *batch)
            total += pipe.execute()[0]
        return total

    def _purge_namespace(self, namespace: str) -> int:
        prefix_len = len(f"{self._prefix}{namespace}:")
        keys = [k[prefix_len:] for k in self._scan_keys(f"{self._prefix}{namespace}:*")]
        purged = self._delete_keys(namespace, keys)
        self._reset_namespace(namespace)
        return purged

    def _reset_namespace(self, namespace: str) -> None:
        self._client.delete(
            self._meta(namespace), self._stats(namespace), self._expiry_idx(namespace)
        )

    def _namespace_stats(self, namespace: str) -> dict[str, Any]:
        def _do() -> dict[str, Any]:
            entries = self._client.hlen(self._meta(namespace))
            raw_bytes = self._client.hget(self._stats(namespace), "bytes")
            expired = self._client.zcount(self._expiry_idx(namespace), "-inf", time.time())
            return {
                "entries": int(entries),
                "bytes": int(raw_bytes or 0),
                "expired": max(0, int(expired)),
            }

        return self._call(_do, {"entries": 0, "bytes": 0, "expired": 0})

    # ------------------------------------------------- maintenance (no-op-ish)

    def cleanup(
        self,
        delete_expired_after_seconds: int = 86400,
        max_entries: int = 10000,
        max_size_bytes: int = 512 * 1024 * 1024,
        vacuum: bool = False,
    ) -> CacheCleanupResult:
        """Delete soft-expired entries via the expiry indexes (ZSET range).

        Row-count and size caps are delegated to Redis' ``maxmemory-policy``
        (documented in the deployment guide); this method only performs the
        expired-entry sweep and reports real before/after stats.
        """
        before = {ns: self._namespace_stats(ns) for ns in (_NS_SCRAPE, _NS_SEARCH, _NS_TRANSCRIPT)}
        deleted = 0
        for ns in (_NS_SCRAPE, _NS_SEARCH, _NS_TRANSCRIPT):
            keys = self._call(
                lambda ns=ns: self._client.zrangebyscore(
                    self._expiry_idx(ns), "-inf", time.time(), start=0, num=_SCAN_COUNT * 10
                ),
                [],
            )
            if keys:
                decoded = [k.decode() if isinstance(k, bytes) else k for k in keys]
                deleted += self._delete_keys(ns, decoded)  # expiry idx holds cache_keys
        after = {ns: self._namespace_stats(ns) for ns in (_NS_SCRAPE, _NS_SEARCH, _NS_TRANSCRIPT)}
        return CacheCleanupResult(
            deleted_expired=deleted,
            total_deleted=deleted,
            size_before_bytes=sum(v["bytes"] for v in before.values()),
            size_after_bytes=sum(v["bytes"] for v in after.values()),
            entries_before=sum(v["entries"] for v in before.values()),
            entries_after=sum(v["entries"] for v in after.values()),
            search_deleted_expired=deleted,
            search_total_deleted=deleted,
            search_entries_before=before[_NS_SEARCH]["entries"],
            search_entries_after=after[_NS_SEARCH]["entries"],
            transcript_deleted_expired=deleted,
            transcript_total_deleted=deleted,
            transcript_entries_before=before[_NS_TRANSCRIPT]["entries"],
            transcript_entries_after=after[_NS_TRANSCRIPT]["entries"],
        )

    def vacuum(self) -> CacheVacuumResult:
        """No-op: Redis reclaims memory via its allocator/eviction policy."""
        s = self._namespace_stats(_NS_SCRAPE)
        return CacheVacuumResult(
            vacuumed=False,
            size_before_bytes=s["bytes"],
            size_after_bytes=s["bytes"],
        )


def _batches(items: list[str], size: int):
    for i in range(0, len(items), size):
        yield items[i : i + size]
