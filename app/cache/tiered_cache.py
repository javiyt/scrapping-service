"""Tiered cache backend: in-process L1 in front of a shared L2 (ticket #167).

``TieredCache`` composes two :class:`~app.cache.contract.CacheBackend`
instances — a small, per-process **L1** (in-memory) and a shared **L2**
(Redis/Valkey) — and implements the same contract, cutting latency and
network round trips on hot keys.

Semantics
---------

- **Read-through**: an L1 miss falls through to L2; an L2 hit populates L1
  with a *retention* deadline of ``min(now + cache_l1_ttl_seconds,
  entry.expires_at)`` — the short L1 TTL is capped by the entry's own TTL,
  so an expired entry is never served from L1 and always revalidates
  against L2.
- **Write-through**: every ``set``/``set_*_entry`` writes L1 (with the same
  retention deadline) and L2.
- **Invalidation**: ``delete``/``delete_by_url``/``purge``/``purge_*``
  remove the key from *both* layers.
- **Degradation**: any L2 error is logged (once per call) and treated as a
  miss/no-op — the service keeps serving from L1 while the shared backend
  is down.  ``health()`` then reports ``status: "degraded"``.

Consistency trade-off (documented in ``docs/cache.md``)
-------------------------------------------------------

L1 is per-replica and is **not** invalidated across replicas: after a
purge (or delete) executed on one replica, the other replicas may keep
serving the stale entry from their L1 for up to ``cache_l1_ttl_seconds``
(the retention deadline caps the window).  Keep ``cache_l1_ttl_seconds``
small (default 30 s) — it is a latency/consistency dial, not a TTL.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.cache.contract import CacheBackend
from app.cache.models import CacheCleanupResult, CacheEntry, CacheVacuumResult

logger = logging.getLogger("scraper-api.cache.tiered")

_NS_SCRAPE = "scrape"
_NS_SEARCH = "search"
_NS_TRANSCRIPT = "transcript"

#: Prune expired retention tokens once the bookkeeping dict grows past this.
_RETENTION_PRUNE_THRESHOLD = 4096

#: Default L1 retention when the constructor is not given one.
_DEFAULT_L1_TTL_SECONDS = 30


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class TieredCache:
    """L1 (memory) + L2 (shared) :class:`CacheBackend` composition."""

    def __init__(
        self,
        l1: CacheBackend,
        l2: CacheBackend,
        l1_ttl_seconds: float = _DEFAULT_L1_TTL_SECONDS,
    ) -> None:
        self._l1 = l1
        self._l2 = l2
        self._l1_ttl_seconds = l1_ttl_seconds
        # (namespace, cache_key) -> retention deadline (L1-only, not the
        # entry's own expiry — see the module docstring).
        self._retention: dict[tuple[str, str], datetime] = {}
        self._retention_lock = threading.Lock()

    # ------------------------------------------------------------- lifecycle

    def open(self) -> None:
        self._l2.open()
        self._l1.open()
        logger.info(
            "Tiered cache active: L1=%s (in-process, retention %.0fs), L2=%s. "
            "Across replicas L1 may serve entries up to cache_l1_ttl_seconds "
            "stale after a purge on another replica.",
            type(self._l1).__name__,
            self._l1_ttl_seconds,
            type(self._l2).__name__,
        )

    def close(self) -> None:
        for backend in (self._l2, self._l1):
            try:
                backend.close()
            except Exception:  # pragma: no cover - defensive
                logger.warning(
                    "Tiered cache: error closing %s", type(backend).__name__, exc_info=True
                )

    def health(self) -> dict[str, Any]:
        """Aggregate health: ``ok`` only when both layers are ok,
        ``degraded`` when L1 is ok but L2 is not, ``error`` otherwise."""
        l1_health = self._safe_health(self._l1)
        l2_health = self._safe_health(self._l2)
        l1_ok = l1_health.get("status") == "ok"
        l2_ok = l2_health.get("status") == "ok"
        status = "ok" if (l1_ok and l2_ok) else ("degraded" if l1_ok else "error")
        return {
            "backend": "tiered",
            "status": status,
            "l1": l1_health,
            "l2": l2_health,
        }

    def _safe_health(self, backend: CacheBackend) -> dict[str, Any]:
        try:
            return backend.health()
        except Exception:  # pragma: no cover - health must not raise
            return {"backend": type(backend).__name__, "status": "error"}

    # ------------------------------------------------------ L2 failure guard

    def _l2_call(self, fn: Callable[[], Any], default: Any) -> Any:
        """Run an L2 operation; on failure log, count it and return *default*.

        The tier degrades to L1-only instead of propagating a shared-store
        outage to request handlers.
        """
        try:
            return fn()
        except Exception:
            logger.warning(
                "Tiered cache: L2 operation failed; degrading to L1 only",
                exc_info=True,
            )
            return default

    def _l1_call(self, fn: Callable[[], Any], default: Any) -> Any:
        """Run an L1 operation; on failure log and return *default*."""
        try:
            return fn()
        except Exception:  # pragma: no cover - L1 is in-process; defensive
            logger.warning("Tiered cache: L1 operation failed", exc_info=True)
            return default

    # -------------------------------------------------- L1 retention helpers

    def _retention_deadline(self, expires_at: datetime | None) -> datetime:
        now = datetime.now(UTC)
        deadline = now + timedelta(seconds=self._l1_ttl_seconds)
        if expires_at is not None:
            # Cap the L1 retention by the entry's own TTL: never keep a copy
            # past its real expiry, so stale-if-error reads revalidate at L2.
            deadline = min(deadline, _as_utc(expires_at))
        return deadline

    def _remember(self, ns: str, cache_key: str, expires_at: datetime | None) -> None:
        with self._retention_lock:
            self._retention[(ns, cache_key)] = self._retention_deadline(expires_at)
            if len(self._retention) > _RETENTION_PRUNE_THRESHOLD:
                now = datetime.now(UTC)
                expired = [token for token, at in self._retention.items() if now >= at]
                for token in expired:
                    self._retention.pop(token, None)

    def _forget(self, ns: str, cache_key: str) -> None:
        with self._retention_lock:
            self._retention.pop((ns, cache_key), None)

    def _forget_namespace(self, ns: str) -> None:
        with self._retention_lock:
            for token in [t for t in self._retention if t[0] == ns]:
                self._retention.pop(token, None)

    def _l1_fresh(self, ns: str, cache_key: str) -> Any | None:
        """Return the L1 copy iff it is still within its retention window."""
        with self._retention_lock:
            deadline = self._retention.get((ns, cache_key))
        if deadline is None or datetime.now(UTC) >= deadline:
            return None
        if ns == _NS_SCRAPE:
            return self._l1_call(lambda: self._l1.get(cache_key), None)
        if ns == _NS_SEARCH:
            return self._l1_call(lambda: self._l1.get_search_entry(cache_key), None)
        return self._l1_call(lambda: self._l1.get_transcript_entry(cache_key), None)

    # ------------------------------------------------------ scrape entries

    def get(self, cache_key: str) -> CacheEntry | None:
        entry = self._l1_fresh(_NS_SCRAPE, cache_key)
        if entry is not None:
            return entry
        entry = self._l2_call(lambda: self._l2.get(cache_key), None)
        if entry is None:
            return None
        self._store_l1_scrape(entry)
        return entry

    def set(self, entry: CacheEntry) -> None:
        self._store_l1_scrape(entry)
        self._l2_call(lambda: self._l2.set(entry), None)

    def _store_l1_scrape(self, entry: CacheEntry) -> None:
        self._l1_call(lambda: self._l1.set(entry), None)
        self._remember(_NS_SCRAPE, entry.cache_key, entry.expires_at)

    def delete(self, cache_key: str) -> bool:
        self._forget(_NS_SCRAPE, cache_key)
        l1_deleted = self._l1_call(lambda: self._l1.delete(cache_key), False)
        l2_deleted = self._l2_call(lambda: self._l2.delete(cache_key), False)
        return bool(l1_deleted or l2_deleted)

    def delete_by_url(self, url: str) -> bool:
        l1_deleted = self._l1_call(lambda: self._l1.delete_by_url(url), False)
        l2_deleted = self._l2_call(lambda: self._l2.delete_by_url(url), False)
        return bool(l1_deleted or l2_deleted)

    def purge(self, domain: str | None = None) -> int:
        l1_count = self._l1_call(lambda: self._l1.purge(domain), 0)
        if domain is None:
            self._forget_namespace(_NS_SCRAPE)
        count = self._l2_call(lambda: self._l2.purge(domain), None)
        return count if count is not None else l1_count

    def exists(self, cache_key: str) -> bool:
        if self._l1_fresh(_NS_SCRAPE, cache_key) is not None:
            return True
        return bool(self._l2_call(lambda: self._l2.exists(cache_key), False))

    def is_expired(self, cache_key: str) -> bool:
        entry = self._l1_fresh(_NS_SCRAPE, cache_key)
        if entry is not None:
            return entry.is_expired
        expired = self._l2_call(lambda: self._l2.is_expired(cache_key), None)
        if expired is not None:
            return bool(expired)
        # L2 down: fall back to a (possibly stale) L1 copy, else treat as
        # expired so callers apply stale-if-error against the live source.
        try:
            stale = self._l1.get(cache_key)
        except Exception:  # pragma: no cover - defensive
            stale = None
        return not (stale is not None and not stale.is_expired)

    def stats(self) -> dict[str, Any]:
        result = self._l2_call(lambda: self._l2.stats(), None)
        if result is not None:
            return result
        return self._l1.stats()

    # ------------------------------------------------------ search entries

    def get_search_entry(self, cache_key: str) -> dict[str, Any] | None:
        return self._read_through_row(
            _NS_SEARCH,
            cache_key,
            l2_get=lambda: self._l2.get_search_entry(cache_key),
        )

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
        self._l1_call(
            lambda: self._l1.set_search_entry(
                cache_key=cache_key,
                request=request,
                response=response,
                fetched_at=fetched_at,
                expires_at=expires_at,
                content_length=content_length,
            ),
            None,
        )
        self._remember(_NS_SEARCH, cache_key, expires_at)
        self._l2_call(
            lambda: self._l2.set_search_entry(
                cache_key=cache_key,
                request=request,
                response=response,
                fetched_at=fetched_at,
                expires_at=expires_at,
                content_length=content_length,
            ),
            None,
        )

    def delete_search_entry(self, cache_key: str) -> bool:
        self._forget(_NS_SEARCH, cache_key)
        l1_deleted = self._l1_call(lambda: self._l1.delete_search_entry(cache_key), False)
        l2_deleted = self._l2_call(lambda: self._l2.delete_search_entry(cache_key), False)
        return bool(l1_deleted or l2_deleted)

    def purge_search(self) -> int:
        l1_count = self._l1_call(lambda: self._l1.purge_search(), 0)
        self._forget_namespace(_NS_SEARCH)
        count = self._l2_call(lambda: self._l2.purge_search(), None)
        return count if count is not None else l1_count

    def search_stats(self) -> dict[str, Any]:
        result = self._l2_call(lambda: self._l2.search_stats(), None)
        if result is not None:
            return result
        return self._l1.search_stats()

    # --------------------------------------------------- transcript entries

    def get_transcript_entry(self, cache_key: str) -> dict[str, Any] | None:
        return self._read_through_row(
            _NS_TRANSCRIPT,
            cache_key,
            l2_get=lambda: self._l2.get_transcript_entry(cache_key),
        )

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
        self._l1_call(
            lambda: self._l1.set_transcript_entry(
                cache_key=cache_key,
                request=request,
                response=response,
                fetched_at=fetched_at,
                expires_at=expires_at,
                content_length=content_length,
            ),
            None,
        )
        self._remember(_NS_TRANSCRIPT, cache_key, expires_at)
        self._l2_call(
            lambda: self._l2.set_transcript_entry(
                cache_key=cache_key,
                request=request,
                response=response,
                fetched_at=fetched_at,
                expires_at=expires_at,
                content_length=content_length,
            ),
            None,
        )

    def delete_transcript_entry(self, cache_key: str) -> bool:
        self._forget(_NS_TRANSCRIPT, cache_key)
        l1_deleted = self._l1_call(lambda: self._l1.delete_transcript_entry(cache_key), False)
        l2_deleted = self._l2_call(lambda: self._l2.delete_transcript_entry(cache_key), False)
        return bool(l1_deleted or l2_deleted)

    def purge_transcript(self) -> int:
        l1_count = self._l1_call(lambda: self._l1.purge_transcript(), 0)
        self._forget_namespace(_NS_TRANSCRIPT)
        count = self._l2_call(lambda: self._l2.purge_transcript(), None)
        return count if count is not None else l1_count

    def transcript_stats(self) -> dict[str, Any]:
        result = self._l2_call(lambda: self._l2.transcript_stats(), None)
        if result is not None:
            return result
        return self._l1.transcript_stats()

    # -------------------------------------------------- row read-through

    def _read_through_row(
        self,
        ns: str,
        cache_key: str,
        *,
        l2_get: Callable[[], dict[str, Any] | None],
    ) -> dict[str, Any] | None:
        row = self._l1_fresh(ns, cache_key)
        if row is not None:
            return row
        row = self._l2_call(l2_get, None)
        if row is None:
            return None
        self._repopulate_l1_row(ns, cache_key, row)
        return row

    def _repopulate_l1_row(
        self,
        ns: str,
        cache_key: str,
        row: dict[str, Any],
    ) -> None:
        """Copy an L2 row back into L1, re-parsing the ISO timestamps."""
        expires_at = row.get("expires_at")
        expires = _as_utc(datetime.fromisoformat(expires_at)) if expires_at else None
        fetched_at = _as_utc(datetime.fromisoformat(row["fetched_at"]))
        setter = self._l1.set_search_entry if ns == _NS_SEARCH else self._l1.set_transcript_entry
        try:
            setter(
                cache_key=cache_key,
                request=row.get("request", ""),
                response=row.get("response", ""),
                fetched_at=fetched_at,
                expires_at=expires,
                content_length=int(row.get("content_length", 0)),
            )
        except Exception:  # pragma: no cover - defensive
            logger.warning("Tiered cache: L1 row repopulation failed", exc_info=True)
            return
        self._remember(ns, cache_key, expires)

    # ------------------------------------------------- maintenance

    def cleanup(
        self,
        delete_expired_after_seconds: int = 86400,
        max_entries: int = 10000,
        max_size_bytes: int = 512 * 1024 * 1024,
        vacuum: bool = False,
    ) -> CacheCleanupResult:
        l1_result: CacheCleanupResult | None = None
        try:
            l1_result = self._l1.cleanup(
                delete_expired_after_seconds, max_entries, max_size_bytes, vacuum
            )
        except Exception:  # pragma: no cover - defensive
            logger.warning("Tiered cache: L1 cleanup failed", exc_info=True)
        result = self._l2_call(
            lambda: self._l2.cleanup(
                delete_expired_after_seconds, max_entries, max_size_bytes, vacuum
            ),
            None,
        )
        if result is not None:
            return result
        return l1_result if l1_result is not None else CacheCleanupResult()

    def vacuum(self) -> CacheVacuumResult:
        result = self._l2_call(lambda: self._l2.vacuum(), None)
        if result is not None:
            return result
        try:
            return self._l1.vacuum()
        except Exception:  # pragma: no cover - defensive
            return CacheVacuumResult()
