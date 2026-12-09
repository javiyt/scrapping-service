"""In-memory cache backend (ticket #165, ADR 0002).

``MemoryCache`` implements the :class:`~app.cache.contract.CacheBackend`
contract with plain Python data structures — no dependencies, no I/O.  It
targets local development, tests and ephemeral/serverless deployments where
neither a SQLite volume nor Redis is wanted.

Design notes
------------

- **Per-process**: the cache lives in the process heap.  It is *not* shared
  across workers/replicas and is lost on restart — a startup warning says so
  explicitly.
- **Thread safety**: every operation takes an ``RLock``; re-entrant helpers
  (``get`` inside ``purge``-like flows) are safe.
- **LRU**: a single ordered index tracks access order across the three
  namespaces; on reads and writes entries move to the tail, so eviction
  always drops the least-recently-used entry first.
- **Bounds**: per-namespace entry caps come from ``cache_max_entries``; the
  global size budget comes from ``cache_max_size_mb``.  Both are enforced
  eagerly after every write.
- **Expiry**: soft expiry only — expired entries stay readable (the
  stale-if-error substrate the contract requires) until
  :meth:`cleanup` removes them once they are older than
  ``cache_delete_expired_after_seconds`` (the same grace semantics as
  SQLite).  Accesses also lazily report expiry via ``is_expired``.
"""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from app.cache.models import CacheCleanupResult, CacheEntry, CacheVacuumResult
from app.core.config import Settings
from app.core.security import compute_domain

logger = logging.getLogger("scraper-api.cache.memory")

_NS_SCRAPE = "scrape"
_NS_SEARCH = "search"
_NS_TRANSCRIPT = "transcript"
_NAMESPACES = (_NS_SCRAPE, _NS_SEARCH, _NS_TRANSCRIPT)


@dataclass
class _Record:
    """One stored entry: immutable-ish value plus bookkeeping."""

    size_bytes: int
    expires_at: datetime | None
    value: Any  # CacheEntry for scrape; dict of primitives for rows
    is_row: bool = False


@dataclass
class _Namespace:
    data: dict[str, _Record] = field(default_factory=dict)
    size_bytes: int = 0


class MemoryCache:
    """Dependency-free, thread-safe, LRU-evicting :class:`CacheBackend`."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._max_entries = settings.cache_max_entries
        self._max_size_bytes = settings.cache_max_size_mb * 1024 * 1024
        self._grace_seconds = settings.cache_delete_expired_after_seconds
        self._lock = threading.RLock()
        self._namespaces: dict[str, _Namespace] = {ns: _Namespace() for ns in _NAMESPACES}
        # Single global access-order index: (namespace, cache_key), oldest first.
        self._order: OrderedDict[tuple[str, str], None] = OrderedDict()
        # url -> scrape cache keys (scrape namespace only, for delete_by_url).
        self._url_index: dict[str, set[str]] = {}

    # ------------------------------------------------------------- lifecycle

    def open(self) -> None:
        logger.warning(
            "Memory cache backend active: the cache is per-process — it is "
            "NOT shared across workers/replicas and is lost on restart. "
            "Fine for dev/tests; use 'sqlite' or 'redis' in production."
        )

    def close(self) -> None:
        # Nothing to release: contents are garbage-collected with the object.
        # (Contents deliberately survive close()/open() so the lifecycle
        # contract — data persists while the process lives — holds.)
        pass

    def health(self) -> dict[str, Any]:
        with self._lock:
            entries = sum(len(ns.data) for ns in self._namespaces.values())
            size = sum(ns.size_bytes for ns in self._namespaces.values())
        return {
            "backend": "memory",
            "status": "ok",
            "entries": entries,
            "size_bytes": size,
            "max_entries": self._max_entries,
            "max_size_bytes": self._max_size_bytes,
        }

    # ---------------------------------------------------------- internals

    def _touch(self, ns: str, key: str) -> None:
        token = (ns, key)
        self._order.pop(token, None)
        self._order[token] = None

    def _evict(self, token: tuple[str, str]) -> None:
        ns, key = token
        bucket = self._namespaces[ns]
        record = bucket.data.pop(key, None)
        if record is None:
            return
        bucket.size_bytes -= record.size_bytes
        self._order.pop(token, None)
        if ns == _NS_SCRAPE and isinstance(record.value, CacheEntry):
            urls = {record.value.url}
            for url in urls:
                keys = self._url_index.get(url)
                if keys:
                    keys.discard(key)
                    if not keys:
                        self._url_index.pop(url, None)

    def _enforce_limits(
        self,
        max_entries: int | None = None,
        max_size_bytes: int | None = None,
    ) -> int:
        """Evict LRU entries until per-namespace and global bounds hold.

        Returns the number of evicted entries.
        """
        entry_cap = self._max_entries if max_entries is None else max_entries
        size_budget = self._max_size_bytes if max_size_bytes is None else max_size_bytes
        evicted = 0
        # Per-namespace entry cap.
        for ns in _NAMESPACES:
            bucket = self._namespaces[ns]
            while len(bucket.data) > entry_cap:
                for token in self._order:
                    if token[0] == ns:
                        self._evict(token)
                        evicted += 1
                        break
                else:  # pragma: no cover - defensive
                    break
        # Global size budget.
        total = sum(ns.size_bytes for ns in self._namespaces.values())
        while total > size_budget and self._order:
            token = next(iter(self._order))
            ns, _key = token
            bucket = self._namespaces[ns]
            record = bucket.data.get(token[1])
            size = record.size_bytes if record else 0
            self._evict(token)
            evicted += 1
            total -= size
        return evicted

    @staticmethod
    def _is_expired(record: _Record, now: datetime) -> bool:
        return record.expires_at is not None and now >= record.expires_at

    # ------------------------------------------------------ scrape entries

    def get(self, cache_key: str) -> CacheEntry | None:
        with self._lock:
            record = self._namespaces[_NS_SCRAPE].data.get(cache_key)
            if record is None:
                return None
            self._touch(_NS_SCRAPE, cache_key)
            # Shallow copy: every CacheEntry field is immutable, so the
            # caller can never mutate stored state.
            return replace(record.value) if isinstance(record.value, CacheEntry) else None

    def set(self, entry: CacheEntry) -> None:
        payload = entry.html or ""
        size = len(payload.encode("utf-8"))
        if size > self._settings.cache_max_html_size_mb * 1024 * 1024:
            logger.warning(
                "Skipping cache write for %s: payload %d bytes exceeds cache_max_html_size_mb=%d",
                entry.cache_key,
                size,
                self._settings.cache_max_html_size_mb,
            )
            return
        with self._lock:
            bucket = self._namespaces[_NS_SCRAPE]
            old = bucket.data.get(entry.cache_key)
            if old is not None:
                bucket.size_bytes -= old.size_bytes
            bucket.data[entry.cache_key] = _Record(
                size_bytes=size,
                expires_at=entry.expires_at,
                value=entry,
            )
            bucket.size_bytes += size
            self._touch(_NS_SCRAPE, entry.cache_key)
            domain = compute_domain(entry.url)
            if domain:
                self._url_index.setdefault(entry.url, set()).add(entry.cache_key)
            self._enforce_limits()

    def delete(self, cache_key: str) -> bool:
        with self._lock:
            if cache_key not in self._namespaces[_NS_SCRAPE].data:
                return False
            self._evict((_NS_SCRAPE, cache_key))
            return True

    def delete_by_url(self, url: str) -> bool:
        with self._lock:
            keys = self._url_index.pop(url, None)
            if not keys:
                return False
            for key in keys:
                self._evict((_NS_SCRAPE, key))
            return True

    def purge(self, domain: str | None = None) -> int:
        with self._lock:
            if domain:
                doomed: list[tuple[str, str]] = []
                for token, record in list(self._namespaces[_NS_SCRAPE].data.items()):
                    value = record.value
                    computed = compute_domain(value.url) if isinstance(value, CacheEntry) else None
                    if computed and domain in computed:
                        doomed.append((_NS_SCRAPE, token))
                for token in doomed:
                    self._evict(token)
                return len(doomed)
            count = len(self._namespaces[_NS_SCRAPE].data)
            for token in list(self._order):
                if token[0] == _NS_SCRAPE:
                    self._evict(token)
            self._url_index.clear()
            return count

    def exists(self, cache_key: str) -> bool:
        with self._lock:
            return cache_key in self._namespaces[_NS_SCRAPE].data

    def is_expired(self, cache_key: str) -> bool:
        with self._lock:
            record = self._namespaces[_NS_SCRAPE].data.get(cache_key)
            if record is None:
                return True  # missing counts as expired (contract)
            return self._is_expired(record, datetime.now(UTC))

    def stats(self) -> dict[str, Any]:
        search_stats = self.search_stats()
        transcript_stats = self.transcript_stats()
        scrape = self._namespace_stats(_NS_SCRAPE)
        return {
            "total_entries": scrape["entries"],
            "total_size_bytes": scrape["bytes"],
            "expired_entries": scrape["expired"],
            "cache_path": "memory://",
            **search_stats,
            **transcript_stats,
        }

    # ------------------------------------------------------ search entries

    def get_search_entry(self, cache_key: str) -> dict[str, Any] | None:
        return self._get_row(_NS_SEARCH, cache_key)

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
        self._set_row(
            _NS_SEARCH,
            cache_key=cache_key,
            request=request,
            response=response,
            fetched_at=fetched_at,
            expires_at=expires_at,
            content_length=content_length,
        )

    def delete_search_entry(self, cache_key: str) -> bool:
        return self._delete_row(_NS_SEARCH, cache_key)

    def purge_search(self) -> int:
        return self._purge_namespace(_NS_SEARCH)

    def search_stats(self) -> dict[str, Any]:
        s = self._namespace_stats(_NS_SEARCH)
        return {
            "search_total_entries": s["entries"],
            "search_total_size_bytes": s["bytes"],
            "search_expired_entries": s["expired"],
        }

    # --------------------------------------------------- transcript entries

    def get_transcript_entry(self, cache_key: str) -> dict[str, Any] | None:
        return self._get_row(_NS_TRANSCRIPT, cache_key)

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
        self._set_row(
            _NS_TRANSCRIPT,
            cache_key=cache_key,
            request=request,
            response=response,
            fetched_at=fetched_at,
            expires_at=expires_at,
            content_length=content_length,
        )

    def delete_transcript_entry(self, cache_key: str) -> bool:
        return self._delete_row(_NS_TRANSCRIPT, cache_key)

    def purge_transcript(self) -> int:
        return self._purge_namespace(_NS_TRANSCRIPT)

    def transcript_stats(self) -> dict[str, Any]:
        s = self._namespace_stats(_NS_TRANSCRIPT)
        return {
            "transcript_total_entries": s["entries"],
            "transcript_total_size_bytes": s["bytes"],
            "transcript_expired_entries": s["expired"],
        }

    # ------------------------------------------------- row-entry helpers

    def _get_row(self, ns: str, cache_key: str) -> dict[str, Any] | None:
        with self._lock:
            record = self._namespaces[ns].data.get(cache_key)
            if record is None:
                return None
            self._touch(ns, cache_key)
            return dict(record.value)

    def _set_row(
        self,
        ns: str,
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
        size = len(response.encode("utf-8"))
        with self._lock:
            bucket = self._namespaces[ns]
            old = bucket.data.get(cache_key)
            if old is not None:
                bucket.size_bytes -= old.size_bytes
            bucket.data[cache_key] = _Record(
                size_bytes=size,
                expires_at=expires_at,
                value=row,
                is_row=True,
            )
            bucket.size_bytes += size
            self._touch(ns, cache_key)
            self._enforce_limits()

    def _delete_row(self, ns: str, cache_key: str) -> bool:
        with self._lock:
            if cache_key not in self._namespaces[ns].data:
                return False
            self._evict((ns, cache_key))
            return True

    def _purge_namespace(self, ns: str) -> int:
        with self._lock:
            count = len(self._namespaces[ns].data)
            for token in list(self._order):
                if token[0] == ns:
                    self._evict(token)
            return count

    def _namespace_stats(self, ns: str) -> dict[str, Any]:
        with self._lock:
            bucket = self._namespaces[ns]
            now = datetime.now(UTC)
            expired = sum(1 for record in bucket.data.values() if self._is_expired(record, now))
            return {
                "entries": len(bucket.data),
                "bytes": bucket.size_bytes,
                "expired": expired,
            }

    # ------------------------------------------------- maintenance

    def cleanup(
        self,
        delete_expired_after_seconds: int = 86400,
        max_entries: int = 10000,
        max_size_bytes: int = 512 * 1024 * 1024,
        vacuum: bool = False,
    ) -> CacheCleanupResult:
        """Delete entries expired for longer than the grace window and
        enforce the configured entry/size caps.  Mirrors the SQLite phases.
        """
        cutoff = datetime.now(UTC) - timedelta(seconds=delete_expired_after_seconds)
        result = CacheCleanupResult()
        with self._lock:
            # Before/after mirror SqliteCache semantics: scrape-namespace
            # counts in the base fields, per-namespace fields for the rows.
            before_total = len(self._namespaces[_NS_SCRAPE].data)
            size_before = self._namespaces[_NS_SCRAPE].size_bytes

            # Phase 1: expired entries past the grace window.
            expired_counts = {}
            for ns in _NAMESPACES:
                bucket = self._namespaces[ns]
                doomed = [
                    (ns, token)
                    for token, record in bucket.data.items()
                    if record.expires_at is not None and record.expires_at < cutoff
                ]
                for token in doomed:
                    self._evict(token)
                expired_counts[ns] = len(doomed)
            result.deleted_expired = expired_counts[_NS_SCRAPE]
            result.search_deleted_expired = expired_counts[_NS_SEARCH]
            result.transcript_deleted_expired = expired_counts[_NS_TRANSCRIPT]

            # Phase 2/3: entry and size caps (LRU eviction).
            caps_evicted = self._enforce_limits(
                max_entries=max_entries, max_size_bytes=max_size_bytes
            )

            after_total = len(self._namespaces[_NS_SCRAPE].data)
            size_after = self._namespaces[_NS_SCRAPE].size_bytes
            expired_deleted = sum(expired_counts.values())
            result.entries_before = before_total
            result.entries_after = after_total
            result.deleted_by_max_entries = caps_evicted
            result.deleted_by_max_size = 0  # size follows the same LRU evictions
            result.total_deleted = expired_deleted + caps_evicted
            result.size_before_bytes = size_before
            result.size_after_bytes = size_after
            result.search_entries_before = result.search_entries_after = len(
                self._namespaces[_NS_SEARCH].data
            )
            result.transcript_entries_before = result.transcript_entries_after = len(
                self._namespaces[_NS_TRANSCRIPT].data
            )
            result.search_total_deleted = result.search_deleted_expired
            result.transcript_total_deleted = result.transcript_deleted_expired
            result.vacuumed = False
        return result

    def vacuum(self) -> CacheVacuumResult:
        """No-op: there is no file to reclaim."""
        with self._lock:
            size = sum(ns.size_bytes for ns in self._namespaces.values())
        return CacheVacuumResult(vacuumed=False, size_before_bytes=size, size_after_bytes=size)
