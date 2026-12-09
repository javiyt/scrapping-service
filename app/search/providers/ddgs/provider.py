"""DDGS implementation of the :class:`SearchProvider` contract.

This adapter translates normalized search requests
(:class:`app.search.models.SearchQuery`) into calls of the DDGS library
(``ddgs.DDGS`` — Dux Distributed Global Search, a synchronous Python
metasearch scraper) and normalizes DDGS result dicts back into
project-owned domain types. Clients never see DDGS's raw contract (method
names, ``region``/``safesearch``/``timelimit``/``backend`` parameter
names, library exception classes, per-engine result shapes):

- The library is used **directly in-process** — never via its bundled API
  server or MCP server; this service stays the single facade.
- Verticals map to client methods: ``web`` → ``text()``, ``news`` →
  ``news()``, ``images`` → ``images()``, ``videos`` → ``videos()``. The
  ``books()`` method is not advertised (the domain has no books vertical).
  One ``search()`` call performs exactly one DDGS search (the first
  supported vertical in the request); other requested verticals are
  reported as degraded — DDGS scrapes several engines per search, so
  fanning out would multiply engine requests and rate-limit exposure.
- The sync client runs via :func:`asyncio.to_thread` under a hard
  :func:`asyncio.wait_for` ceiling and a concurrency semaphore, so the
  event loop is never blocked and engines are never hammered.
- ``sources`` map to DDGS ``backend`` values, validated against the
  backend list known per vertical — DDGS silently skips unknown backend
  names, so unknown sources are rejected here instead of blindly
  forwarded.
- The library is an **optional dependency** (``search-ddgs`` extra): when
  it is not installed the app still boots and every other provider still
  works; this provider reports ``available=false`` with a clear reason.
- ``proxy`` is a secret: it is excluded from serialization, masked in
  ``repr()``, and never appears in logs, errors, or diagnostics — upstream
  exception text (which may echo the proxy URL) is only ever logged, and
  even there it is redacted.

Request mapping (normalized → DDGS kwargs; see :mod:`app.search.providers.
ddgs.mapping` for the authoritative tables):

============================================  ==========================
Normalized                                    DDGS parameter
============================================  ==========================
``query``                                     ``query`` (positional)
``safe_search``                               ``safesearch``
``time_range``                                ``timelimit``
``language`` (``en-US``) / default region     ``region`` (``us-en``)
``sources`` (validated backends)              ``backend``
``page``                                      ``page``
``limit`` (clamped) / configured cap          ``max_results``
============================================  ==========================

Result normalization (DDGS result dict → :class:`SearchResult`):

====================================  ==========================
DDGS field                            Domain field
====================================  ==========================
``title`` (required, non-empty)       ``title``
``url`` / ``href`` / ``embed_url``    ``url`` (first absolute http(s))
``body`` / ``description`` /          ``snippet`` (first non-empty)
``content`` / ``excerpt``
position in provider ordering         ``rank``
the method the search used            ``vertical``
``source`` / ``provider``             ``source``
``image`` / ``thumbnail``             ``thumbnail_url``
``date`` / ``published`` (ISO 8601)   ``published_at``
====================================  ==========================

DDGS result dicts have no relevance scores — none are invented. Failures
raise the search error types from :mod:`app.core.errors`: rate-limit /
blocked / network → :class:`SearchProviderUnavailableError` (retryable so
the router can fall back), timeout → :class:`SearchProviderTimeoutError`,
"no results found" → an empty response (not an error), unexpected shapes
→ :class:`InvalidProviderResponseError`. Public errors carry no upstream
exception text and never the proxy.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

from app.core.errors import (
    InvalidProviderResponseError,
    SearchProviderTimeoutError,
    SearchProviderUnavailableError,
    UnsupportedSearchCapabilityError,
)
from app.search.models import (
    SearchCapabilities,
    SearchMetadata,
    SearchQuery,
    SearchResponse,
    SearchResult,
    TimeRange,
    Vertical,
)
from app.search.providers.ddgs.config import DdgsConfig
from app.search.providers.ddgs.mapping import (
    NAME,
    SAFE_SEARCH_TO_DDGS,
    SUPPORTED_VERTICALS,
    TIME_RANGE_TO_DDGS,
    is_no_results_exception,
    is_ratelimit_exception,
    is_timeout_exception,
    known_backends,
    language_to_region,
    parse_iso_datetime,
    vertical_to_method,
)

logger = logging.getLogger("scraper-api.search.ddgs")

_USERINFO_PATTERN = re.compile(r"(\w+://)([^/@\s]+)@")

_INSTALL_HINT = "install the optional dependency (pip install .[search-ddgs])"

# Keys scanned (in order) for the result URL / snippet / thumbnail.
_URL_KEYS = ("url", "href", "embed_url")
_SNIPPET_KEYS = ("body", "description", "content", "excerpt")
_THUMBNAIL_KEYS = ("image", "thumbnail")


class DdgsProvider:
    """DDGS backend for the provider-agnostic search contract.

    Satisfies the structural :class:`app.search.SearchProvider` protocol
    (``name`` + ``capabilities()`` + ``search()``) plus a ``close()``
    (no-op: the DDGS client owns no closable resources) and a
    ``diagnostics()`` (consumed by ``/health/deep`` like the other
    providers').
    """

    def __init__(
        self,
        config: DdgsConfig,
        client: Any | None = None,
    ) -> None:
        """Build the provider.

        ``client`` injects the DDGS client (anything exposing ``text()``,
        ``news()``, ``images()``, ``videos()``) for tests; when omitted the
        real ``ddgs.DDGS`` client is constructed, or — when the optional
        dependency is not installed — the provider is created in an
        unavailable state instead of raising, so the app still boots.
        """
        self._config = config
        self._semaphore = asyncio.Semaphore(config.max_concurrent_searches)
        if client is not None:
            self._client: Any = client
            self._unavailable_reason: str | None = None
        else:
            self._client, self._unavailable_reason = self._build_default_client()

    @property
    def name(self) -> str:
        return NAME

    async def close(self) -> None:
        """No-op: the DDGS client holds no closable resources."""

    # ----------------------------------------------------------- construction
    def _build_default_client(self) -> tuple[Any, str | None]:
        """Import ddgs and construct the client, or report why it failed.

        Returns ``(client, None)`` on success or ``(None, reason)`` when the
        optional dependency is missing or misconfigured. The reason is
        public-safe (no exception text — it may echo the proxy URL).
        """
        try:
            from ddgs import DDGS  # noqa: PLC0415 - optional dependency
        except ImportError:
            return None, f"the ddgs library is not installed — {_INSTALL_HINT}"
        except Exception:  # noqa: BLE001 - broken install; never leak its text
            logger.exception("ddgs library could not be imported")
            return None, "the ddgs library could not be imported (see server logs)"
        try:
            client = DDGS(
                proxy=self._config.proxy,
                timeout=int(self._config.timeout_seconds),
                verify=self._config.verify,
            )
        except Exception:  # noqa: BLE001 - construction may echo the proxy
            logger.exception("ddgs client construction failed")
            return None, "the ddgs client could not be built from the configured options"
        return client, None

    # ------------------------------------------------------------- diagnostics
    def diagnostics(self) -> dict[str, Any]:
        """Zero-I/O snapshot of this provider's internal state.

        Used by ``/health/deep``: reports whether the library is usable and
        whether a proxy is configured, without ever performing a search or
        leaking the proxy value.
        """
        return {
            "library_importable": self._client is not None,
            "proxy_configured": self._config.proxy is not None,
            "unavailable_reason": self._unavailable_reason,
            "default_region": self._config.default_region,
            "default_backend": self._config.default_backend,
            "max_results": self._config.max_results,
            "max_concurrent_searches": self._config.max_concurrent_searches,
        }

    # ---------------------------------------------------------------- capabilities
    async def capabilities(self) -> SearchCapabilities:
        """Report what this DDGS provider can do right now.

        Availability means only "the library is importable and the client
        is configured" — no live search is ever issued for health (engines
        rate-limit aggressively, and a probe would burn quota).
        """
        return SearchCapabilities(
            verticals=list(SUPPORTED_VERTICALS),
            time_ranges=list(TimeRange),
            supports_language=True,
            supports_safe_search=True,
            supports_paging=True,
            supports_source_selection=True,
            max_results=self._config.max_results,
            # Backends differ per vertical (videos: duckduckgo only), so no
            # single cross-vertical source list is advertised; validation of
            # requested sources happens per vertical at search time.
            sources=None,
            available=self._client is not None,
        )

    # --------------------------------------------------------------------- search
    async def search(self, request: SearchQuery) -> SearchResponse:
        """Execute ``request`` against the DDGS library and normalize results."""
        if self._client is None:
            # Deterministic configuration problem: not retryable, so the
            # router will not waste fallback attempts on it.
            raise SearchProviderUnavailableError(
                f"ddgs provider is unavailable: {self._unavailable_reason}"
            )

        start = time.monotonic()

        degraded: list[str] = []
        warnings: list[str] = []

        # ---- vertical -> client method (one DDGS search per request)
        method: str | None = None
        vertical: Vertical = Vertical.WEB
        primary: tuple[str, Vertical] | None = None
        for candidate in request.verticals:
            mapped = vertical_to_method(candidate)
            if mapped is None:
                degraded.append(f"vertical:{candidate.value}")
                warnings.append(f"vertical '{candidate.value}' skipped: ddgs has no method for it")
                continue
            if primary is None:
                primary = (mapped, candidate)
            else:
                degraded.append(f"vertical:{candidate.value}")
                warnings.append(
                    f"vertical '{candidate.value}' not served: one ddgs search per "
                    "request (engines are rate-limited; fanning out multiplies requests)"
                )
        if primary is None:
            method, vertical = vertical_to_method(Vertical.WEB), Vertical.WEB
            warnings.append("no supported vertical requested; searched web instead")
        else:
            method, vertical = primary
        assert method is not None  # vertical_to_method(WEB) always maps

        # ---- sources -> backend (validated per vertical, never blind)
        backend = self._config.default_backend
        if request.sources:
            valid = set(known_backends(method))
            unknown = [source for source in request.sources if source not in valid]
            if unknown:
                # Rejected, not silently skipped: DDGS itself would drop
                # unknown backends with a warning, changing result semantics.
                raise UnsupportedSearchCapabilityError(
                    f"ddgs has no backend(s) {', '.join(unknown)} for the "
                    f"'{method}' vertical; valid backends: {', '.join(sorted(valid))}",
                    details={"unknown_sources": unknown, "valid_backends": sorted(valid)},
                )
            backend = ",".join(request.sources)

        # ---- language -> region
        region = self._config.default_region
        if request.language is not None:
            mapped_region = language_to_region(request.language)
            if mapped_region is None:
                degraded.append("language")
                warnings.append(
                    "language requested but it does not map to a ddgs region "
                    f"(<country>-<language>); used the default region '{region}'"
                )
            else:
                region = mapped_region

        # ---- time range
        timelimit: str | None = None
        if request.time_range is not None:
            timelimit = TIME_RANGE_TO_DDGS[request.time_range]

        # ---- limit -> max_results (clamped to the configured cap)
        max_results = self._config.max_results
        if request.limit is not None:
            if request.limit > max_results:
                degraded.append("limit")
                warnings.append(f"clamped results to {max_results} (configured ddgs cap)")
            max_results = min(request.limit, max_results)

        kwargs: dict[str, Any] = {
            "region": region,
            "safesearch": SAFE_SEARCH_TO_DDGS[request.safe_search],
            "timelimit": timelimit,
            "max_results": max_results,
            "page": request.page,
            "backend": backend,
        }

        raw_results = await self._run_sync_search(method, request.query, kwargs)

        results: list[SearchResult] = []
        skipped = 0
        for rank, raw in enumerate(raw_results, start=1):
            result = _normalize_result(raw, rank, vertical, self.name)
            if result is None:
                skipped += 1
            else:
                results.append(result)
        if skipped:
            warnings.append(f"dropped {skipped} malformed ddgs result(s)")
        if not results and raw_results:
            raise InvalidProviderResponseError(
                "ddgs response contained results, but none could be normalized",
                details={"raw_count": len(raw_results)},
            )

        elapsed_ms = int((time.monotonic() - start) * 1000)

        return SearchResponse(
            query=request.query,
            verticals=[vertical],
            results=results,
            metadata=SearchMetadata(
                provider=self.name,
                providers_attempted=[self.name],
                elapsed_ms=elapsed_ms,
                warnings=warnings,
                degraded_capabilities=degraded,
                page=request.page,
                total_pages=None,
                total_results=None,
            ),
        )

    # -------------------------------------------------------------- sync bridge
    async def _run_sync_search(
        self, method: str, query: str, kwargs: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Run the synchronous DDGS call off the event loop, mapped to domain errors.

        The call executes in a worker thread (:func:`asyncio.to_thread`) so
        the event loop is never blocked, under a concurrency semaphore
        (engines are rate-limited) and a hard :func:`asyncio.wait_for`
        ceiling. DDGS signals "the search ran, nothing matched" by raising
        ``DDGSException("No results found.")`` — that maps to an empty list,
        not an error. Upstream exception text is logged (redacted) and
        never placed into public errors.
        """
        search_fn = getattr(self._client, method)

        def _call() -> list[dict[str, Any]]:
            return search_fn(query, **kwargs)

        async with self._semaphore:
            try:
                raw_results = await asyncio.wait_for(
                    asyncio.to_thread(_call),
                    timeout=self._config.timeout_seconds,
                )
            except TimeoutError as exc:
                logger.warning(
                    "ddgs %s search exceeded the hard timeout of %ss",
                    method,
                    self._config.timeout_seconds,
                )
                raise SearchProviderTimeoutError(
                    f"ddgs {method} search timed out after {self._config.timeout_seconds}s",
                    details={"timeout_seconds": self._config.timeout_seconds},
                ) from exc
            except Exception as exc:  # noqa: BLE001 - mapped below by type
                if is_no_results_exception(exc):
                    # The search ran and simply found nothing: an empty
                    # response, not a failure.
                    logger.info("ddgs %s search found no results", method)
                    return []
                raise self._map_ddgs_error(exc, method) from exc

        if not isinstance(raw_results, list):
            logger.warning("ddgs %s search returned a non-list payload", method)
            raise InvalidProviderResponseError(
                f"ddgs {method} search returned an unexpected payload"
            )
        return raw_results

    def _map_ddgs_error(self, exc: BaseException, method: str) -> Exception:
        """Translate a ddgs/library exception into a public-safe domain error."""
        if is_timeout_exception(exc):
            logger.warning("ddgs %s search timed out: %s", method, self._redact(str(exc)))
            return SearchProviderTimeoutError(
                f"ddgs {method} search timed out",
                details={"timeout_seconds": self._config.timeout_seconds},
            )
        if is_ratelimit_exception(exc):
            logger.warning("ddgs %s search was rate limited: %s", method, self._redact(str(exc)))
            return SearchProviderUnavailableError("ddgs search backend is rate limited (retryable)")
        logger.warning("ddgs %s search failed: %s", method, self._redact(str(exc)))
        return SearchProviderUnavailableError("ddgs search backend is unavailable")

    def _redact(self, text: str) -> str:
        """Scrub a log-bound string of anything proxy-shaped (max 300 chars)."""
        text = _USERINFO_PATTERN.sub(r"\1[REDACTED]@", text)
        proxy = self._config.proxy
        if proxy and proxy in text:
            text = text.replace(proxy, "[REDACTED]")
        return text[:300]


# ================================================================== helpers
def _first_value(raw: dict[str, Any], keys: tuple[str, ...]) -> Any:
    """Return the first non-empty value among ``keys`` in a result dict."""
    for key in keys:
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _absolute_url(raw: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    """Return the first absolute http(s) URL among ``keys``, else ``None``."""
    value = _first_value(raw, keys)
    if value is None or not value.startswith(("http://", "https://")):
        return None
    return value


def _normalize_result(
    raw: Any, rank: int, vertical: Vertical, provider: str
) -> SearchResult | None:
    """Map one DDGS result dict to a domain result.

    Returns ``None`` for entries that cannot be normalized (missing/invalid
    URL or title) instead of raising, so a single bad entry does not poison
    the whole page. Per-vertical key shapes are handled through fallback
    chains (``url``/``href``/``embed_url``, ``body``/``description``/
    ``content``/``excerpt``, ``source``/``provider``); unknown keys
    (``height``, ``width``, ``statistics``, ``image_token``, ...) are never
    carried over, and no relevance score is invented.
    """
    if not isinstance(raw, dict):
        return None

    url = _absolute_url(raw, _URL_KEYS)
    if url is None:
        return None

    title = raw.get("title")
    if not isinstance(title, str) or not title.strip():
        return None

    source = _first_value(raw, ("source", "provider"))
    if source is not None:
        source = source[:100]

    thumbnail = _absolute_url(raw, _THUMBNAIL_KEYS)

    return SearchResult(
        title=title.strip(),
        url=url,
        snippet=_first_value(raw, _SNIPPET_KEYS),
        rank=rank,
        vertical=vertical,
        source=source,
        provider=provider,
        thumbnail_url=thumbnail,
        published_at=parse_iso_datetime(_first_value(raw, ("date", "published"))),
        # NOTE: DDGS result dicts carry no relevance scores; 'score' stays
        # None rather than being invented (scores must never be compared
        # across providers anyway).
    )
