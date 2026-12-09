"""Backend-agnostic cache contract.

Every cache backend must satisfy this protocol so the application (routes,
scraper service, jobs service, maintenance loop, search/transcript caches)
never depends on a concrete implementation.  ``SqliteCache`` is the default
backend and the reference implementation; further backends (``memory``,
``redis``) plug in through the same surface (see ADR 0002,
``docs/adr/0002-cache-backends.md``).

Three entry namespaces live behind the protocol, mirroring today's SQLite
tables:

- **Scrape entries** (``get``/``set``/...) — typed :class:`CacheEntry` rows.
- **Search entries** (``*_search_*``) — raw rows of primitives; the search
  layer maps them onto typed domain models.
- **Transcript entries** (``*_transcript_*``) — raw rows of primitives.

Backends with native TTL (e.g. Redis) may implement ``cleanup``/``vacuum``
as no-ops that return zeroed results; callers must tolerate that.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from app.cache.models import CacheCleanupResult, CacheEntry, CacheVacuumResult


@runtime_checkable
class CacheBackend(Protocol):
    """The storage contract every cache backend must implement.

    Methods are synchronous by design: the default backend is embedded
    SQLite (sub-millisecond local I/O) and every call site is already
    happy with a direct call.  See ADR 0002 for the sync-vs-async
    analysis and the migration path for network-backed backends.
    """

    # ---------------------------------------------------------- lifecycle

    def open(self) -> None:
        """Open the backing store and ensure the schema exists."""
        ...

    def close(self) -> None:
        """Release the backing store."""
        ...

    def health(self) -> dict[str, Any]:
        """Return a small diagnostics dict (``backend``, ``status``, ...).

        Must not raise: a broken backend reports ``status != "ok"``.
        Used by deep health checks; keep it cheap and side-effect free.
        """
        ...

    # ------------------------------------------------------ scrape entries

    def get(self, cache_key: str) -> CacheEntry | None:
        """Retrieve a scrape entry by key, or ``None``.

        Expired entries are still returned — freshness is decided by
        :meth:`is_expired` and the callers (stale-if-error semantics).
        """
        ...

    def set(self, entry: CacheEntry) -> None:
        """Insert or replace a scrape entry (by ``entry.cache_key``)."""
        ...

    def delete(self, cache_key: str) -> bool:
        """Remove one entry.  Returns ``True`` if something was deleted."""
        ...

    def delete_by_url(self, url: str) -> bool:
        """Remove entries whose URL matches exactly."""
        ...

    def purge(self, domain: str | None = None) -> int:
        """Remove all (or domain-scoped) entries.  Returns the count."""
        ...

    def exists(self, cache_key: str) -> bool:
        """Check if a key exists without loading the content."""
        ...

    def is_expired(self, cache_key: str) -> bool:
        """``True`` when the key is missing or past its expiration."""
        ...

    def stats(self) -> dict[str, Any]:
        """Aggregate stats across all three namespaces.

        Keys: ``total_entries``, ``total_size_bytes``, ``expired_entries``,
        ``cache_path`` plus the ``search_*`` and ``transcript_*`` keys from
        :meth:`search_stats` / :meth:`transcript_stats`.
        """
        ...

    # ------------------------------------------------------ search entries

    def get_search_entry(self, cache_key: str) -> dict[str, Any] | None:
        """Retrieve a raw search row (primitives, ISO timestamps), or ``None``."""
        ...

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
        """Insert or replace one raw search row."""
        ...

    def delete_search_entry(self, cache_key: str) -> bool:
        """Remove one search entry.  Returns ``True`` if deleted."""
        ...

    def purge_search(self) -> int:
        """Remove all search entries.  Returns the count."""
        ...

    def search_stats(self) -> dict[str, Any]:
        """Stats for the search namespace.

        Keys: ``search_total_entries``, ``search_total_size_bytes``,
        ``search_expired_entries``.
        """
        ...

    # --------------------------------------------------- transcript entries

    def get_transcript_entry(self, cache_key: str) -> dict[str, Any] | None:
        """Retrieve a raw transcript row (primitives, ISO timestamps), or ``None``."""
        ...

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
        """Insert or replace one raw transcript row."""
        ...

    def delete_transcript_entry(self, cache_key: str) -> bool:
        """Remove one transcript entry.  Returns ``True`` if deleted."""
        ...

    def purge_transcript(self) -> int:
        """Remove all transcript entries.  Returns the count."""
        ...

    def transcript_stats(self) -> dict[str, Any]:
        """Stats for the transcript namespace.

        Keys: ``transcript_total_entries``, ``transcript_total_size_bytes``,
        ``transcript_expired_entries``.
        """
        ...

    # ------------------------------------------------ maintenance (optional)

    def cleanup(
        self,
        delete_expired_after_seconds: int = 86400,
        max_entries: int = 10000,
        max_size_bytes: int = 512 * 1024 * 1024,
        vacuum: bool = False,
    ) -> CacheCleanupResult:
        """Run all cleanup phases across the three namespaces.

        Backends with native TTL/eviction may no-op and return a zeroed
        :class:`CacheCleanupResult`; callers must tolerate that.
        """
        ...

    def vacuum(self) -> CacheVacuumResult:
        """Reclaim storage.  No-op backends return a zeroed result."""
        ...
