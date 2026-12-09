"""Crawl cache management.

Provides wrapper and helper functions around the crawl store.
"""

from app.cache.contract import CacheBackend
from app.cache.crawl_store import CrawlStore
from app.cache.factory import (
    SUPPORTED_CACHE_BACKENDS,
    UnsupportedCacheBackendError,
    create_cache,
)

__all__ = [
    "SUPPORTED_CACHE_BACKENDS",
    "CacheBackend",
    "CrawlStore",
    "UnsupportedCacheBackendError",
    "create_cache",
]
