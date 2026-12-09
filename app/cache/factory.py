"""Cache backend factory.

Maps the ``cache_backend`` setting to a concrete :class:`CacheBackend`
implementation and fails fast with an actionable message on unknown values
(startup must not limp along with a backend nobody implemented).

Currently ``sqlite`` (default), ``redis`` (Redis/Valkey, ticket #164) and
``memory`` (in-process TTL+LRU, ticket #165) are implemented.
See ADR 0002, ``docs/adr/0002-cache-backends.md``.
"""

from __future__ import annotations

from app.cache.contract import CacheBackend
from app.cache.sqlite_cache import SqliteCache
from app.core.config import Settings

#: Backend names understood by :func:`create_cache`.
SUPPORTED_CACHE_BACKENDS = ("sqlite", "redis", "memory")


def cache_backend_label(settings: Settings) -> str:
    """Return the normalised backend name used as the ``backend`` metric label.

    The label is the operator-configured backend (``sqlite``/``redis``/
    ``memory``) — a bounded set, safe for Prometheus labels.  Used by the
    API layer and the search/transcript cache wrappers so cache metrics
    reflect the active backend (ticket #168).
    """
    return (settings.cache_backend or "sqlite").strip().lower()


class UnsupportedCacheBackendError(ValueError):
    """Raised when ``cache_backend`` names a backend that does not exist."""


def create_cache(settings: Settings) -> CacheBackend:
    """Build the cache backend named by ``settings.cache_backend``.

    The returned backend is **open** (``open()`` already called).  Unknown
    values raise :class:`UnsupportedCacheBackendError` listing the supported
    backends, so a typo in ``SCRAPER_CACHE_BACKEND`` fails at startup with
    an actionable message instead of at first use.
    """
    name = (settings.cache_backend or "sqlite").strip().lower()

    if name == "sqlite":
        cache: CacheBackend = SqliteCache(
            db_path=settings.cache_sqlite_path,
            max_size_mb=settings.cache_max_html_size_mb,
        )
        cache.open()
        return cache

    if name == "redis":
        # Lazy import: the redis package is an optional extra
        # (pip install ".[redis]"); sqlite deployments need not install it.
        from app.cache.redis_cache import RedisCache

        redis_cache: CacheBackend = RedisCache(settings)
        redis_cache.open()
        return redis_cache

    if name == "memory":
        from app.cache.memory_cache import MemoryCache

        memory_cache: CacheBackend = MemoryCache(settings)
        memory_cache.open()
        return memory_cache

    raise UnsupportedCacheBackendError(
        f"Unknown cache_backend {settings.cache_backend!r}. "
        f"Supported backends: {', '.join(repr(b) for b in SUPPORTED_CACHE_BACKENDS)}. "
        "Set SCRAPER_CACHE_BACKEND=sqlite (or leave unset) for the default "
        "embedded SQLite cache."
    )
